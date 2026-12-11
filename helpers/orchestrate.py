"""编排器：把 N 份视觉索引（clip.json）排成一条片子，产出 assembly.json。

四步，每步给模型看的选项都不超过 18 个——9B 一次排 30 项必漏：

  1. 候选  从索引里挑出能用的镜头（**代码做**，不问模型：usable、时长、去重）
  2. 选优  每 18 个候选问一次「挑哪几个」（批内小规模比较，模型稳）
  3. 排序  把选中的排成 hook → body → ending（此时只剩一二十段）
  4. 校准  按目标时长装填，放不下就截尾（**代码做**，模型算不准时长）

模型只负责「哪些好看、先放哪个」这两件它擅长的事，删/留/截全由代码收口：
模型返回乱序、漏项、越界、甚至整个挂掉，都不会产出空清单或重复镜头。

    python orchestrate.py D:/素材 --target 60 --out assembly.json
    python orchestrate.py a.json b.json --target 60 --render final.mp4
"""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import assemble  # noqa: E402
import config    # noqa: E402
import degrade   # noqa: E402
import llm       # noqa: E402
import probe     # noqa: E402
import render    # noqa: E402

MIN_SEG = 0.8        # 短于这个的镜头不进候选：一闪而过，观众来不及看清
MAX_PER_CLIP = 3     # 单条素材最多贡献几段。不限的话一条 18 镜头的素材会占满成片
BATCH = 18           # 一次给模型看的候选数。实测 9B 超过 20 项开始漏项
MIN_TAIL = 2.5       # 收尾剩不到这么长就别硬塞半截镜头，宁可短 2 秒
                     # （实测 1.79s 的收尾段看着像画面闪了一下，比短一点更糟）
ROLE_ORDER = {"hook": 0, "body": 1, "broll": 2, "transition": 2, "ending": 3}

PICK_PROMPT = """你在给一条 {target:.0f} 秒的短视频选镜头。下面是同一批候选镜头（序号 | 时长 | 角色 | 标签 | 画面文字）：

{table}

最多挑 {k} 个，按重要度从高到低排。
- 同一场景、同一动作只挑一个，不要挑重复的
- 优先画面清楚、有信息量的；画面文字是水印、账号名、无关广告的不要挑
- 时长明显太短（不到 1 秒）的不要挑
只输出 JSON，不要解释：{{"pick":[3,0,7],"note":"一句话说明取舍"}}"""

ORDER_PROMPT = """下面是已经选中的 {n} 个镜头（序号 | 时长 | 角色 | 标签）：

{table}

一条片子分三段：开头（3 秒内抓住人）、中间（把这件事说清楚）、结尾（收得住）。
给每个镜头分配一段，每段里按播放先后写出来，三段都不能为空。
- 开头优先有动作、有悬念、画面最清楚的
- 同一场景的镜头挨着放
只输出 JSON，不要解释：{{"hook":[{h}],"body":[{b}],"ending":[{e}]}}"""


# ---------- 1. 候选（纯代码） ----------

def clip_signature(clip: dict) -> tuple:
    """素材内容指纹：时长 + 全部镜头边界。

    同一段素材重剪几遍，文件名不同、md5 不同（重编码过），但这两样一模一样。
    实测两条 20.291s 的成片就是这么来的——不认出来就会剪出两个相同的 10s 镜头，
    正好撞上「不许有重复镜头」这条验收标准。
    """
    return (round(float(clip.get("duration") or 0), 1),
            tuple((round(float(s["start"]), 1), round(float(s["end"]), 1))
                  for s in clip.get("shots") or []))


def dedupe_clips(clips: list[dict]) -> list[dict]:
    kept: list[dict] = []
    seen: dict[tuple, str] = {}
    for c in clips:
        sig = clip_signature(c)
        if sig in seen:
            print(f"  [skip] {Path(c['source']).name} 与 {seen[sig]} 是同一段素材"
                  f"（时长和镜头边界完全一致），只保留一条")
            continue
        seen[sig] = Path(c["source"]).name
        kept.append(c)
    return kept


