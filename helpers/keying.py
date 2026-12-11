"""绿幕抠图：键色 → alpha，可选合成到背景。

只做色键，不做 AI 抠图（那要 onnx 模型，是另一个量级）。绿幕的物理前提已经
把问题简化成「把这一种颜色变透明」，ffmpeg 的 `colorkey` + `despill` 够用。

**透明素材不能直接进自动剪辑流水线**：`render.extract()` 固定 `-c:v libx264
-pix_fmt yuv420p`，alpha 会被抹成黑底。所以这里做成独立工具，要合成就在这个
工具里合成完再输出 mp4。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

# 键色兜底：影视绿。比纯绿(00FF00)更准——纯绿在 4:2:0 压缩后往黄偏
DEFAULT_KEY = "#00B140"
DEFAULT_SIM = 0.12           # 相似度：越大抠得越狠，太大主体会被啃边
DEFAULT_BLEND = 0.08         # 边缘过渡，给一点点，不然锯齿很硬

OUT_FORMATS = {
    "mov":  {"ext": ".mov",  "label": "MOV（透明，剪辑软件通用）"},
    "webm": {"ext": ".webm", "label": "WebM（透明，浏览器能播）"},
    "mp4":  {"ext": ".mp4",  "label": "MP4（合成到背景）"},
}

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}


def _rgb(color: str) -> tuple[int, int, int]:
    c = color.strip().lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    if len(c) != 6:
        raise ValueError(f"颜色写法不对：{color}")
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


def hex_of(rgb: tuple[int, int, int]) -> str:
    return "#%02X%02X%02X" % rgb


def sample_key(cfg: dict, video: Path, work: Path, at: float = 0.0) -> str:
    """从画面四角取中位色。

    为什么不取全图：主体一般占中间，全图取色会被主体的颜色带偏。
    为什么不要求用户自己填十六进制：正常人不知道「影视绿」是多少，
    让他拿吸管在预览图上点一下才是人干的事——这里先把默认值算准。
    """
    from PIL import Image

    work.mkdir(parents=True, exist_ok=True)
    frame = work / "sample.png"
    cmd = [cfg["ffmpeg"], "-y", "-v", "error", "-ss", f"{max(0.0, at):.3f}",
           "-i", str(video), "-frames:v", "1", "-vf", "scale=320:-2", str(frame)]
    if subprocess.run(cmd, capture_output=True).returncode != 0 or not frame.exists():
        return DEFAULT_KEY

    im = Image.open(frame).convert("RGB")
    w, h = im.size
    bx, by = max(8, w // 12), max(8, h // 12)
    boxes = [(0, 0, bx, by), (w - bx, 0, w, by),
             (0, h - by, bx, h), (w - bx, h - by, w, h)]
    px: list[tuple[int, int, int]] = []
    for b in boxes:
        px += list(im.crop(b).getdata())

    def med(i: int) -> int:
        vals = sorted(p[i] for p in px)
        return vals[len(vals) // 2]

    return hex_of((med(0), med(1), med(2)))


def filter_chain(color: str, similarity: float, blend: float, despill: bool) -> str:
    """键色 + 去溢色。

    `despill` 必须开：绿幕会把绿色反到人物边缘，不去掉的话合成后轮廓上有一圈
    绿光，比没抠干净还难看。
    """
    r, g, b = _rgb(color)
    sim = min(1.0, max(0.01, float(similarity)))
    bl = min(1.0, max(0.0, float(blend)))
    parts = [f"colorkey=0x{r:02X}{g:02X}{b:02X}:{sim:.3f}:{bl:.3f}"]
    if despill:
        parts.append("despill=type=" + ("green" if g >= b else "blue"))
    return ",".join(parts)


def normalize(opts: dict) -> dict:
    """把页面传来的参数收成一个干净的决定：输出什么格式、有没有背景。"""
    fmt = (opts.get("format") or "mov").lower()
    if fmt not in OUT_FORMATS:
        raise ValueError(f"不支持的输出格式：{fmt}")
    bg = (opts.get("bg") or "").strip()
    if bg and fmt != "mp4":
        # 已经有背景了，透明没意义；统一按 mp4 出，别给用户一个「名叫 mov 的合成片」
        fmt = "mp4"
    if fmt == "mp4" and not bg:
        raise ValueError("MP4 不存透明：要么选一张背景，要么输出 MOV / WebM")
    blend = opts.get("blend")
    return {"format": fmt, "bg": bg,
            "color": (opts.get("color") or DEFAULT_KEY).strip() or DEFAULT_KEY,
            "similarity": float(opts.get("similarity") or DEFAULT_SIM),
            "blend": DEFAULT_BLEND if blend is None else float(blend),
            "despill": bool(opts.get("despill", True))}


def build_cmd(cfg: dict, src: Path, out: Path, opts: dict,
              size: tuple[int, int]) -> list[str]:
    """透明输出 或 合成到背景。`opts` 必须已经过 `normalize`。"""
    chain = filter_chain(opts["color"], opts["similarity"], opts["blend"], opts["despill"])
    fmt, bg = opts["format"], opts["bg"]
    w, h = size

    cmd = [cfg["ffmpeg"], "-y", "-hide_banner", "-nostats", "-loglevel", "error",
           "-progress", "pipe:1", "-i", str(src)]

    if bg:
        # 背景三种：图片要 loop 撑满整条；视频要 loop（通常比前景短）；纯色走 lavfi
        b = Path(bg)
        if b.suffix.lower() in IMAGE_EXT and b.is_file():
            cmd += ["-loop", "1", "-i", str(b)]
        elif b.is_file():
            cmd += ["-stream_loop", "-1", "-i", str(b)]
        else:
            cmd += ["-f", "lavfi", "-i", f"color=c={bg}:s={w}x{h}:r=30"]
        # shortest=1 不能省：背景是 lavfi 纯色 / -loop 1 图片 / -stream_loop -1 视频，
        # 三者都是无限输入；而 overlay 默认 repeatlast=1，前景放完还会不停输出最后一帧，
        # 于是输出流永远不收尾（实测跑了 18 分钟 out_time 还在涨），命令行上的 -shortest
        # 对滤镜内部的无限流无效。必须让 overlay 自己在前景 EOF 时收。
        graph = (f"[0:v]{chain},format=rgba,"
                 f"scale={w}:{h}:force_original_aspect_ratio=decrease[fg];"
                 f"[1:v]scale={w}:{h}:force_original_aspect_ratio=increase,"
                 f"crop={w}:{h},setsar=1[bgz];"
                 f"[bgz][fg]overlay=(W-w)/2:(H-h)/2:shortest=1,format=yuv420p[v]")
        cmd += ["-filter_complex", graph, "-map", "[v]", "-map", "0:a:0?",
                "-c:v", "libx264", "-crf", "18", "-preset", "veryfast",
                "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart"]
    elif fmt == "webm":
        cmd += ["-vf", f"{chain},format=yuva420p",
                "-c:v", "libvpx-vp9", "-crf", "30", "-b:v", "0", "-row-mt", "1",
                "-pix_fmt", "yuva420p", "-c:a", "libopus", "-b:a", "128k"]
    else:  # mov / prores 4444：剪辑软件都认，体积大但省事
        cmd += ["-vf", f"{chain},format=yuva444p10le",
                "-c:v", "prores_ks", "-profile:v", "4444",
                "-pix_fmt", "yuva444p10le", "-c:a", "pcm_s16le"]

    cmd.append(str(out))
    return cmd


def preview_png(cfg: dict, src: Path, at: float, opts: dict, work: Path) -> bytes:
    """抠一帧回 PNG（带 alpha）。前端用棋盘格背景显示，透明区一眼看得出来。"""
    chain = filter_chain(opts["color"], opts["similarity"], opts["blend"], opts["despill"])
    work.mkdir(parents=True, exist_ok=True)
    out = work / "key_preview.png"
    cmd = [cfg["ffmpeg"], "-y", "-v", "error", "-ss", f"{max(0.0, at):.3f}",
           "-i", str(src), "-frames:v", "1",
           "-vf", f"{chain},format=rgba", "-pix_fmt", "rgba", str(out)]
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0 or not out.exists():
        raise RuntimeError("预览抽帧失败：" + (r.stderr or b"").decode("utf-8", "replace")[-200:])
    return out.read_bytes()


def describe(opts: dict) -> str:
    head = f"键色 {opts['color']} 相似度 {opts['similarity']:.2f}"
    if opts["bg"]:
        return f"{head} → 合成到 {opts['bg']}"
    return f"{head} → 输出透明 {opts['format'].upper()}"
