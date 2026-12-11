"""素材盘点：时长、分辨率、帧率、音轨、音量峰值。

峰值低于 -60 dBFS 视为静音轨，转录前直接拦掉，避免白跑一遍 ASR。
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import config
import degrade


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")


def probe(cfg: dict, video: Path, light: bool = False) -> dict:
    """light=True 时只读容器元数据，不做整轨解码（供 render 内部调用）。"""
    out = _run([cfg["ffprobe"], "-v", "error", "-print_format", "json",
                "-show_format", "-show_streams", str(video)])
    if out.returncode != 0:
        raise SystemExit(f"ffprobe 失败：{out.stderr[:400]}")
    data = json.loads(out.stdout)

    video_streams = [s for s in data["streams"] if s["codec_type"] == "video"]
    audio_streams = [s for s in data["streams"] if s["codec_type"] == "audio"]
    if not video_streams:
        raise SystemExit(f"{video.name} 里没有视频流")

    v = video_streams[0]
    fps = 0.0
    if v.get("avg_frame_rate") and v["avg_frame_rate"] != "0/0":
        num, den = v["avg_frame_rate"].split("/")
        fps = float(num) / float(den) if float(den) else 0.0

    info = {
        "path": str(video),
        "name": video.name,
        "duration": float(data["format"]["duration"]),
        "size_mb": round(int(data["format"]["size"]) / 1048576, 1),
        "width": int(v["width"]),
        "height": int(v["height"]),
        "fps": round(fps, 3),
        "vcodec": v["codec_name"],
        "audio_tracks": len(audio_streams),
        "sample_rate": int(audio_streams[0]["sample_rate"]) if audio_streams else 0,
    }
    if audio_streams:
        info["peak_dbfs"] = peak_dbfs(cfg, video)
    if not light:
        info["has_burned_subtitles"] = has_burned_subtitles(cfg, video, info["duration"])
    return info


def _sample_frames(cfg: dict, video: Path, duration: float, count: int,
                   width: int = 272, height: int = 480):
    """均匀抽 count 帧并缩到 width×height，返回 (n, height, width, 3) 的 uint8 数组。"""
    try:
        import numpy as np
    except ImportError:
        print("  [warn] 缺 numpy，跳过烧录字幕检测")
        return None
    if duration <= 0:
        return None
    fps = max(count / duration, 0.01)
    cmd = [cfg["ffmpeg"], "-v", "error", "-i", str(video),
           "-vf", f"fps={fps:.6f},scale={width}:{height}",
           "-frames:v", str(count), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    r = subprocess.run(cmd, capture_output=True)
    need = width * height * 3
    n = len(r.stdout) // need
    if n == 0:
        return None
    return np.frombuffer(r.stdout[:n * need], dtype=np.uint8).reshape(n, height, width, 3)


SUBS_PROMPT = """这是视频里的一帧。只判断一件事：**画面最底部有没有一行横排字幕**。

字幕＝白字或黄字、带黑描边或半透明底衬、水平居中、字号比周围文字明显大。
界面文字（地址栏、搜索框、菜单、列表）、画面里播放的内容自带的字、物体上的字、水印，
都不算字幕。

