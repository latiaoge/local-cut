"""让本地 LLM 读逐句文稿，决定删哪些片段，产出 EDL（剪辑清单）。

设计取舍：让模型输出「删除清单」而不是「保留清单」。
9B 模型判断「这段该删」比「从头排出成片结构」稳得多，且删除清单天然可校验
（越界、时长占比、重叠都能拦），出问题也不会把整条片子剪废。
"""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
from pathlib import Path

import config
import degrade
import llm
import transcribe

SYSTEM = """你是严谨的口播视频剪辑师。用户给你一份带序号的逐句文稿，你要找出必须删除的句子。

只删这五类：
1. 口误后重说：同一句话说了两遍以上，只删前面的，必须留下最后一遍。
   重复的句子绝对不能全删——至少保留一遍，否则内容就没了。
2. 纯语气词：整句只有「嗯、呃、啊、那个、就是说、然后呢」这类，删掉。
3. 与正片无关的话：调试、自言自语、试音、「能听到吗」「重新来一遍」。
4. 明显卡壳：句子明显没说完就断掉，紧接着重说的。
5. 画外音：对镜头外的人说话（「你们快进屋」「别说话」「等一下」「我有菜」）、
   接电话、被打断后的闲扯、笑场。这类内容即使字面通顺，也不属于正片。

关于标注「无法转写的人声」：文稿里会出现 [12.3-18.9] 这样的区间标注，表示那段
确实有说话声，但机器听不出内容（画外音、重叠人声、笑声）。这类区间旁边的残句
（只剩一两个字的「投」「哎」「我」）通常就是它掉出来的碎片，应当一并删除。

不要做的事：
- 不要为了「更紧凑」删掉正常句子。
- 不要删掉完整的观点、例子、转折。
- 宁可少删，不要错删。拿不准就不删。

只输出 JSON，格式：
{"delete": [3, 7, 12], "note": "一句话说明删了什么"}
delete 是句子序号数组，没有要删的就给空数组。"""


def build_prompt(phrases: list[dict], offset: int, gaps: list[dict] | None = None,
                 topic: str | None = None) -> str:
    lines = [f"[{i + offset}] {p['start']:.1f}-{p['end']:.1f} {p['text']}"
             for i, p in enumerate(phrases)]
    body = "逐句文稿如下：\n" + "\n".join(lines)
    if gaps:
        body += "\n\n另有这些区间有声音但无法转写：\n" + "\n".join(
            f"[{g['start']:.1f}-{g['end']:.1f}] {g['dur']:.1f}s 无法转写的人声" for g in gaps)
    head = ""
    if topic:
        # 主题只用来「在可删范围内优先删」，不构成放宽删除的理由。
        # 一句模糊的主题如果能让模型大删，用户会莫名其妙丢掉内容。
        head = (f"本条视频的主题是：{topic}\n"
                f"与该主题无关、且属于上述可删类别的内容，优先删除；\n"
                f"支撑该主题的观点、例子、转折必须保留——主题不构成扩大删除范围的理由。\n\n")
    return head + body + "\n\n找出必须删除的句子，输出 JSON。"


def ask(cfg: dict, phrases: list[dict], batch: int = 120,
        mode: str | None = None, gaps: list[dict] | None = None,
        topic: str | None = None) -> tuple[list[int], str]:
    ids: list[int] = []
    notes: list[str] = []
    for start in range(0, len(phrases), batch):
        chunk = phrases[start:start + batch]
        msgs = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": build_prompt(chunk, start, gaps, topic)}]
        data = llm.chat_json(cfg, msgs, mode)
        for v in data.get("delete", []):
            if isinstance(v, int):
                ids.append(v)
        if data.get("note"):
            notes.append(str(data["note"]))
    valid = sorted({i for i in ids if 0 <= i < len(phrases)})
    return valid, " / ".join(notes)


def to_ranges(phrases: list[dict], delete_ids: list[int]) -> list[dict]:
    return [{"start": phrases[i]["start"], "end": phrases[i]["end"],
             "reason": phrases[i]["text"][:40]} for i in delete_ids]