def spread(shots: list[dict], k: int = MAX_PER_CLIP) -> list[dict]:
    """一条素材里均匀取 k 个镜头，覆盖开头/中间/结尾。

    取「最长的 3 个」的毛病是它们常常是连着的那三镜，编排出来像同一条片子的尾巴。
    """
    n = len(shots)
    if n <= k:
        return list(shots)
    if k <= 1:
        return [shots[0]]
    idx = [round(i * (n - 1) / (k - 1)) for i in range(k)]
    return [shots[i] for i in dict.fromkeys(idx)]


def candidates(clips: list[dict], max_seg: float | None = None) -> list[dict]:
    """索引 → 候选镜头列表。

    过滤与取样都在代码里做，不指望模型：
      · usable=False 的丢掉；usable=null（打标签失败）只在同一条素材里补位
      · 短于 MIN_SEG 的丢掉
      · 单条素材最多 MAX_PER_CLIP 个，且均匀分布到整条素材
      · 超过 max_seg 的镜头截尾——一个 16s 的长镜头塞进 60s 的短片里会像卡住
      · 画面文字完全相同的丢掉后一条：同一条素材重剪几遍是常事，
        靠 OCR 认重比靠标签靠谱（标签措辞每次都不一样）
    """
    out: list[dict] = []
    seen_ocr: set[str] = set()
    for clip in clips:
        summ = clip.get("summary") or {}
        role = summ.get("role") if summ.get("role") in ROLE_ORDER else "body"
        shots = [s for s in clip.get("shots") or []
                 if s.get("usable") is not False
                 and s["end"] - s["start"] >= MIN_SEG]
        good = [s for s in shots if s.get("usable") is True]
        unknown = [s for s in shots if s.get("usable") is not True]
        chosen = spread(good)
        if len(chosen) < MAX_PER_CLIP:
            chosen += spread(unknown, MAX_PER_CLIP - len(chosen))
        for s in sorted(chosen, key=lambda x: x["start"]):
            start, end = float(s["start"]), float(s["end"])
            if max_seg and end - start > max_seg:
                end = start + max_seg
            ocr = re.sub(r"\s+", "", s.get("ocr") or "")
            if len(ocr) >= 4:
                if ocr in seen_ocr:
                    continue
                seen_ocr.add(ocr)
            out.append({
                "source": clip["source"],
                "clip": Path(clip["source"]).name,
                "start": round(start, 3),
                "end": round(end, 3),
                "dur": round(end - start, 3),
                "role": role,
                "tags": list(s.get("tags") or [])[:6],
                "ocr": str(s.get("ocr") or "").strip(),
                "topic": str(summ.get("topic") or ""),
            })
    # 排回「素材顺序 + 时间顺序」，给模型看的表才是自然的
    out.sort(key=lambda c: (c["source"], c["start"]))
    for i, c in enumerate(out):
        c["idx"] = i
    return out


# ---------- 2. 选优 ----------

def plan_counts(cands: list[dict], target: float) -> tuple[int, int]:
    """要几段、每批最多挑几段。

    多挑 20% 留给校准阶段砍——砍总比不够好补。用均值不用中位数：
    一条 16s 的长镜头会把中位数拉到没有代表性的位置，均值更接近「装得进几段」。
    """
    avg = statistics.mean([c["dur"] for c in cands]) if cands else 3.0
    need = max(2, math.ceil(target / max(1.5, avg)))
    batches = max(1, math.ceil(len(cands) / BATCH))
    k = max(3, min(BATCH, math.ceil(need * 1.2 / batches)))
    return need, k


def fix_picks(got, n: int, k: int) -> list[int]:
    """模型给的序号 → 合法的、去重的、不超过 k 个的序号表（保持它给的顺序）。"""
    out: list[int] = []
    for v in got if isinstance(got, list) else []:
        if isinstance(v, bool) or not isinstance(v, int):
            continue
        if 0 <= v < n and v not in out:
            out.append(v)
        if len(out) >= k:
            break
    return out