只输出一个 JSON 对象：{"subtitle":true,"text":"照抄这行字幕"}
没有就给 {"subtitle":false,"text":""}。"""

VISION_POINTS = (0.2, 0.5, 0.8)      # 抽帧位置（时长的比例）
VISION_WIDTH = 480                   # 抽帧宽度，够认字，也不需要原分辨率


def _grab_jpg(cfg: dict, video: Path, at: float, dest: Path) -> bool:
    r = subprocess.run(
        [cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
         "-ss", f"{at:.3f}", "-i", str(video), "-frames:v", "1",
         "-vf", f"scale={VISION_WIDTH}:-2", "-q:v", "4", str(dest)],
        capture_output=True)
    return r.returncode == 0 and dest.exists() and dest.stat().st_size > 0


def vision_burned_subs(cfg: dict, video: Path, duration: float) -> bool | None:
    """问视觉模型画面里有没有烧录字幕。**逐帧单独问**，三帧取多数。

    一帧一张图、一个「有没有」的小问题：原来是把三帧一起喂进去问一次，模型会拿
    「画面里任何一处文字」来回答——实测把浏览器搜索框里的「car detailing」当成了字幕，
    同一条素材跑三次，1 次说有、2 次说没有（判据本身不稳）。拆成逐帧单问之后，
    同一条素材 3/3 说没有，造一条底部真有字幕的样片 3/3 说有并抄对了原文。

    返回 None 表示「问不出来」（模型不可用、抽帧失败、返回结构不对），
    调用方必须回落到像素法——不能把「不知道」当成「没有字幕」。
    """
    if duration <= 0:
        return None
    import base64
    import tempfile

    try:
        # llm 也放在 try 里：缺 requests 时 probe 仍要能单独跑（回落到像素法），
        # 不能因为「问不了模型」就让盘点这个动作整个失败
        import llm
        votes: list[bool] = []
        with tempfile.TemporaryDirectory(prefix="vu_subs_") as tmp:
            for i, frac in enumerate(VISION_POINTS):
                p = Path(tmp) / f"f{i}.jpg"
                if not _grab_jpg(cfg, video, duration * frac, p):
                    continue
                img = base64.b64encode(p.read_bytes()).decode()
                data = llm.chat_json(cfg, [{"role": "user", "content": SUBS_PROMPT,
                                            "images": [img]}], fallback=False)
                got = data.get("subtitle")
                if isinstance(got, bool):
                    votes.append(got)
        if not votes:
            return None
        return sum(votes) * 2 > len(votes)
    except Exception as e:  # noqa: BLE001 - 视觉只是增强，失败一律回落
        print(f"  [warn] 视觉判字幕不可用，回落到像素法：{type(e).__name__}: {str(e)[:80]}")
        degrade.note("probe.subs_vision_unavailable",
                     f"视觉判字幕不可用（{type(e).__name__}），改用像素法，"
                     "亮台面/白衣服可能被误判成字幕")
        return None


def has_burned_subtitles(cfg: dict, video: Path, duration: float) -> bool | None:
    """画面底部是不是已经烧了一层字幕。先问视觉，问不出来才回落到像素法。

    像素法只用「亮像素集中在少数几行」当判据，白字细笔画缩到 480 宽后亮度
    掉到阈值以下就看不见了。实测 10 条素材漏报 4 条（都是真的烧了字幕却说没有），
    而漏报的后果是成片叠两层字；视觉法同 10 条 10/10、每条 0.7s、同一条跑三次结论稳定。
    """
    v = vision_burned_subs(cfg, video, duration)
    if v is not None:
        return v
    px = _pixel_burned_subtitles(cfg, video, duration)
    if px is None:
        degrade.note("probe.subs_unknown",
                     "自带字幕判不出来，按「没有」处理；若原片其实有字，成片会叠两层")
    return px


def _pixel_burned_subtitles(cfg: dict, video: Path, duration: float) -> bool | None:
    """粗判画面底部是不是已经烧了一层字幕。

    只看底部 45%~96% 这条带，找接近纯白 / 纯黄的像素（剪映和抖音的字幕几乎
    都是这两种）。真字幕是细笔画：亮像素集中在少数几行，且逐句换字。
    亮墙面、白衣服会铺满整条带的高度，用「有字的行占带高的比例」排掉。
    判不准就返回 None，调用方按「没有字幕」处理，最多是位置没让开。
    """
    frames = _sample_frames(cfg, video, duration, 12)
    if frames is None:
        return None
    import numpy as np

    band = frames[:, int(480 * 0.45):int(480 * 0.96), :, :].astype(np.int16)
    r, g, b = band[..., 0], band[..., 1], band[..., 2]
    mask = ((r > 200) & (g > 200) & (b > 200)) | ((r > 185) & (g > 150) & (b < 120))
    if mask.size == 0:
        return None
    cov = mask.mean(axis=(1, 2))              # 每帧的亮像素占比
    rows = mask.mean(axis=2).mean(axis=0)     # 每一行的亮像素占比（跨帧平均）
    span = float((rows > 0.02).sum()) / band.shape[1]
    med = float(np.median(cov))
    return bool(med > 0.004 and med < 0.20 and span < 0.45)


def peak_dbfs(cfg: dict, video: Path) -> float:
    out = _run([cfg["ffmpeg"], "-hide_banner", "-i", str(video), "-map", "0:a:0",
                "-af", "volumedetect", "-f", "null", "-"])
    m = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?) dB", out.stderr)
    return float(m.group(1)) if m else -99.0


def mean_volume(cfg: dict, video: Path) -> float | None:
    """整条音轨的平均电平（dBFS）。拼片时用它把不同素材的音量拉平。"""
    out = _run([cfg["ffmpeg"], "-hide_banner", "-nostats", "-i", str(video),
                "-vn", "-af", "volumedetect", "-f", "null", "-"])
    m = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?) dB", out.stderr)
    return float(m.group(1)) if m else None


def check_usable(info: dict) -> None:
    if info["audio_tracks"] == 0:
        raise SystemExit(f"{info['name']} 没有音轨，无法转录")
    if info.get("peak_dbfs", 0) < -60:
        raise SystemExit(f"{info['name']} 主音轨静音（峰值 {info['peak_dbfs']} dBFS）")


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description="盘点素材")
    ap.add_argument("videos", nargs="+", type=Path)
    args = ap.parse_args()
    cfg = config.load()
    config.require_binaries(cfg)
    for v in args.videos:
        info = probe(cfg, v.resolve())
        print(json.dumps(info, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