def complement(duration: float, removed: list[dict], min_keep: float = 0.25) -> list[dict]:
    """删除区间的补集 = 保留区间。

    不向删除区留 padding：保留段的边界两侧永远是「被删的句子」，
    往里面探 60ms 就会把被删句子的开头/结尾重新带回来（实测会出现
    「恶。」这种残字字幕）。词级时间戳本身够准，靠 30ms 淡入淡出防爆音即可。
    """
    cursor = 0.0
    keep: list[dict] = []
    for r in sorted(removed, key=lambda x: x["start"]):
        if r["start"] - cursor >= min_keep:
            keep.append({"start": cursor, "end": r["start"]})
        cursor = max(cursor, r["end"])
    if duration - cursor >= min_keep:
        keep.append({"start": cursor, "end": duration})
    return [{"start": round(s["start"], 3), "end": round(s["end"], 3)} for s in keep]


def trim_edges(segments: list[dict], phrases: list[dict],
               head: float = 0.12, tail: float = 0.30) -> list[dict]:
    """掐掉成片首尾的死寂：开头贴到第一个字前 0.12s，结尾留 0.3s 余味。

    只认「落在这个段内部」的词。旧版取全片最早/最晚的词，一旦首段或尾段
    整段都是被挖掉的黑洞（段内一个字都没有），就会把边界改到段外去，
    实测产出 start=20.725 / end=17.73 的负长度段，ffmpeg 报
    「Value -2995000 for parameter 'durationi' out of range」。
    """
    if not segments or not phrases:
        return segments
    first = segments[0]
    starts = [p["start"] for p in phrases
              if first["start"] <= p["start"] <= first["end"]]
    if starts:
        first["start"] = round(max(first["start"], min(starts) - head), 3)
    last = segments[-1]
    ends = [p["end"] for p in phrases if last["start"] <= p["end"] <= last["end"]]
    if ends:
        last["end"] = round(min(last["end"], max(ends) + tail), 3)
    return [s for s in segments if s["end"] - s["start"] >= 0.2]


def drop_silent(segments: list[dict], phrases: list[dict]) -> list[dict]:
    """丢掉纯静音的保留段。两处删除之间的空档留着就是死气。"""
    out = [s for s in segments
           if any(p["end"] > s["start"] and p["start"] < s["end"] for p in phrases)]
    return out or segments


def carve_holes(segments: list[dict], gaps: list[dict], min_cut: float) -> list[dict]:
    """把「有声无字」的黑洞从保留段里挖掉。

    模型看不到这些区间的内容，无从判断该不该删，只能由代码按规则处理：
    连续 min_cut 秒以上有人声却一个字都转不出来，基本是画外音、笑声、被家人打断。
    """
    holes = [(g["start"], g["end"]) for g in gaps if g["dur"] >= min_cut]
    if not holes:
        return segments
    out: list[dict] = []
    for s in segments:
        for a, b in transcribe.subtract([(s["start"], s["end"])], holes):
            if b - a >= 0.25:
                out.append({"start": round(a, 3), "end": round(b, 3)})
    return out


def rescue_duplicates(phrases: list[dict], delete_ids: list[int]) -> list[int]:
    """同一句话的所有出现都被删时，强制留下最后一遍。

    9B 模型在「两遍一模一样的重说」上偶尔会两遍都删，实测出现过。
    这是内容丢失级错误，必须用代码兜底，不能只靠提示词。
    """
    import re
    from collections import defaultdict

    groups: dict[str, list[int]] = defaultdict(list)
    for i, p in enumerate(phrases):
        key = re.sub(r"[^\w\u4e00-\u9fff]", "", p["text"])
        if key:
            groups[key].append(i)

    kept = set(delete_ids)
    for idxs in groups.values():
        if len(idxs) > 1 and all(i in kept for i in idxs):
            # 保留最后一遍（重说的最后一次才是有效的），把前面几遍都删掉。
            # 旧版 discard(idxs[-1]) 保的是第一遍，与函数本意相反。
            for i in idxs[:-1]:
                kept.discard(i)
            print(f"  [guard] 「{phrases[idxs[-1]]['text'][:20]}」被全删，保留最后一遍")
    return sorted(kept)