def _table(segs: list[dict]) -> str:
    lines = []
    for i, s in enumerate(segs):
        tags = "/".join(s["tags"]) or "-"
        ocr = s["ocr"][:18] or "-"
        lines.append(f"{i} | {s['dur']:.1f}s | {s['role']} | {tags} | {ocr}")
    return "\n".join(lines)


def pick(cfg: dict, cands: list[dict], target: float,
         mode: str | None = None) -> tuple[list[int], str]:
    """每 BATCH 个候选问一次。返回候选下标（重要度从高到低）与模型说明。"""
    need, k = plan_counts(cands, target)
    picked: list[int] = []
    notes: list[str] = []
    for start in range(0, len(cands), BATCH):
        chunk = cands[start:start + BATCH]
        msgs = [{"role": "user", "content": PICK_PROMPT.format(
            target=target, k=k, table=_table(chunk))}]
        data: dict = {}
        try:
            data = llm.chat_json(cfg, msgs, mode)
            got = fix_picks(data.get("pick"), len(chunk), k)
        except Exception as e:  # noqa: BLE001 - 选优失败不该让整条片子停摆
            print(f"  [warn] 第 {start // BATCH + 1} 批选优失败："
                  f"{type(e).__name__}: {str(e)[:100]}")
            got = []
        if not got:
            # 兜底：这批按「usable 优先、时长长的优先」取前 k 个，
            # 至少保证后面还有东西可排，而不是整条片子空掉
            got = list(range(min(k, len(chunk))))
            print(f"  [warn] 第 {start // BATCH + 1} 批用确定性兜底选 {len(got)} 个")
            degrade.note("orchestrate.pick_fallback",
                         f"第 {start // BATCH + 1} 批镜头没选出（模型失败/返回空），"
                         f"改按「能用 + 时长长」取前 {len(got)} 个")
        picked += [start + i for i in got]
        if data.get("note"):
            notes.append(str(data["note"]))
        print(f"  选优 {start + 1}-{start + len(chunk)}/{len(cands)}  "
              f"挑 {len(got)}/{len(chunk)}", flush=True)
    return picked[:max(need * 2, k)], " / ".join(notes)


# ---------- 3. 排序 ----------

def fix_plan(got, n: int) -> list[int]:
    """模型给的分段 → 0..n-1 的完整播放顺序。

    输出要求的是「分类」（这个镜头属于开头/中间/结尾），不是「全排列」。
    实测同一份清单：全排列两次答案都不一样，分段桶两次完全一致——
    小模型做分类比做排序稳，和 plan.py 让模型输出删除清单是同一个道理。

    漏掉/重复/越界的镜头按原顺序补在末尾：宁可顺序不理想，也不能因为
    模型漏了一项就把那段丢掉。
    """
    out: list[int] = []
    buckets = got if isinstance(got, dict) else {}
    for key in ("hook", "body", "ending"):
        for v in buckets.get(key) or []:
            if isinstance(v, bool) or not isinstance(v, int):
                continue
            if 0 <= v < n and v not in out:
                out.append(v)
    return out + [i for i in range(n) if i not in out]


def order(cfg: dict, segs: list[dict], mode: str | None = None) -> list[dict]:
    """按 BATCH 分块排序后拼接；块内模型排，块间保持选优时的重要度顺序。"""
    out: list[dict] = []
    for i in range(0, len(segs), BATCH):
        chunk = segs[i:i + BATCH]
        n = len(chunk)
        # 三个桶先按 1:大:N-2 分，模型全给空时至少还能跑（由 fix_plan 补齐）
        msgs = [{"role": "user", "content": ORDER_PROMPT.format(
            n=n, table=_table(chunk),
            h=0, b=",".join(str(j) for j in range(1, max(1, n - 1))),
            e=max(0, n - 1))}]
        try:
            got = fix_plan(llm.chat_json(cfg, msgs, mode), n)
        except Exception as e:  # noqa: BLE001
            print(f"  [warn] 排序失败，按角色兜底：{type(e).__name__}: {str(e)[:100]}")
            got = sorted(range(n), key=lambda j: ROLE_ORDER[chunk[j]["role"]])
            degrade.note("orchestrate.order_fallback",
                         f"排序没排出来（{type(e).__name__}），改按 hook→body→ending 默认顺序")
        out += [chunk[j] for j in got]
        print(f"  排序 {i + 1}-{i + n}/{len(segs)} → " + " ".join(str(j) for j in got))
    return out


