"""按 EDL 渲染成片：分段剪切 → 无损拼接 → 混 BGM → 烧字幕 → 两遍响度归一。

对齐 video-use 的几条硬规则：
  · 剪切边界落在词边界附近，边缘留 60ms，避免半句话
  · 每段音频头尾 30ms 淡入淡出，消除爆音
  · 字幕是滤镜链最后一步，不被任何叠图遮挡
  · BGM 用 sidechain 跟着人声自动避让，成片统一 -14 LUFS
  · `--mute-source` 时原片音轨整条不接进来，只留旁白和配乐（素材本身有杂音的场合）
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import bgm
import canvas as canvas_util
import config
import degrade
import fonts
import subtitle

# 低于这个电平就当作「整条轨没有声音」。数字静音实测是 -inf，-70 已经足够宽松，
# 不会误伤「录得偏轻但确实有人说话」的素材（那类在 -40 上下）。
SILENT_DB = -70.0

# 限幅上限 0.75 ≈ -2.5dBFS，不是 -1.0dBFS：这条链上的音频要过两次 AAC（render 一次、
# cover.py 贴封面再一次），每编一次码真峰值还会再抬 0.5~1dB。实测 limit=0.891（-1.0dBFS）
# 时 body 是 -0.88、成片 TP 却到 +0.10（削波）；压到 0.75 后 body -1.85 / 成片 -2.01，
# 响度仍是 -14.1 LUFS，听不出代价。
TP_CEIL = 0.75

# ── P6 缓存 ──────────────────────────────────────────────────────────────
# 开关只在排查时用：`VU_RENDER_CACHE=0` 回到 P5 那套「全量重渲」老路径，
# 输出的字节应当与改造前完全一致（这是出问题时唯一的退路）。
CACHE_ENABLED = os.environ.get("VU_RENDER_CACHE", "1").strip().lower() not in (
    "0", "false", "off", "no")
# 成片编码的切块粒度（秒）。太小 → 每个块都要重开 GOP，画质与体积变差；
# 太大 → 改一条字幕要重编更多内容。10~20s 是实测下来的甜点。
CHUNK_MIN = 6.0
CHUNK_MAX = 20.0

# 缓存键的版本号：改了编码参数/滤镜链的含义就 +1，老缓存自动作废。
CACHE_VER = 1


def _sha(obj) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _sig(p: Path | None) -> list:
    """文件指纹：路径 + 大小 + mtime。够用且几乎不要钱（不算内容哈希）。"""
    if p is None:
        return ["", -1, -1]
    try:
        st = Path(p).stat()
        return [str(p), st.st_size, int(st.st_mtime)]
    except OSError:
        return [str(p), -1, -1]


def seg_keys(cfg: dict, src: Path | None, segments: list[dict],
             canvas: tuple[int, int, int, str] | None) -> list[str]:
    """每段的缓存键。凡是影响 `seg_XXXX.mp4` 字节的东西都必须进键里：

    源文件指纹、入出点、画布、增益、以及**本段自己的淡入淡出**（它由相邻段的
    转场决定，所以改一个转场会恰好弄脏两段的缓存，不多不少）。
    """
    plan, _ = transition_plan(segments)
    keys = []
    for i, s in enumerate(segments):
        seg_src = Path(s["source"]) if s.get("source") else src
        fi, fic, fo, foc = plan[i] if i < len(plan) else (0.0, "black", 0.0, "black")
        keys.append(_sha({
            "v": CACHE_VER,
            "src": _sig(seg_src),
            "in": round(float(s["start"]), 3),
            "out": round(float(s["end"]), 3),
            "canvas": list(canvas) if canvas else None,
            "gain": round(float(s.get("gain_db") or 0), 2),
            "mute": bool(s.get("mute")),
            "fade": [round(fi, 3), fic, round(fo, 3), foc],
            "enc": [cfg["render"]["crf_segment"], cfg["render"]["preset"],
                    str(cfg["ffmpeg"])],
        }))
    return keys


def chunk_spans(segments: list[dict], cues: list[dict] | None,
                min_s: float = CHUNK_MIN, max_s: float = CHUNK_MAX) -> list[tuple]:
    """把成片切成若干块，块边界只落在**段接缝**上（那里本来就是关键帧）。

    装到 `max_s` 才切（块少 → GOP 重开得少 → 画质与体积更接近原来的一遍过）：
    到点了如果正卡在一条字幕中间，就退回到最近一个「没有字幕显示」的接缝；
    退不回去（整段都在说话）就在原地切——跨界的字幕会被拆到两块里，
    时间轴数学上仍然对得上。
    结果只由 (段时长, 字幕时间) 决定，同一份片子每回切得一样 —— 缓存键才稳定。
    """
    cues = cues or []
    spans = []
    t0 = 0.0
    idx0 = 0
    acc = 0.0
    cand: tuple[float, int] | None = None      # 本块内最近一个「干净」接缝
    i = 0
    n = len(segments)
    while i < n:
        acc += float(segments[i]["end"]) - float(segments[i]["start"])
        if i == n - 1:
            spans.append((t0, acc, idx0, i + 1))
            break
        elapsed = acc - t0
        clean = not any(float(c["start"]) < acc - 1e-9 < float(c["end"]) for c in cues)
        if clean and elapsed >= min_s:
            cand = (acc, i + 1)
        if elapsed >= max_s:
            if clean:
                cut = (acc, i + 1)
            elif cand and cand[0] - t0 >= min_s:
                cut = cand                    # 退回最近的干净接缝
            else:
                cut = (acc, i + 1)            # 一行字幕贯到底，只能硬切
            spans.append((t0, cut[0], idx0, cut[1]))
            t0, idx0 = cut
            acc = cut[0]
            cand = None
            i = cut[1]                        # 从这里接着往后装
            continue
        i += 1
    return spans


def _cue_shape(c: dict) -> list:
    return [round(float(c["start"]), 3), round(float(c["end"]), 3), str(c.get("text") or "")]


def chunk_key(cfg: dict, keys: list[str], t0: float, t1: float,
              cues: list[dict], with_subs: bool, style: dict) -> str:
    """一块的缓存键：本块涉及的各段 + 与本块时间有交集的字幕 + 字幕样式。

    只收「有交集」的字幕，所以改第 100 秒的一条字幕，只有包含它的那一块变脏。
    """
    inner = [c for c in cues
             if float(c["end"]) > t0 + 1e-6 and float(c["start"]) < t1 - 1e-6]
    return _sha({
        "v": CACHE_VER,
        "segs": keys,
        "span": [round(t0, 3), round(t1, 3)],
        "cues": [_cue_shape(c) for c in inner],
        "subs": bool(with_subs),
        "style": style,
    })


def audio_key(cfg: dict, keys: list[str], voice_mp3: Path | None, speed: float,
              mute_source: bool, music: str | None, duration: float,
              atracks: list[dict] | None = None) -> str:
    """音轨的缓存键：只由「音轨的输入」决定，与字幕无关。

    这是 P6 最快的一刀——字幕改一个字，音轨一个字节都没变，
    两次全片解码的响度测量（182s 片子实测 6.0s）整段跳过。
    连「烧不烧字幕」都不进键：那件事只影响画面。

    `atracks` 是音频轨上的素材（P10）：它们的路径、起点、取段、音量任何一项变了，
    整条音轨就得重编——音轨是整条级缓存，没有按段切。
    """
    return _sha({
        "v": CACHE_VER,
        "segs": keys,                       # joined.mp4 的音轨来自这些段
        "vo": _sig(voice_mp3),
        "speed": round(float(speed), 4),
        "mute": bool(mute_source),
        "bgm": _sig(Path(music)) if music else None,
        "music": [cfg["music"].get(k) for k in
                  ("bgm_offset_db", "duck_db", "loop_xfade", "max_gain_db")],
        "lufs": cfg["render"]["lufs"],
        "dur": round(float(duration), 3),
        "ext": [[_sig(Path(str(t.get("path") or ""))),
                 round(float(t.get("start") or 0), 3),
                 round(float(t.get("in") or 0), 3),
                 round(float(t.get("out") or 0), 3),
                 round(float(t.get("gain_db") or 0), 2)]
                for t in (atracks or [])],
    })


def _prune(cache_root: Path, keep: dict[str, set[str]]) -> int:
    """删掉本次没用到的缓存文件，`.work/cache` 不会随剪辑次数无限长。"""
    removed = 0
    for sub, kept in keep.items():
        d = cache_root / sub
        if not d.is_dir():
            continue
        for f in d.iterdir():
            if f.is_file() and f.stem not in kept:
                try:
                    f.unlink()
                    removed += 1
                except OSError:
                    pass
    return removed


def _run(cmd: list[str], cwd: Path | None = None) -> str:
    r = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise SystemExit(f"ffmpeg 失败：\n{' '.join(cmd[:8])} ...\n{r.stderr[-1500:]}")
    return r.stderr


def extract(cfg: dict, src: Path | None, segments: list[dict], work: Path,
            canvas: tuple[int, int, int, str] | None = None,
            cache_dir: Path | None = None, keys: list[str] | None = None,
            hits: list | None = None) -> Path:
    """逐段重编码剪切（-ss 在 -i 前，重编码下是帧精确的），保证切点准确。

    段里自带 `source` 时以它为准——一条 EDL 可以依次从多个文件里取段（打散重组）。
    `canvas` 给了就统一画布（scale+pad/crop/blur+setsar+fps），横竖混拼不花屏；
    **不给则滤镜链与改造前逐字相同**，单文件流程不受影响。

    `cache_dir` + `keys` 给了就走段缓存：键一样的段直接引用缓存文件，不再编码。
    `hits` 传一个 list 回来数命中数（只用于打日志）。
    """
    parts = []
    plan, tnotes = transition_plan(segments)
    for n in tnotes:
        print(f"  转场：{n}")
    for i, s in enumerate(segments):
        dur = s["end"] - s["start"]
        seg_src = Path(s["source"]) if s.get("source") else src
        if seg_src is None:
            raise SystemExit("EDL 没写 source：顶层和段里都没有，不知道该切哪个文件")
        out = work / f"seg_{i:04d}.mp4"

        key = keys[i] if keys and i < len(keys) else None
        cached = (cache_dir / f"{key}.mp4") if (cache_dir and key) else None
        if cached is not None and cached.exists() and cached.stat().st_size > 0:
            parts.append(cached.resolve().as_posix())
            if hits is not None:
                hits.append(key)
            print(f"  segment {i + 1}/{len(segments)}  复用缓存", flush=True)
            continue

        vf = ""
        if canvas:
            w, h, fps, fit = canvas
            vf = canvas_util.fit_filter(fit, w, h, fps)
        # 转场做在段内：本段末尾渐暗 / 本段开头渐亮。位置与音频那对 afade 一致。
        # blur 的滤镜串自带分号分段，fade 只能接在**整串末尾**（也就是最后一个
        # 分号段的输出上），所以统一往后追加，不要按逗号拆开重排。
        fade_in, fade_in_c, fade_out, fade_out_c = plan[i] if i < len(plan) else (0.0, "black", 0.0, "black")
        if fade_in > 0:
            vf += f"{',' if vf else ''}fade=t=in:st=0:d={fade_in:.3f}:color={fade_in_c}"
        if fade_out > 0:
            vf += (f"{',' if vf else ''}fade=t=out:st={max(0.0, dur - fade_out):.3f}:"
                   f"d={fade_out:.3f}:color={fade_out_c}")
        # 音量对齐放在淡入淡出之前：先摆平电平，再遮接缝
        gain = float(s.get("gain_db") or 0)
        if s.get("mute"):
            # 静音用 volume=0，**不用 -an**：concat demuxer 拼接时只要有一段没音轨，
            # `-c copy` 就会错位甚至直接失败。静音 aac 几乎不占体积，保住结构一致更要紧。
            af = ["volume=0"]
        elif abs(gain) >= 0.05:
            af = [f"volume={gain:.2f}dB"]
        else:
            af = []
        af += ["afade=t=in:st=0:d=0.03",
               f"afade=t=out:st={max(0.0, dur - 0.03):.3f}:d=0.03"]

        cmd = [cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
               "-ss", f"{s['start']:.3f}", "-t", f"{dur:.3f}", "-i", str(seg_src)]
        if vf:
            cmd += ["-vf", vf]
        cmd += ["-c:v", "libx264", "-crf", str(cfg["render"]["crf_segment"]),
                "-preset", cfg["render"]["preset"], "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                "-af", ",".join(af), str(out)]
        _run(cmd)
        if cached is not None:
            cached.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(out, cached)
        parts.append(out.name)
        tag = f"  @{seg_src.name}" if s.get("source") else ""
        print(f"  segment {i + 1}/{len(segments)}  {s['start']:.2f}-{s['end']:.2f}{tag}",
              flush=True)

    lst = work / "concat.txt"
    lst.write_text("".join(f"file '{p}'\n" for p in parts), encoding="utf-8")
    joined = work / "joined.mp4"
    _run([cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
          "-f", "concat", "-safe", "0", "-i", lst.name, "-c", "copy", joined.name], cwd=work)
    return joined


def encode_chunked(cfg: dict, joined: Path, work: Path, segments: list[dict],
                   cues: list[dict], with_subs: bool, width: int, height: int,
                   margin_ratio: float | None, keys: list[str], cache_root: Path
                   ) -> tuple[Path, dict]:
    """把成片编码切成块，只重编「键变了」的块，再无损拼回来。

    为什么必须切块：烧字幕是在编码里做的，字幕一改整条片子就得重编（182s 样本
    实测 6.3s）。切块后改一条字幕只脏一块，其余块直接复用（各块都是独立编码的
    mp4，`-c copy` 就能拼，不需要重编）。

    音频不在这里做：它是整条独立编码的，与字幕无关，见 `audio_key` 那段。
    """
    style = [width, height, cfg["subtitle"]["font"],
             round(float(margin_ratio if margin_ratio is not None
                         else cfg["subtitle"].get("margin_ratio", 0.06)), 4),
             cfg["render"]["crf_final"], cfg["render"]["preset"], str(cfg["ffmpeg"])]
    spans = chunk_spans(segments, cues if with_subs else [])
    chunk_dir = cache_root / "chunk"
    chunk_dir.mkdir(parents=True, exist_ok=True)
    need_subs = bool(with_subs and cues)
    opt = ":fontsdir=." if (need_subs and _prepare_font(work, cfg["subtitle"]["font"])) else ""
    parts: list[str] = []
    stat = {"chunks": len(spans), "hit": 0, "dirty": 0, "keys": []}
    for n, (t0, t1, a, b) in enumerate(spans):
        ck = chunk_key(cfg, keys[a:b], t0, t1, cues if with_subs else [], with_subs, style)
        stat["keys"].append(ck)
        dst = chunk_dir / f"{ck}.mp4"
        if dst.exists() and dst.stat().st_size > 0:
            stat["hit"] += 1
            parts.append(dst.resolve().as_posix())
            continue
        stat["dirty"] += 1
        inner = ([c for c in cues
                  if float(c["end"]) > t0 + 1e-6 and float(c["start"]) < t1 - 1e-6]
                 if need_subs else [])
        vf: list[str] = []
        if inner:
            # 块内字幕改成以本块起点为 0 的时间轴：`-ss` 之后 PTS 从 0 开始，
            # 直接把全片时间的 ass 塞进去会整块错位。
            shifted = [{"start": round(float(c["start"]) - t0, 3),
                        "end": round(float(c["end"]) - t0, 3),
                        "text": c["text"]} for c in inner]
            ass = work / f"chunk_{n:04d}.ass"
            subtitle.write_ass(shifted, ass, width, height, cfg["subtitle"]["font"],
                               margin_ratio=(margin_ratio if margin_ratio is not None
                                             else cfg["subtitle"].get("margin_ratio", 0.06)))
            # setpts 兜底：不同 ffmpeg 对 `-ss` 后时间戳归零的处理不完全一致，
            # 显式归零，字幕时间才对得上。
            vf = ["setpts=PTS-STARTPTS", f"subtitles={ass.name}{opt}"]
        tmp = work / f"chunk_{n:04d}.mp4"
        cmd = [cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
               "-ss", f"{t0:.3f}", "-t", f"{t1 - t0:.3f}", "-i", joined.name]
        if vf:
            cmd += ["-vf", ",".join(vf)]
        cmd += ["-an", "-c:v", "libx264", "-crf", str(cfg["render"]["crf_final"]),
                "-preset", cfg["render"]["preset"], "-pix_fmt", "yuv420p",
                "-video_track_timescale", "90000", str(tmp)]
        _run(cmd, cwd=work)
        shutil.copy2(tmp, dst)
        parts.append(dst.resolve().as_posix())
        print(f"  块 {n + 1}/{len(spans)} 重编 {t0:.2f}-{t1:.2f}s（{len(inner)} 条字幕）",
              flush=True)

    lst = work / "chunks.txt"
    lst.write_text("".join(f"file '{p}'\n" for p in parts), encoding="utf-8")
    video = work / "video_joined.mp4"
    _run([cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
          "-f", "concat", "-safe", "0", "-i", lst.name, "-c", "copy", video.name], cwd=work)
    return video, stat


def load_edited_subs(edit_dir: Path) -> list[dict] | None:
    """编辑器里改过的字幕（subs.json）。有它就不再从旁白推字幕。

    存在即生效：用户在编辑器里改完导出，才希望它盖过自动生成的版本；没改过就没有这个
    文件，一切照旧。所以「一个文件的有无」就是开关，不需要再记一个 flag。
    """
    p = edit_dir / "subs.json"
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print(f"  [warn] subs.json 读不出来（{e}），这次按自动生成的字幕出片")
        degrade.note("render.subs_unreadable",
                     "subs.json 坏了，这次没用你改过的字幕，用的是按旁白自动生成的版本")
        return None
    cues = []
    for c in data.get("cues") or []:
        text = str(c.get("text") or "").strip()
        if not text:
            continue
        try:
            start, end = float(c["start"]), float(c["end"])
        except (KeyError, TypeError, ValueError):
            continue
        cues.append({"start": max(0.0, start), "end": max(0.0, end), "text": text})
    cues.sort(key=lambda x: x["start"])
    return cues or None


def _frame_size(cfg: dict, video: Path) -> tuple[int, int] | None:
    """素材的真实画面尺寸。读不出来返回 None，调用方保留旧默认值。"""
    r = subprocess.run([cfg["ffprobe"], "-v", "error", "-select_streams", "v:0",
                        "-show_entries", "stream=width,height", "-of", "csv=p=0",
                        str(video)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        w, h = (int(x) for x in (r.stdout or "").strip().split(",")[:2])
    except ValueError:
        return None
    return (w - w % 2, h - h % 2) if w > 0 and h > 0 else None


def _fit_chars(cfg: dict, width: int, height: int) -> int:
    """一行能放几个字。

    配置里的 `max_chars` 是按横屏调的（14 字），放进 1080×1920 的竖屏会冲出画面：
    字号是 `height × 0.048`（见 subtitle.write_ass），竖屏 92px，14 字就是 1288px，
    比可用宽度还宽。这里按画幅反算，横屏维持配置值不变。
    """
    base = int(cfg["subtitle"]["max_chars"] or 14)
    if not width or not height:
        return base
    ratio = 0.048 if height > width else 0.058
    size = max(28, round(height * ratio))
    fit = int(width * 0.88 / max(1, size))       # 左右各留 6% 边距
    return max(6, min(base, fit))                # 再紧也留 6 个字，否则不成句


def _wrap_cues(cues: list[dict], cfg: dict, max_chars: int | None = None) -> list[dict]:
    """改过的字幕是单行文本，烧之前按配置折成两行（编辑器里不存折行）。"""
    mc = int(max_chars or cfg["subtitle"]["max_chars"])
    ml = int(cfg["subtitle"]["max_lines"])
    return [dict(c, text=subtitle.wrap(c["text"], mc, ml)) for c in cues]


def transition_plan(segments: list[dict]) -> tuple[list[tuple[float, str, float, str]], list[str]]:
    """把 segments 里的转场算成「每段自己的渐入/渐出」。返回（计划, 人话说明）。

    每条是 `(渐入秒, 渐入颜色, 渐出秒, 渐出颜色)`，都是 0 表示没有。

    两个必须记住的约束：

    1. **只做不吃时长的黑场/白场**：A 的后半截渐暗 + B 的前半截渐亮，各占 `dur/2`，
       总长一丝不变，所以旁白和字幕一句都不用重算。叠化（xfade）要让两段同时出现，
       总长必然少掉一个转场时长——配音是按老总长合成好的，少 0.4s 就「话音没落画面就断」。
    2. **必须做在段内（extract 里逐段编码时加），不能串在成片的滤镜链上**：
       `fade=in` 在 start_time 之前输出的是纯黑，串在 `fade=out` 后面会把前面整段的
       亮部一起乘掉——实测整片变黑、只剩烧上去的字幕。段内做就没有这个问题，因为
       每段是独立编码的，滤镜只影响自己这一段。
    """
    n = len(segments)
    ins = [(0.0, "black")] * n
    outs = [(0.0, "black")] * n
    notes: list[str] = []
    for i, s in enumerate(segments):
        tr = s.get("trans") if isinstance(s.get("trans"), dict) else None
        if not tr or i >= n - 1:
            continue
        color = str(tr.get("type") or "black")
        if color not in ("black", "white"):
            notes.append(f"第 {i + 1} 段的转场类型「{color}」不认识，已跳过")
            continue
        want = float(tr.get("dur") or 0.0)
        dur = float(s["end"]) - float(s["start"])
        nxt = float(segments[i + 1]["end"]) - float(segments[i + 1]["start"])
        d = min(want, dur, nxt, 2.0)
        if d < 0.12:
            notes.append(f"第 {i + 1} 段的转场只有 {d:.2f}s，太短，已跳过")
            continue
        if d < want - 1e-6:
            notes.append(f"第 {i + 1} 段的转场按 {want:.2f}s 要的，"
                         f"但两边片段不够长，实际按 {d:.2f}s 做")
        half = d / 2
        outs[i] = (half, color)
        ins[i + 1] = (half, color)
        notes.append(f"{i + 1}→{i + 2} 段之间 {d:.2f}s "
                     f"{'白场' if color == 'white' else '黑场'}")
    return [(a[0], a[1], b[0], b[1]) for a, b in zip(ins, outs)], notes


def _prepare_font(work: Path, font: str) -> bool:
    """把字体拷进工作目录，用相对 fontsdir，绕开 Windows 路径转义问题。"""
    src = fonts.resolve(font)
    if src and src.exists():
        shutil.copy2(src, work / src.name)
        return True
    print(f"  [warn] 未找到字体 {font}，回退系统字体解析")
    degrade.note("render.font_fallback",
                 f"没找到字体 {font}，字幕交给系统匹配，字形和字宽可能变")
    return False


def load_voiceover(edit_dir: Path) -> dict | None:
    """旁白是可选输入：有 voiceover.json 就混进去，没有就按原样出片。"""
    p = edit_dir / "voiceover.json"
    if not p.exists():
        return None
    data = json.loads(p.read_text(encoding="utf-8"))
    if not data.get("words"):
        return None
    return data


def voice_cues(vo: dict, delay: float, duration: float) -> list[dict]:
    """旁白词表 → 成片时间轴。渲染时可能整体加速过，时间戳要同步缩放。"""
    speed = float(vo.get("speed") or 1.0) or 1.0
    out = []
    for w in vo["words"]:
        start = w["start"] / speed + delay
        end = w["end"] / speed + delay
        if start >= duration:
            break
        out.append({"text": w["text"], "start": start, "end": min(end, duration), "seg": 0})
    return out


def _silence(cfg: dict, duration: float, out: Path, work: Path) -> Path:
    """落一条等长静音轨。原声、旁白、配乐都没有时用它顶上。"""
    _run([cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
          "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
          "-t", f"{duration:.3f}", "-c:a", "pcm_f32le", out.name], cwd=work)
    return out


def build_voice(cfg: dict, joined: Path, work: Path, duration: float,
                voice: str | None, voice_speed: float = 1.0,
                mute_source: bool = False) -> Path:
    """先把人声轨单独落成 wav（原声 + 旁白）。

    配乐的音量和避让都要按这条轨来定，所以必须在混配乐之前拿到它，
    否则只能拿一个固定 dB 去猜「人声有多大」——那就是换首歌就听不见的根因。

    `mute_source` 是用户取消勾了「保留原片声音」：原片那条轨整条不接进来
    （人声和环境音一起没有，这正是「素材有杂音」时想要的效果）。
    没有旁白时落一条等长静音轨，后面的混音/归一照常按「有音轨、没声音」走。
    """
    out = work / "voice.wav"
    if mute_source and not voice:
        return _silence(cfg, duration, out, work)
    if not voice:
        try:
            _run([cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
                  "-i", joined.name, "-vn", "-t", f"{duration:.3f}",
                  "-c:a", "pcm_f32le", out.name], cwd=work)
        except SystemExit:
            # 素材本来就没有音轨（录屏、无声相机）：`-vn` 抄一条没有音轨的画面会得到
            # 0 字节的 wav，ffmpeg 报「Output file does not contain any stream」。
            # 这种情况落一条等长静音顶上——剪得再好也不该因为「本来就没声音」出不了片。
            print("  原片没有音轨，这一版用等长静音轨（成片不会有声音）", flush=True)
            return _silence(cfg, duration, out, work)
        return out

    delay = float(cfg["tts"]["delay"])
    speed = min(2.0, max(0.5, voice_speed))
    ms = round(delay * 1000)
    fmt = ("aresample=48000,"
           "aformat=sample_fmts=fltp:channel_layouts=stereo,"
           f"adelay={ms}|{ms}")
    if mute_source:
        # 只有旁白：asetpts 把 adelay 挪走的起点归零，再 apad+atrim 补到成片长度。
        # 少了 asetpts 那一步，atrim 是按时间戳切的，会正好少掉 delay 那一截（实测 6.0s → 5.29s）。
        graph = (f"[1:a]atempo={speed:.4f},{fmt},asetpts=N/SR/TB,"
                 f"apad,atrim=0:{duration:.3f}[aout]")
    else:
        graph = (f"[1:a]atempo={speed:.4f},{fmt}[vo];"
                 f"[0:a][vo]amix=inputs=2:duration=first:normalize=0[aout]")
    _run([cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
          "-i", joined.name, "-i", str(Path(voice).resolve()),
          "-filter_complex", graph, "-map", "[aout]",
          "-t", f"{duration:.3f}", "-c:a", "pcm_f32le", out.name], cwd=work)
    return out


def mix_audio(cfg: dict, voice_wav: Path, bgm_wav: Path | None, work: Path,
              duration: float, duck_ref: float | None) -> Path:
    """人声 + 已摆好音量的配乐，按 duck_db 做避让。

    没有配乐时直接把 voice.wav 当成品音轨，避免为「什么都不混」再跑一遍 ffmpeg。
    `duck_ref` 是人声的 RMS 电平（不是 LUFS）——压缩器的检测器跟的是短时 RMS。
    """
    if bgm_wav is None:
        return voice_wav

    mix = work / "mix.wav"
    fade_out = max(0.0, duration - 2)
    thr = bgm.duck_threshold(duck_ref, cfg)
    graph = (
        "[0:a]asplit=2[vmain][sc];"
        f"[1:a]atrim=0:{duration:.3f},afade=t=in:st=0:d=1.0,"
        f"afade=t=out:st={fade_out:.3f}:d=2.0[bgm];"
        f"[bgm][sc]sidechaincompress=threshold={thr:.4f}:ratio=8:"
        "attack=15:release=300[duck];"
        "[vmain][duck]amix=inputs=2:duration=first:normalize=0[aout]"
    )
    _run([cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
          "-i", voice_wav.name, "-i", bgm_wav.name,
          "-filter_complex", graph, "-map", "[aout]",
          "-t", f"{duration:.3f}", "-c:a", "pcm_f32le", mix.name], cwd=work)
    print(f"  配乐避让：人声 RMS {duck_ref if duck_ref is None else f'{duck_ref:.1f}'}"
          f" dB / 目标压低 {abs(float(cfg['music']['duck_db'])):.0f}dB / "
          f"阈值 {thr:.4f}")
    return mix


def mix_ext(cfg: dict, base: Path, tracks: list[dict], work: Path,
            duration: float) -> Path:
    """把音频轨上的素材按各自起点混进 base。没有素材就原样返回 base。

    每条素材是独立的 `-ss/-t` 输入：**取哪一段由它自己的 in/out 决定**，
    落在轴上的第几秒由 `start` 决定。这和视频轨的「一段接一段」是两套模型——
    音频可以重叠、可以留空、可以只响三秒。

    这里**不做 duck、也不动响度基准**：音效该多大就多大。反过来做（拿混完的响度
    当归一基准）会踩「加了音效，人声变小」这个一加就中的坑。要压就用 gain_db。
    """
    if not tracks:
        return base
    out = work / "mix_ext.wav"
    inputs: list[str] = ["-i", base.name]
    parts: list[str] = []
    live = 0
    for t in tracks:
        p = Path(str(t.get("path") or ""))
        if not p.is_file():
            print(f"  [warn] 音频素材不存在，跳过：{p.name}")
            degrade.note("render.audio_missing",
                         f"音频素材找不到，这一段没混进去：{p.name}")
            continue
        a, b = float(t.get("in") or 0.0), float(t.get("out") or 0.0)
        if b - a <= 0:
            continue
        live += 1
        inputs += ["-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", str(p)]
        ms = max(0, round(float(t.get("start") or 0.0) * 1000))
        g = float(t.get("gain_db") or 0.0)
        parts.append(
            f"[{live}:a]aformat=sample_fmts=fltp:sample_rates=48000:"
            f"channel_layouts=stereo,asetpts=PTS-STARTPTS,"
            f"volume={g:.2f}dB,adelay={ms}|{ms}[e{live}]")
    if not live:
        return base
    mixin = "[0:a]" + "".join(f"[e{i}]" for i in range(1, live + 1))
    graph = ";".join(parts) + (f";{mixin}amix=inputs={live + 1}:"
                               f"duration=first:normalize=0[aout]")
    _run([cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
          *inputs, "-filter_complex", graph, "-map", "[aout]",
          "-t", f"{duration:.3f}", "-c:a", "pcm_f32le", out.name], cwd=work)
    print(f"  混入 {live} 条音频素材")
    return out


def measure(cfg: dict, wav: Path, work: Path) -> dict | None:
    """一遍解码同时拿两种口径：LUFS（摆配乐用）和 RMS（算避让阈值用）。

    为什么要两种：`sidechaincompress` 的检测器跟的是短时 RMS，而积分 LUFS 是
    K 加权的门限统计，实测比检测器高 4dB 左右。拿 LUFS 反推阈值会让避让深度
    只有目标的一半（实测 duck_db=-8 只压了 4.4dB）。所以阈值走 RMS 口径。
    """
    err = _run([cfg["ffmpeg"], "-hide_banner", "-nostats", "-i", wav.name,
                "-af", "volumedetect,loudnorm=print_format=json", "-f", "null", "-"],
               cwd=work)
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", err, re.S)
    if not m:
        print("  [warn] 响度测量失败，退回单遍动态归一")
        degrade.note("render.loudness_unmeasured",
                     "响度测不出来，退回单遍动态归一，成片可能差 1.5dB 达不到目标响度")
        return None
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    rms = re.search(r"mean_volume:\s*(-?[\d.]+)\s*dB", err)
    if rms:
        data["rms"] = float(rms.group(1))
    return data


def _in_ranges(t: float, ranges: list[tuple[float, float]]) -> bool:
    return any(a <= t <= b for a, b in ranges)


def _clip_subs_off(edl: dict, segments: list[dict]) -> list[tuple[float, float]]:
    """「原片自带字幕」的那几段，落在**成片时间线**上的区间。

    edl.clips 里的 start/end 是素材时间（拼接后那条），成片是被剪过的，
    所以要先按 segments 把素材时间映射到成片时间：某段素材 0–40s 被剪成
    成片的 0–25s，它上面的「别盖字幕」区间也要一起挪。

    不剪片（一条 segment 覆盖全片）时这就是恒等映射——最常见的那条路。
    """
    clips = edl.get("clips") or []
    src_off = [(float(c.get("start") or 0), float(c.get("end") or 0))
               for c in clips if isinstance(c, dict) and c.get("keep_subs") is False]
    if not src_off:
        return []
    out: list[tuple[float, float]] = []
    at = 0.0
    for s in segments:
        s0, s1 = float(s["start"]), float(s["end"])
        for a, b in src_off:
            lo, hi = max(a, s0), min(b, s1)
            if hi - lo > 0.05:
                out.append((at + (lo - s0), at + (hi - s0)))
        at += s1 - s0
    return out


def render(cfg: dict, edl: dict, transcript: dict, out_path: Path,
           music: str | None = None, with_subs: bool = True,
           margin_ratio: float | None = None, dry_run: bool = False,
           cues_override: list[dict] | None = None,
           mute_source: bool = False) -> Path:
    """`cues_override` 给的是已经算好的成片字幕（assemble.py 用它传平移后的 srt）。

    给了就不再从 transcript 推字幕、也不读 voiceover.json——字幕来源只有一个，
    避免「外部字幕」和「旁白字幕」两套时间轴互相打架。
    `mute_source` 见 `build_voice`：原片音轨整条不进成片。
    """
    src = Path(edl["source"]) if edl.get("source") else None
    edit_dir = out_path.parent
    work = edit_dir / ".work"
    canvas_d = edl.get("canvas") or {}
    width = int(canvas_d.get("width") or edl.get("width") or 1920)
    height = int(canvas_d.get("height") or edl.get("height") or 1080)
    # 没设画幅时，画面就是素材自己的尺寸——字幕的坐标系必须跟着它。
    # 以前这里硬默认 1920×1080：竖屏素材的字幕按 1920 宽排版、再压进 720 宽的画面，
    # 结果是字被横向压扁，而且每行能放几个字全算错（竖屏只放得下 10 个字，
    # 却按横屏的 14 个字排，于是排满就换行）。
    if not (canvas_d.get("width") and canvas_d.get("height")) \
            and not (edl.get("width") and edl.get("height")) and src:
        real = _frame_size(cfg, src)
        if real:
            width, height = real
    canvas = None
    if canvas_d.get("width") and canvas_d.get("height"):
        canvas = (width - width % 2, height - height % 2,
                  min(60, max(24, round(float(canvas_d.get("fps") or 30)))),
                  # P11 之前写的 canvas 没有 fit，按 pad 解释，与老行为一致
                  str(canvas_d.get("fit") or canvas_util.DEFAULT_FIT))

    segments = edl["segments"]
    if not segments:
        raise SystemExit("EDL 里没有保留片段")
    bad = [s for s in segments if s["end"] - s["start"] <= 0.05]
    if bad:
        # 让错误停在这里并说清原因。放过去的话 ffmpeg 只会吐
        # 「Could not open encoder before EOF」，看不出是分段坏了。
        raise SystemExit("EDL 里有长度非法的分段（end <= start）："
                         + ", ".join(f"{s['start']:.3f}-{s['end']:.3f}" for s in bad[:5])
                         + "，重新跑 plan.py 生成 EDL")
    duration = sum(s["end"] - s["start"] for s in segments)

    vo = None
    subs_fixed = None
    if cues_override is not None:
        cues = [dict(c) for c in cues_override]
    else:
        vo = load_voiceover(edit_dir)
        subs_fixed = load_edited_subs(edit_dir)
        cues = (subs_fixed if subs_fixed is not None
                else subtitle.map_words(transcript["words"], segments))
    voice_mp3: Path | None = None
    if vo:
        # 有旁白时字幕跟着旁白走：素材本身没词，用 ASR 的 words 会得到空字幕
        voice_mp3 = edit_dir / "voiceover.mp3"
        if not voice_mp3.exists():
            raise SystemExit("有 voiceover.json 但找不到 voiceover.mp3，重新跑 tts.py")
        if subs_fixed is None:
            cues = voice_cues(vo, float(cfg["tts"]["delay"]), duration)
            print(f"旁白 {vo['duration']:.2f}s，{len(cues)} 词")
    if cues_override is None:
        if subs_fixed is not None:
            # 外部字幕已经是成条的字幕（含换行），再过一遍断句逻辑会被当成词表拆坏
            cues = _wrap_cues(cues, cfg, _fit_chars(cfg, width, height))
            print(f"字幕用 subs.json 里改过的 {len(cues)} 条")
        else:
            cues = subtitle.build_cues(cues,
                                       max_chars=_fit_chars(cfg, width, height),
                                       gap_break=cfg["subtitle"]["gap_break"],
                                       max_cue=cfg["subtitle"]["max_cue_seconds"],
                                       max_lines=cfg["subtitle"]["max_lines"])
        # P28：哪几段「原片自带字幕」，我们的字幕就别盖上去（两套字会叠成一团）
        off = _clip_subs_off(edl, segments)
        if off:
            keep = [c for c in cues if not _in_ranges((c["start"] + c["end"]) / 2, off)]
            if len(keep) != len(cues):
                print(f"避开原片自带字幕的 {len(off)} 段：少烧 {len(cues) - len(keep)} 条字幕"
                      "（这些时间段的字幕表里也不列）")
            cues = keep

    if dry_run:
        print(f"[dry-run] {len(segments)} 段 / 成片 {duration:.2f}s")
        for i, s in enumerate(segments, 1):
            print(f"  seg{i}  {s['start']:.2f}-{s['end']:.2f}  ({s['end'] - s['start']:.2f}s)")
        print(f"[dry-run] 字幕 {len(cues)} 条")
        for c in cues:
            print(f"  {c['start']:.2f}-{c['end']:.2f}  {c['text'].replace(chr(92) + 'N', ' / ')}")
        _, tnotes = transition_plan(segments)
        for n in tnotes:
            print(f"  转场：{n}")
        return out_path

    work.mkdir(parents=True, exist_ok=True)
    for stale in work.glob("seg_*.mp4"):   # 段数变少时残留会被误当成本次产物
        stale.unlink()

    t_all = time.perf_counter()
    # ── P6 缓存 ──────────────────────────────────────────────────────────
    # 三级键都只由「输入」算出来，不看输出文件的 mtime：字幕改一个字，
    # 段键和音轨键一个字节都不变，于是切段、混音、两次全片响度测量整段跳过。
    cache_root = work / "cache" if CACHE_ENABLED else None
    keys = (seg_keys(cfg, src, segments, canvas) if cache_root
            else [None] * len(segments))
    hits: list[str] = []

    t0 = time.perf_counter()
    print(f"剪切 {len(segments)} 段 …")
    joined = extract(cfg, src, segments, work, canvas,
                     cache_dir=(cache_root / "seg") if cache_root else None,
                     keys=keys if cache_root else None, hits=hits)
    if cache_root:
        print(f"  段缓存命中 {len(hits)}/{len(segments)}")
    t_cut = time.perf_counter() - t0

    subtitle.write_srt(cues, edit_dir / f"{out_path.stem}.srt")
    print(f"字幕 {len(cues)} 条 → {out_path.stem}.srt")

    t0 = time.perf_counter()
    print("混音 …")
    speed = float(vo.get("speed") or 1.0) if vo else 1.0
    atracks = edl.get("audio_tracks") or []
    if atracks:
        print(f"音频轨 {len(atracks)} 段")
    akey = (audio_key(cfg, keys, voice_mp3, speed, mute_source, music, duration, atracks)
            if cache_root else None)
    audio_cached = (cache_root / "audio" / f"{akey}.m4a") if akey else None
    audio: Path
    norm: str | None
    if audio_cached is not None and audio_cached.exists() and audio_cached.stat().st_size > 0:
        # 音轨与字幕无关：同一条旁白、同样的配乐，归一后的 aac 就是一个固定文件
        print(f"  音轨缓存命中 {akey[:8]}（跳过混音与响度测量）")
        audio, norm = audio_cached, None
    else:
        voice_wav = build_voice(cfg, joined, work, duration,
                                str(voice_mp3) if voice_mp3 else None,
                                speed, mute_source)
        vstats = measure(cfg, voice_wav, work)
        voice_lufs = voice_rms = None
        if vstats:
            try:
                voice_lufs = float(vstats["input_i"])
            except (KeyError, ValueError):
                pass
            try:
                voice_rms = float(vstats["rms"])
            except (KeyError, ValueError):
                pass
        else:
            print("  [warn] 人声响度测不出来，配乐按成片目标响度摆位置")
        quiet_voice = voice_lufs is not None and voice_lufs < bgm.SILENT_LUFS
        if quiet_voice:
            why = "原片声音已去掉，没有人声" if mute_source else f"人声只有 {voice_lufs:.1f} LUFS"
            print(f"  {why}，按「没有旁白」处理，配乐直接摆到目标响度")
            if not mute_source:
                degrade.note("render.voice_too_quiet",
                             f"人声只有 {voice_lufs:.1f} LUFS，按没有旁白处理，配乐没有避让")

        # 音频轨先混进来，配乐最后加：duck 的参考是「人声」的 RMS，
        # 不能把音效也算进去——否则音效会把自己压下去。
        mix = mix_ext(cfg, voice_wav, atracks, work, duration) if atracks else voice_wav
        if music:
            # 人声是静音/只剩底噪时不能拿它当基准：音乐会被摆到几乎听不见的位置
            bgm_wav = bgm.prepare(cfg, Path(music), work, duration,
                                  None if quiet_voice else voice_lufs)
            mix = mix_audio(cfg, mix, bgm_wav, work, duration,
                            None if quiet_voice else voice_rms)
        stats = measure(cfg, mix, work)

        lufs = cfg["render"]["lufs"]
        norm = f"loudnorm=I={lufs}:TP=-1.0:LRA=11"
        if stats:
            try:
                cur = float(stats["input_i"])
            except (KeyError, ValueError):
                cur = None
            if cur is not None and cur > SILENT_DB:
                # 直接补到目标响度，再用限幅器压住峰值到 -1 dBFS。
                # 不用 loudnorm 的 linear 模式：它一旦发现峰值会超就整条降级成动态模式，
                # 实测会差 1.5 dB 以上。
                gain = lufs - cur
                norm = f"volume={gain:.2f}dB,alimiter=limit={TP_CEIL}:level=disabled"
                print(f"  实测 {stats['input_i']} LUFS / TP {stats['input_tp']} → 补 {gain:+.1f} dB 到 {lufs}")
            elif cur is not None:
                # 整条轨没有声音（去掉原声、又没旁白和配乐）：补 +∞ dB 只会让 ffmpeg 报错
                norm = "anull"
                print("  音轨是静音，跳过响度归一")

        audio = mix
        if audio_cached is not None:
            # 归一挪到这一步做掉并落成 aac：之后改字幕只需 copy 这条轨，
            # 不必再解码全片重算响度。
            audio_cached.parent.mkdir(parents=True, exist_ok=True)
            _run([cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
                  "-i", mix.name, "-af", norm, "-c:a", "aac", "-b:a", "192k",
                  "-ar", "48000", "-t", f"{duration:.3f}", str(audio_cached)], cwd=work)
            audio, norm = audio_cached, None
    t_audio = time.perf_counter() - t0

    t0 = time.perf_counter()
    if cache_root:
        print("渲染成片 …")
        video, cstat = encode_chunked(cfg, joined, work, segments, cues, with_subs,
                                     width, height, margin_ratio, keys, cache_root)
        print(f"  {cstat['chunks']} 块：复用 {cstat['hit']} / 重编 {cstat['dirty']}")
        _run([cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
              "-i", video.name, "-i", str(audio),
              "-map", "0:v", "-map", "1:a", "-c", "copy",
              "-movflags", "+faststart", "-t", f"{duration:.3f}",
              str(out_path.resolve())], cwd=work)
        _prune(cache_root, {"seg": set(keys), "chunk": set(cstat["keys"]),
                           "audio": {akey} if akey else set()})
    else:
        graph: list[str] = []
        vmap = "0:v"
        if with_subs and cues:
            as_default = cfg["subtitle"].get("margin_ratio", 0.06)
            subtitle.write_ass(cues, work / "subs.ass", width, height,
                               cfg["subtitle"]["font"], margin_ratio=margin_ratio or as_default)
            opt = ":fontsdir=." if _prepare_font(work, cfg["subtitle"]["font"]) else ""
            graph.append(f"[0:v]subtitles=subs.ass{opt}[vout]")
            vmap = "[vout]"
        graph.append(f"[1:a]{norm}[aout]")

        cmd = [cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
               "-i", joined.name, "-i", audio.name,
               "-filter_complex", ";".join(graph),
               "-map", vmap,
               "-map", "[aout]",
               "-c:v", "libx264", "-crf", str(cfg["render"]["crf_final"]),
               "-preset", cfg["render"]["preset"], "-pix_fmt", "yuv420p",
               "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
               "-movflags", "+faststart", "-t", f"{duration:.3f}",
               str(out_path.resolve())]
        print("渲染成片 …")
        _run(cmd, cwd=work)
    t_final = time.perf_counter() - t0
    total = time.perf_counter() - t_all
    print(f"  耗时：切段 {t_cut:.1f}s 音轨 {t_audio:.1f}s 成片 {t_final:.1f}s"
          f" / 共 {total:.1f}s")
    return out_path


def _burned_subs(cfg: dict, video: Path, duration: float, edit_dir: Path) -> bool:
    """素材画面里是不是自带烧录字幕。

    这个判断只看**素材本身**，和这次改了什么无关，但每次出片都要抽帧解码
    （实测 1.45s，且与片长无关）——按文件指纹存一次，之后直接读。
    """
    import probe

    cache = edit_dir / ".work" / "subdetect.json"
    sig = _sig(video)
    try:
        rec = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        rec = {}
    if rec.get("sig") == sig and "has" in rec:
        return bool(rec["has"])
    has = bool(probe.has_burned_subtitles(cfg, video, duration))
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"sig": sig, "has": has}, ensure_ascii=False),
                         encoding="utf-8")
    except OSError:
        pass
    return has


def main() -> None:
    ap = argparse.ArgumentParser(description="按 EDL 渲染成片")
    ap.add_argument("video", type=Path)
    ap.add_argument("--edit-dir", type=Path, default=None)
    ap.add_argument("--music", default=None, help="BGM 文件路径")
    ap.add_argument("--no-subs", action="store_true")
    ap.add_argument("--mute-source", action="store_true",
                    help="去掉原片声音（人声和环境音都不要），只留旁白和配乐")
    ap.add_argument("--dry-run", action="store_true", help="只打印分段和字幕，不出片")
    ap.add_argument("--font", default="",
                    help="字幕字体名。留空用 config.subtitle.font")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    cfg = config.load()
    config.require_binaries(cfg)
    # 只改内存里的这份，不写回 config.json：一次出片的字体不该成为全局默认
    if args.font.strip():
        cfg["subtitle"]["font"] = args.font.strip()
    # 组件齐不齐先问一句：缺 libass 的话前面切段、混音、响度全跑完，到烧字幕才炸。
    # 只拦 missing；unknown 只警告——探测本身不确定，不该变成「渲染被拒」。
    import doctor
    doc = doctor.check(cfg)
    if doc["missing"]:
        raise SystemExit(doctor.human(doc))
    if doc["unknown"]:
        print(f"[警告] {doctor.human(doc)}")
    video = args.video.resolve()
    edit_dir = (args.edit_dir or (video.parent / "edit")).resolve()
    edl = json.loads((edit_dir / "edl.json").read_text(encoding="utf-8"))
    # 关掉原片声音时不跑转写（plan.py --keep-all），transcript 可能不存在。
    # 没有它只是推不出「原片人声」的字幕；有旁白时字幕本来就来自 voiceover.json，
    # 不能因为缺这份文件让整条出片失败。
    tpath = edit_dir / "transcripts" / f"{video.stem}.json"
    tr = (json.loads(tpath.read_text(encoding="utf-8")) if tpath.exists()
          else {"words": [], "duration": 0})

    import probe
    info = probe.probe(cfg, video, light=True)
    edl.setdefault("width", info["width"])
    edl.setdefault("height", info["height"])

    margin = None
    if not args.no_subs and not args.dry_run:
        if _burned_subs(cfg, video, info["duration"], edit_dir):
            # 不再挪位置：实测把字幕压到底边（0.03）会撞上画面右下角的账号水印，
            # 比默认位置更糟。原字幕在 72%、水印在 93%，中间塞不下两行字。
            # 所以只告警，让用户决定要不要 --no-subs。
            print("注意：画面里已经有烧录字幕，再烧一层会出现两套文字。"
                  "想只要一层请加 --no-subs")
            degrade.note("render.double_subs",
                         "原片自带烧录字幕，成片又烧了一层，会出现两套文字（要一层就关掉烧字幕）")

    music = args.music or (cfg["music"]["path"] or None)
    out = Path(args.out).resolve() if args.out else edit_dir / "final.mp4"
    render(cfg, edl, tr, out, music, not args.no_subs, margin, args.dry_run,
           mute_source=args.mute_source)
    if not args.dry_run:
        print(f"完成：{out}")


if __name__ == "__main__":
    main()