def rescue_retakes(phrases: list[dict], delete_ids: list[int],
                   threshold: float = 0.55, max_gap: float = 1.2) -> list[int]:
    """相邻两句都被删、且文字高度相似时，留下后面那句。

    「说一半被下一句覆盖」的重说，两遍措辞并不完全相同，rescue_duplicates
    的精确匹配兜不住。实测出现过：13.83「而是让我们变得开始」(说一半) 和
    15.63「而是让我们开始变得犹豫丧失信心」(说完) 一起被删，正文直接没了。

    方向是「宁可少删」：多留一句完整的话，比丢一整句内容代价小得多。
    """
    import difflib
    import re

    norm = [re.sub(r"[^\w\u4e00-\u9fff]", "", p["text"]) for p in phrases]
    kept = set(delete_ids)
    for i in range(len(phrases) - 1):
        if i not in kept or i + 1 not in kept:
            continue
        if phrases[i + 1]["start"] - phrases[i]["end"] > max_gap:
            continue
        a, b = norm[i], norm[i + 1]
        if not a or not b:
            continue
        if difflib.SequenceMatcher(None, a, b).ratio() >= threshold:
            kept.discard(i + 1)
            print(f"  [guard] 「{phrases[i]['text'][:12]}」与下一句是同一句的重说，"
                  f"保留后者")
    return sorted(kept)