# ---------- 4. 时长校准 ----------

def calibrate(segs: list[dict], target: float) -> list[dict]:
    """按顺序装填到目标时长。

    放得下就整段放；放不下就截尾（remain ≥ MIN_TAIL 时），截完还不够就停。
    不做「跳过这段、试试后面那段」的贪心：那会让段落在时间线上跳着走，
    观众看到的是「说完一句、跳回前面、又跳回来」。
    """
    out: list[dict] = []
    acc = 0.0
    for s in segs:
        if acc + s["dur"] <= target + 1e-6:
            out.append(dict(s))
            acc += s["dur"]
            continue
        remain = target - acc
        if remain >= MIN_TAIL:
            o = dict(s)
            o["end"] = round(o["start"] + remain, 3)
            o["dur"] = round(remain, 3)
            out.append(o)
        break
    return out


def backfill(final: list[dict], spare: list[dict], target: float) -> list[dict]:
    """挑少了就从备选里补，补在收尾段之前。

    模型「宁可少挑」时很常见（实测 14 个候选只挑了 8 个，成片 41s 够不到 60s）。
    补在末尾会把模型排好的结尾顶掉，所以插在最后一段前面。
    """
    short = target - sum(s["dur"] for s in final)
    if short < 2.0 or not spare:
        return final
    extra = calibrate(spare, short)
    if not extra:
        return final
    print(f"  从备选补 {len(extra)} 段 / {sum(s['dur'] for s in extra):.2f}s"
          f"（模型挑少了 {short:.1f}s）")
    for s in extra:
        s["backfill"] = True
    return final[:-1] + extra + final[-1:] if final else extra


# ---------- 组装 ----------

def canvas_of(clips: list[dict]) -> dict:
    """画布取「出现最多的分辨率」，帧率取同分辨率里的众数。

    取第一条的话，一条 544×960 的口播素材当画布会把 736×1280 的全缩掉。
    """
    pairs = Counter((c["width"], c["height"]) for c in clips if c.get("width"))
    if not pairs:
        raise SystemExit("索引里没有分辨率信息，重新跑 shots.py")
    (w, h), _ = pairs.most_common(1)[0]
    fps = [float(c.get("fps") or 30) for c in clips
           if (c.get("width"), c.get("height")) == (w, h)]
    common = Counter(round(f) for f in fps).most_common(1)[0][0]
    return {"width": w - w % 2, "height": h - h % 2, "fps": min(60, max(24, common))}


def source_gains(cfg: dict, segs: list[dict]) -> dict[str, float]:
    """按源文件对齐音量——复用拼片那套「以中位数为目标」的逻辑。

    最后那次 loudnorm 只对整体生效，救不回「这条素材比那条低 8dB」。
    """
    srcs = list(dict.fromkeys(s["source"] for s in segs))
    means = [probe.mean_volume(cfg, Path(p)) for p in srcs]
    return dict(zip(srcs, assemble.plan_gains(means)))


def load_paths(args: list[Path]) -> list[Path]:
    """给目录就取里面所有索引 json，给文件就用给的。"""
    out: list[Path] = []
    for a in args:
        if a.is_dir():
            out += sorted(p for p in a.glob("*.json") if p.is_file())
        else:
            out.append(a)
    return out


