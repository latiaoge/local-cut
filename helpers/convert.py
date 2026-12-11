"""格式转换：能 copy 就不重编。

整件事只有一个判断：**目标容器认不认源文件的编码**。
  认   → 换壳（`-c copy`），几秒、零损失、画质一模一样
  不认 → 重编，时间跟片长线性，画质第二次受损

把这两件事分开显示，用户才知道「这次转换是快的还是慢的、掉不掉画质」。
合并成一个「转换中」是最糟的设计：用户会以为每次转格式都会掉画质。
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

# 容器 → 能装的编码 + 默认编码。只收常见的，不做全矩阵。
CONTAINERS: dict[str, dict] = {
    "mp4":  {"ext": ".mp4",  "v": ["h264", "hevc", "av1"],     "a": ["aac", "mp3", "ac3"], "dv": "h264", "da": "aac"},
    "mov":  {"ext": ".mov",  "v": ["h264", "hevc", "prores"],  "a": ["aac", "pcm_s16le"],  "dv": "h264", "da": "aac"},
    "mkv":  {"ext": ".mkv",  "v": ["h264", "hevc", "vp9", "av1"], "a": ["aac", "opus", "flac", "mp3"], "dv": "h264", "da": "aac"},
    "webm": {"ext": ".webm", "v": ["vp8", "vp9", "av1"],       "a": ["opus", "vorbis"],    "dv": "vp9",  "da": "opus"},
    "avi":  {"ext": ".avi",  "v": ["mpeg4", "h264"],           "a": ["mp3", "pcm_s16le"],  "dv": "mpeg4", "da": "mp3"},
    "flv":  {"ext": ".flv",  "v": ["h264"],                    "a": ["aac", "mp3"],        "dv": "h264", "da": "aac"},
    "ts":   {"ext": ".ts",   "v": ["h264", "hevc"],            "a": ["aac", "mp3"],        "dv": "h264", "da": "aac"},
}

# 只导出声音。输入可以是视频也可以是音频。
AUDIO: dict[str, dict] = {
    "mp3":  {"ext": ".mp3",  "codec": "libmp3lame", "args": ["-b:a", "192k"]},
    "m4a":  {"ext": ".m4a",  "codec": "aac",        "args": ["-b:a", "192k"]},
    "wav":  {"ext": ".wav",  "codec": "pcm_s16le",  "args": []},
    "flac": {"ext": ".flac", "codec": "flac",       "args": []},
    "ogg":  {"ext": ".ogg",  "codec": "libopus",    "args": ["-b:a", "128k"]},
}

ENCODER = {"h264": "libx264", "hevc": "libx265", "vp8": "libvpx",
           "vp9": "libvpx-vp9", "av1": "libsvtav1", "mpeg4": "mpeg4",
           "prores": "prores_ks"}

# 这些编码在 ffmpeg 里要叫外部库的名字：写 `-c:a opus` 会拿到内置那个实验性
# 编码器，开不起来（Could not open encoder before EOF）。
A_ENCODER = {"opus": "libopus", "mp3": "libmp3lame", "vorbis": "libvorbis"}

# 每个编码器对「质量」的说法都不一样，不能一套参数套所有：
# x264/x265 认 -crf/-preset，libvpx 要 -b:v 0 才让 crf 生效，
# svtav1 的 preset 是数字，prores 只有 profile。
V_ARGS = {
    "libx264": ["-crf", "18", "-preset", "veryfast"],
    "libx265": ["-crf", "22", "-preset", "veryfast"],
    "libvpx-vp9": ["-crf", "32", "-b:v", "0", "-row-mt", "1"],
    "libvpx": ["-crf", "10", "-b:v", "0"],
    "libsvtav1": ["-crf", "30", "-preset", "8"],
    "prores_ks": ["-profile:v", "3"],
    "mpeg4": ["-q:v", "3"],
}

# 有损 → 有损再编一次会叠一层损失，要提前说，别让用户以为是「无损换个壳」
LOSSY = {"aac", "mp3", "opus", "vorbis", "hevc", "h264", "vp8", "vp9", "av1", "mpeg4"}


def probe_streams(cfg: dict, src: Path) -> dict:
    r = subprocess.run([cfg["ffprobe"], "-v", "error", "-show_streams",
                        "-show_format", "-of", "json", str(src)],
                       capture_output=True, text=True, encoding="utf-8")
    if r.returncode != 0:
        raise RuntimeError(f"探不出这个文件：{src.name}")
    data = json.loads(r.stdout or "{}")
    streams = data.get("streams") or []
    v = next((s for s in streams
              if s.get("codec_type") == "video"
              and not (s.get("disposition") or {}).get("attached_pic")), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = data.get("format") or {}
    return {
        "vcodec": (v or {}).get("codec_name"),
        "acodec": (a or {}).get("codec_name"),
        "width": int((v or {}).get("width") or 0),
        "height": int((v or {}).get("height") or 0),
        "duration": float(fmt.get("duration") or 0),
        "has_video": v is not None,
        "has_audio": a is not None,
        "audio_streams": sum(1 for s in streams if s.get("codec_type") == "audio"),
        "sub_streams": sum(1 for s in streams
                           if s.get("codec_type") == "subtitle"),
    }


def targets() -> list[dict]:
    """给页面的下拉用。`copy_ok` 只是提示，实际能不能 copy 要看每个文件。"""
    out = [{"value": k, "label": f"{k.upper()} 视频", "kind": "video"} for k in CONTAINERS]
    out += [{"value": k, "label": f"{k.upper()} 只导出声音", "kind": "audio"} for k in AUDIO]
    return out


def plan_convert(cfg: dict, src: Path, target: str, audio_only: bool = False) -> dict:
    """算出该 copy 还是该重编，以及为什么。"""
    info = probe_streams(cfg, src)

    if audio_only:
        if target not in AUDIO:
            return {"ok": False, "error": f"不支持的音频格式：{target}"}
        if not info["has_audio"]:
            return {"ok": False, "error": "这条没有声音，导不出音频"}
        spec = AUDIO[target]
        return {
            "ok": True, "mode": "encode", "ext": spec["ext"],
            "vcodec": None, "acodec": spec["codec"],
            "audio_args": list(spec["args"]),
            "reason": f"抽出音轨 → {spec['codec']}",
            "info": info,
        }

    if target not in CONTAINERS:
        return {"ok": False, "error": f"不支持的格式：{target}"}
    if not info["has_video"]:
        return {"ok": False, "error": "这条只有声音，转不成视频格式"}

    spec = CONTAINERS[target]
    v_ok = info["vcodec"] in spec["v"]
    a_ok = (not info["has_audio"]) or info["acodec"] in spec["a"]

    if v_ok and a_ok:
        return {
            "ok": True, "mode": "copy", "ext": spec["ext"],
            "vcodec": None, "acodec": None,
            "reason": f"换壳：{info['vcodec']}"
                      + (f" + {info['acodec']}" if info["has_audio"] else "")
                      + f" 直接装进 {target.upper()}，不重编",
            "info": info,
        }

    # 有一样不认：整体重编成目标容器的默认编码
    dv, da = spec["dv"], spec["da"]
    reason = (f"重编：{info['vcodec']} 装不进 {target.upper()}，转成 {dv}"
              + (f" + {da}" if info["has_audio"] else ""))
    if info["has_audio"] and info["acodec"] in LOSSY and da in LOSSY:
        reason += "（原来就是有损，会再掉一次）"
    # opus 的实用上限比 aac 低，给 192k 会浪费且拖慢
    return {
        "ok": True, "mode": "encode", "ext": spec["ext"],
        "vcodec": ENCODER.get(dv, "libx264"), "acodec": A_ENCODER.get(da, da) if info["has_audio"] else None,
        "audio_args": ["-b:a", "128k" if da == "opus" else "192k"] if info["has_audio"] else [],
        "reason": reason,
        "info": info,
    }


def build_cmd(cfg: dict, src: Path, out: Path, plan: dict) -> list[str]:
    """转成 ffmpeg 命令。带 `-progress pipe:1`，进度条靠它。"""
    cmd = [cfg["ffmpeg"], "-y", "-hide_banner", "-nostats", "-loglevel", "error",
           "-progress", "pipe:1", "-i", str(src)]

    if plan["mode"] == "copy":
        cmd += ["-map", "0:v:0", "-map", "0:a:0?", "-c", "copy"]
    elif plan["vcodec"] is None:                 # 只导出声音
        cmd += ["-vn", "-map", "0:a:0", "-c:a", plan["acodec"],
                *plan.get("audio_args", [])]
    else:
        cmd += ["-map", "0:v:0", "-map", "0:a:0?",
                "-c:v", plan["vcodec"], *V_ARGS.get(plan["vcodec"], []),
                "-pix_fmt", "yuv420p"]
        if plan.get("acodec"):
            cmd += ["-c:a", plan["acodec"], *plan.get("audio_args", [])]
        else:
            cmd += ["-an"]

    # faststart 只对 mp4/mov/m4a 有意义；别的容器加上会报错
    if plan["ext"] in (".mp4", ".mov", ".m4a"):
        cmd += ["-movflags", "+faststart"]
    cmd.append(str(out))
    return cmd


def unique_out(out_dir: Path, src: Path, target: str, ext: str) -> Path:
    """`原名_目标.ext`，重名加 `_2`。不和源文件抢名字。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    base = f"{src.stem}_{target}"
    out = out_dir / f"{base}{ext}"
    n = 2
    while out.exists():
        out = out_dir / f"{base}_{n}{ext}"
        n += 1
    return out