def _duration(cfg: dict, video: Path) -> float:
    r = subprocess.run([cfg["ffprobe"], "-v", "error", "-show_entries",
                        "format=duration", "-of", "default=nw=1:nk=1", str(video)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        return float(r.stdout.strip())
    except ValueError:
        raise SystemExit(f"读不出素材时长：{video}")


# ---------- 静音路：不转写，按长短决定「整条保留」还是「按镜头挑」 ----------
#
# 关掉原片声音只是「不要这段原声」，不是「不要剪辑」。两种素材要分开对待：
#   · 短片（≤20s）：再挑就是把画面剪碎。实测 6.8s 素材被 ASR 挖黑洞剪成 3.2s，
#     旁白可用时长从 5.8s 掉到 2.18s，被迫加速 1.76×——用户要的是「原样画面 + 新旁白」。
#   · 长片：整条出片既没人声也没节奏，等于把素材丢给观众快进，所以要挑。
# 挑的依据只能是画面本身（这条路上没有文稿）：镜头切点 + 画面静止 + 环境声消失。

SHORT_KEEP = 20.0    # 这个长度以内整条保留
MUTE_TARGET = 40.0   # 长片挑到这么长（cfg["plan"]["mute_target"] 可改）
CHIP_MAX = 7.0       # 单镜头太长就切成小块再挑，否则「整段留/整段丢」粒度太粗


def _detect(cfg: dict, video: Path, args: list[str],
            start_pat: str, end_pat: str, total: float) -> list[tuple[float, float]]:
    """跑一次 ffmpeg 检测并把 stderr 里的区间解析出来。

    检测失败一律返回空表：挑剪退回纯镜头粒度，不能因为一个滤波器不支持就整条不出片。
    """
    try:
        r = subprocess.run([cfg["ffmpeg"], "-hide_banner", "-nostats", "-i", str(video),
                            *args, "-f", "null", "-"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=1800)
    except (OSError, subprocess.SubprocessError):
        return []
    spans: list[tuple[float, float]] = []
    cur: float | None = None
    for line in (r.stderr or "").splitlines():
        m = re.search(start_pat, line)
        if m:
            cur = float(m.group(1))
            continue
        m = re.search(end_pat, line)
        if m and cur is not None:
            spans.append((cur, float(m.group(1))))
            cur = None
    if cur is not None and total > cur + 0.05:
        spans.append((cur, total))
    return spans


def quiet_spans(cfg: dict, video: Path, total: float) -> list[tuple[float, float]]:
    """没声音的区间。环境声也在内，所以只当参考，不当删除依据。"""
    return _detect(cfg, video, ["-vn", "-af", "silencedetect=noise=-35dB:d=0.9"],
                   r"silence_start:\s*([\d.]+)", r"silence_end:\s*([\d.]+)", total)


def frozen_spans(cfg: dict, video: Path, total: float) -> list[tuple[float, float]]:
    """画面不动的区间（静止空镜、镜头盖没开、对着墙）。"""
    return _detect(cfg, video, ["-an", "-vf", "freezedetect=n=-55dB:d=0.9"],
                   r"freeze_start:\s*([\d.]+)", r"freeze_end:\s*([\d.]+)", total)


def _cover(spans: list[tuple[float, float]], a: float, b: float) -> float:
    """spans 落在 [a,b] 里的总长度。"""
    tot = 0.0
    for x, y in spans:
        lo, hi = max(a, x), min(b, y)
        if hi > lo:
            tot += hi - lo
    return tot


def chips_of(shots: list[dict], chip_max: float = CHIP_MAX) -> list[dict]:
    """镜头 → 可挑的小块。长镜头等分切开，挑的粒度和短片一致。"""
    out: list[dict] = []
    for s in shots:
        a, b = float(s["start"]), float(s["end"])
        if b - a <= 1e-3:
            continue
        n = max(1, math.ceil((b - a) / chip_max))
        step = (b - a) / n
        for i in range(n):
            out.append({"start": round(a + i * step, 3),
                        "end": round(a + (i + 1) * step, 3)})
    return out


def score_chips(chips: list[dict], quiet: list[tuple[float, float]],
                frozen: list[tuple[float, float]]) -> list[dict]:
    """每块打一个「有东西看」的分：画面不动、又没环境声的部分扣掉。"""
    dead = quiet + frozen
    for c in chips:
        span = max(0.01, c["end"] - c["start"])
        c["alive"] = round(max(0.0, 1 - _cover(dead, c["start"], c["end"]) / span), 3)
    return chips


def pick_chips(chips: list[dict], target: float, min_len: float = 0.8) -> list[dict]:
    """按 alive 从高到低挑到 target，再按时间排回去、挨着的并成一段。

    不追求「平均分布」：挑剪的目的是留下有动静的部分，不是把原片按时长抽样。
    """
    total = sum(c["end"] - c["start"] for c in chips)
    if total <= target:
        chosen = list(chips)
    else:
        chosen, acc = [], 0.0
        for c in sorted(chips, key=lambda x: (-x["alive"], x["start"])):
            d = c["end"] - c["start"]
            # 快到目标时别硬塞一块大的：超一点点可以，超太多就把成片撑长了
            if acc >= target * 0.9 and acc + d > target * 1.06:
                continue
            chosen.append(c)
            acc += d
            if acc >= target:
                break
        if not chosen:
            chosen = sorted(chips, key=lambda x: -x["alive"])[:1]

    chosen.sort(key=lambda x: x["start"])
    segs: list[dict] = []
    for c in chosen:
        if segs and c["start"] - segs[-1]["end"] <= 0.35:
            segs[-1]["end"] = c["end"]
        else:
            segs.append({"start": c["start"], "end": c["end"]})
    segs = [s for s in segs if s["end"] - s["start"] >= min_len] or segs

    # 并完之后可能又超了：从最后一段尾巴上收，宁可少留半秒也别让成片超长
    def kept() -> float:
        return sum(s["end"] - s["start"] for s in segs)

    while len(segs) > 1 and kept() > target * 1.06 and segs[-1]["end"] - segs[-1]["start"] > min_len:
        over = kept() - target
        segs[-1]["end"] = round(segs[-1]["end"] - min(over, 0.5), 3)
        if segs[-1]["end"] - segs[-1]["start"] < min_len:
            segs.pop()
    return [{"start": round(s["start"], 3), "end": round(s["end"], 3)} for s in segs]


def _write_edl(edit_dir: Path, video: Path, total: float, segments: list[dict],
               topic: str, mute: dict) -> Path:
    edl = {
        "source": str(video),
        "duration": total,
        "segments": segments,
        "removed": [],
        "gaps": [],
        "topic": topic or None,
        # 没有模型参与，但 edl 的字段形状保持不变：下游（render/audit/编辑器）只认结构
        "llm": {"mode": "none", "model": "mute"},
        "mute": mute,
    }
    out = edit_dir / "edl.json"
    out.write_text(json.dumps(edl, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def write_mute_plan(cfg: dict, video: Path, edit_dir: Path, topic: str) -> None:
    """静音路的 EDL：短片整条保留，长片按镜头挑。

    用户关掉原片声音时，要的是「画面照原样、声音由旁白定」。这条路上 ASR 只剩副作用：
    实测一条 6.8s 喂鸽子素材，ASR 标出 2.1-4.5s「有声无字」，carve_holes 把它当画外音
    黑洞挖掉，成片只剩 3.2s（剪掉 52%）。挖黑洞那条规则是给「口播被家人打断、笑场」
    写的，对环境声根本不适用。
    """
    total = _duration(cfg, video)
    if total <= 0:
        raise SystemExit(f"素材时长读出来是 {total}，没法安排画面")

    short = float(cfg.get("plan", {}).get("short_keep") or SHORT_KEEP)
    target = float(cfg.get("plan", {}).get("mute_target") or MUTE_TARGET)

    if total <= max(short, target):
        segs = [{"start": 0.0, "end": round(total, 3)}]
        out = _write_edl(edit_dir, video, total, segs, topic,
                         {"mode": "keep", "target": target, "kept": round(total, 3)})
        print(f"不转写：这条只有 {total:.1f}s，整条保留（短片不切，关掉原片声音就不按人声剪）")
        print(f"→ {out}")
        return

    # ---- 长片：按画面挑 ----
    try:
        import shots as shots_mod
        cuts = shots_mod.scene_cuts(cfg, video)
        sh = shots_mod.shots_from_cuts(cuts, total)
    except (SystemExit, Exception) as e:  # noqa: BLE001 - 切镜头失败就按固定长度切
        print(f"  [warn] 镜头切分不可用（{type(e).__name__}），改按 5 秒一段挑")
        sh = [{"start": s, "end": min(total, s + 5.0)} for s in
              [i * 5.0 for i in range(math.ceil(total / 5.0))]]
    if not sh:
        sh = [{"start": 0.0, "end": total}]

    quiet = quiet_spans(cfg, video, total)
    frozen = frozen_spans(cfg, video, total)
    chips = score_chips(chips_of(sh), quiet, frozen)
    segs = pick_chips(chips, target)
    kept = sum(s["end"] - s["start"] for s in segs)
    dropped = max(0.0, total - kept)
    dead = sum((c["end"] - c["start"]) * (1 - c["alive"]) for c in chips)

    print(f"不转写：长片按镜头挑（原片 {total:.1f}s → 目标 {target:.0f}s）")
    print(f"  {len(sh)} 个镜头切成 {len(chips)} 块，其中 {dead:.1f}s 画面不动/没声音")
    print(f"  保留 {len(segs)} 段共 {kept:.1f}s，丢掉 {dropped:.1f}s")
    print("  保留段：" + ", ".join(f"{s['start']:.1f}-{s['end']:.1f}" for s in segs))

    out = _write_edl(edit_dir, video, total, segs, topic,
                     {"mode": "pick", "target": round(target, 3), "kept": round(kept, 3),
                      "dropped": round(dropped, 3), "shots": len(sh), "dead": round(dead, 3)})
    print(f"→ {out}")



def main() -> None:
    ap = argparse.ArgumentParser(description="生成剪辑清单 EDL")
    ap.add_argument("video", type=Path)
    ap.add_argument("--edit-dir", type=Path, default=None)
    ap.add_argument("--llm-mode", choices=["local", "online"], default=None)
    ap.add_argument("--max-cut-ratio", type=float, default=0.5,
                    help="模型删句时长占比上限，超过则报错（防模型乱删）")
    ap.add_argument("--topic", default=None,
                    help="本条视频的主题，只用于在可删范围内优先删，不放宽删除标准")
    ap.add_argument("--keep-all", action="store_true",
                    help="强制整条保留（不转写、不挑剪）")
    ap.add_argument("--mute", action="store_true",
                    help="静音路：不转写。短片整条保留，长片按镜头挑剪")
    args = ap.parse_args()

    cfg = config.load()
    video = args.video.resolve()
    edit_dir = (args.edit_dir or (video.parent / "edit")).resolve()
    topic = (args.topic or "").strip()
    if args.keep_all:
        total = _duration(cfg, video)
        if total <= 0:
            raise SystemExit(f"素材时长读出来是 {total}，没法整条保留")
        out = _write_edl(edit_dir, video, total, [{"start": 0.0, "end": round(total, 3)}],
                         topic, {"mode": "keep", "kept": round(total, 3)})
        print(f"不转写：整条 {total:.1f}s 全部保留（手动指定）")
        print(f"→ {out}")
        return
    if args.mute:
        write_mute_plan(cfg, video, edit_dir, topic)
        return
    tpath = edit_dir / "transcripts" / f"{video.stem}.json"
    if not tpath.exists():
        raise SystemExit(f"先跑转录：{tpath} 不存在")
    tr = json.loads(tpath.read_text(encoding="utf-8"))
    phrases = tr["phrases"]
    duration = float(tr["duration"])
    gaps = tr.get("gaps") or []
    if gaps:
        print(f"文稿含 {len(gaps)} 段有声无字区间，一并交给模型参考")
    topic = (args.topic or "").strip()
    if topic:
        print(f"主题：{topic}")

    delete_ids, note = ask(cfg, phrases, mode=args.llm_mode, gaps=gaps, topic=topic or None)

    if topic:
        # 主题只许「少删」，不许「多删」。
        # 实测：同一份文稿，加了主题后 9B 把两句正文一起删了（其中一句是
        # 主题正相关的「拖延的坏处」），而无主题时那两句是保留的。
        # 与其反复调提示词，不如用一次无主题结果当上界，取交集：
        #   · 主题认为某句切题 → 交集里就不删它（主题起作用）
        #   · 主题想多删 → 无主题那趟不同意，交集挡住（主题不能扩权）
        base_ids, base_note = ask(cfg, phrases, mode=args.llm_mode, gaps=gaps, topic=None)
        base = set(base_ids)
        dropped = [i for i in delete_ids if i not in base]
        delete_ids = sorted(set(delete_ids) & base)
        if dropped:
            print(f"  [guard] 主题让模型多删了 {len(dropped)} 句，已按无主题结果挡回："
                  + "、".join(f"「{phrases[i]['text'][:14]}」" for i in dropped[:4]))
            degrade.note("plan.topic_guard",
                         f"带主题时模型多删了 {len(dropped)} 句，已按无主题结果挡回，"
                         "这几句留在了片子里")
        if not note and base_note:
            note = base_note

    delete_ids = rescue_duplicates(phrases, delete_ids)
    delete_ids = rescue_retakes(phrases, delete_ids)
    removed = to_ranges(phrases, delete_ids)

    segments = drop_silent(complement(duration, removed), phrases)
    # 挖洞会切出「纯黑洞残段」（一个字都没有），再过一遍 drop_silent 清掉，
    # 否则会变成成片里一段没内容的空白。
    segments = drop_silent(carve_holes(segments, gaps, cfg["asr"]["hole_cut"]), phrases)
    segments = trim_edges(segments, phrases)

    kept = sum(s["end"] - s["start"] for s in segments)
    # 两个比例，别混用：
    #   model_ratio 只算「模型点名要删的句子」，用它防模型乱删（安全阀）
    #   real_ratio  是成片之外的全部内容，含段间空隙、挖掉的黑洞、尾部空白。
    # 旧版只报 model_ratio 却说是「占比」，实测报 20.3%、实际剪掉 39.3%。
    model_cut = sum(r["end"] - r["start"] for r in removed)
    model_ratio = model_cut / duration if duration else 0
    real_ratio = 1 - kept / duration if duration else 0

    print(f"删除 {len(removed)} 句")
    for r in removed:
        print(f"  - {r['start']:.1f}-{r['end']:.1f}  {r['reason']}")
    if note:
        print(f"  模型说明：{note}")
    if gaps:
        print(f"  挖掉有声无字黑洞 {len(gaps)} 段："
              + ", ".join(f"{g['start']:.1f}-{g['end']:.1f}({g['dur']:.1f}s)" for g in gaps))

    print(f"共 {duration:.1f}s，保留 {len(segments)} 段 / {kept:.1f}s，"
          f"模型删句 {model_ratio:.1%}，实际剪掉 {real_ratio:.1%}")
    if model_ratio > args.max_cut_ratio:
        raise SystemExit(f"模型删句占比 {model_ratio:.1%} 超过上限 {args.max_cut_ratio:.0%}，"
                         f"疑似误判，请检查或用 --max-cut-ratio 放宽")
    if real_ratio > 0.7:
        print(f"  [注意] 原片只有 {kept:.1f}s 是可用的，其余是重说、画外音和空白。"
              f"成片会很短，确认素材是否选错。")
        degrade.note("plan.short_material",
                     f"原片只有 {kept:.1f}s 可用（剪掉 {real_ratio:.0%}），成片很短，"
                     "确认素材是否选错")

    edl = {
        "source": str(video),
        "duration": duration,
        "segments": segments,
        "removed": removed,
        "gaps": gaps,
        "topic": topic or None,
        "llm": {"mode": args.llm_mode or cfg["llm"]["mode"],
                "model": config.llm_conf(cfg, args.llm_mode)["model"]},
    }
    out = edit_dir / "edl.json"
    out.write_text(json.dumps(edl, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"→ {out}")


if __name__ == "__main__":
    main()