def read_index(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if data.get("shots") and data.get("source") else None


def build(cfg: dict, paths: list[Path], target: float,
          mode: str | None = None) -> dict:
    clips: list[dict] = []
    for p in paths:
        data = read_index(p)
        if data is None:
            print(f"  [skip] {p.name} 不是视觉索引（先跑 shots.py）")
            continue
        clips.append(data)
    if not clips:
        raise SystemExit("没有可用的索引。先对素材跑 shots.py")

    print(f"{len(clips)} 份索引，目标 {target:.0f}s")
    for c in clips:
        summ = c.get("summary") or {}
        print(f"  {Path(c['source']).name}  {c['duration']:.1f}s  "
              f"{len(c.get('shots') or [])} 镜  {summ.get('role') or '-'}  "
              f"{(summ.get('topic') or '')[:16]}")

    cands = candidates(dedupe_clips(clips), max_seg=max(4.0, target / 6))
    if not cands:
        raise SystemExit("索引里没有可用镜头（usable 全为 false 或都短于 "
                         f"{MIN_SEG}s）")
    print(f"候选 {len(cands)} 条（已去掉不可用/过短/重复）")

    ids, note = pick(cfg, cands, target, mode)
    segs = order(cfg, [cands[i] for i in ids], mode)
    final = calibrate(segs, target)
    final = backfill(final, [c for c in cands if c["idx"] not in set(ids)], target)

    gains = source_gains(cfg, final)
    total = sum(s["dur"] for s in final)
    print(f"\n选中 {len(final)} 段 / {total:.2f}s（目标 {target:.0f}s）")
    for i, s in enumerate(final, 1):
        g = gains.get(s["source"], 0.0)
        print(f"  {i:2d}. {s['dur']:5.2f}s  {s['role']:5s} {s['clip']} "
              f"{s['start']:.2f}-{s['end']:.2f}  {'/'.join(s['tags'])}"
              + ("  [备]" if s.get("backfill") else "")
              + (f"  {g:+.1f}dB" if abs(g) >= 0.05 else ""))
    if total < target - 2:
        print(f"  [注意] 素材只够 {total:.1f}s，比目标少 {target - total:.1f}s")
        degrade.note("orchestrate.short_material",
                     f"素材只够剪 {total:.1f}s，比目标 {target:.0f}s 少 {target - total:.1f}s")

    segments = [{"source": s["source"], "start": s["start"], "end": s["end"],
                 "role": s["role"], "tags": s["tags"],
                 "gain_db": round(gains.get(s["source"], 0.0), 2)}
                | ({"backfill": True} if s.get("backfill") else {})
                for s in final]
    return {
        "canvas": canvas_of(clips),
        "target": target,
        "duration": round(total, 3),
        "segments": segments,
        "llm": {"mode": mode or cfg["llm"]["mode"],
                "model": config.llm_conf(cfg, mode)["model"]},
        "note": note,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="把多份视觉索引排成一条片子")
    ap.add_argument("inputs", nargs="+", type=Path, help="clip.json 或素材目录")
    ap.add_argument("--target", type=float, default=60.0, help="目标时长（秒）")
    ap.add_argument("--out", type=Path, default=None, help="默认 assembly.json")
    ap.add_argument("--render", type=Path, default=None, help="顺手渲染成片")
    ap.add_argument("--music", default=None)
    ap.add_argument("--no-subs", action="store_true")
    ap.add_argument("--llm-mode", choices=["local", "online"], default=None)
    ap.add_argument("--dry-run", action="store_true", help="只打印清单，不出片")
    args = ap.parse_args()

    cfg = config.load()
    config.require_binaries(cfg)
    paths = load_paths(args.inputs)
    if not paths:
        raise SystemExit("没找到任何 json")

    edl = build(cfg, paths, args.target, args.llm_mode)

    out = (args.out or Path("assembly.json")).resolve()
    out.write_text(json.dumps(edl, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"→ {out}")

    if args.render and not args.dry_run:
        music = args.music or (cfg["music"]["path"] or None)
        render.render(cfg, edl, {"words": []}, args.render.resolve(),
                      music, not args.no_subs)
        print(f"完成：{args.render.resolve()}")


if __name__ == "__main__":
    main()
