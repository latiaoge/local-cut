"""字体清单：项目自带的 + 本机系统里能用的。

两个消费方要的东西不一样，这里统一成「一个文件路径」：
  · 字幕走 libass —— 只要把字体文件拷进工作目录、`fontsdir=.`，它自己按内部名字匹配
  · 封面走 PIL —— 要具体路径，`.ttc` 还要给 face 序号

系统字体**不扫全目录**：`C:\Windows\Fonts` 里有几百个英文字体，全列出来下拉就没法用了。
只列中文字形完整的几个，外加项目 `assets/fonts/` 里用户自己放的。
"""

from __future__ import annotations

import io
import json
from pathlib import Path

ASSETS = Path(__file__).resolve().parent.parent / "assets" / "fonts"
SYSTEM_DIR = Path(r"C:\Windows\Fonts")

# 名字 → (文件名, face 序号, 中文显示名)
# face 序号只有 .ttc 用得上（一个文件里装多个字重），PIL 需要它，libass 不需要。
SYSTEM = {
    "Microsoft YaHei": ("msyh.ttc", 0, "微软雅黑"),
    "Microsoft YaHei Bold": ("msyhbd.ttc", 0, "微软雅黑 粗"),
    "SimHei": ("simhei.ttf", 0, "黑体"),
    "SimSun": ("simsun.ttc", 0, "宋体"),
    "KaiTi": ("simkai.ttf", 0, "楷体"),
    "DengXian": ("Deng.ttf", 0, "等线"),
}

DEFAULT_SUB = "Microsoft YaHei"
DEFAULT_COVER = "Microsoft YaHei Bold"
FONT_SUFFIX = {".ttf", ".otf", ".ttc"}


def _manifest() -> dict:
    """`assets/fonts/manifest.json`：文件名 → {label, license}。

    没有这个文件也能用（显示名从文件名推），它只负责把「霞鹜文楷」这种名字和授权写清楚。
    """
    p = ASSETS / "manifest.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _family(path: Path) -> str:
    """字体的**内部** family name。

    libass 认的是这个，不是文件名：`LXGWWenKai-Regular.ttf` 的 family 是
    `LXGW WenKai`。写文件名进 ASS，libass 匹配不上会静默回退默认字体——
    表现是「换了字体但看起来没变」，最难查。
    """
    try:
        from PIL import ImageFont
        return ImageFont.truetype(str(path), 12).getname()[0]
    except Exception:  # noqa: BLE001 - 读不出来就只能退回文件名
        return ""


_CACHE: list[dict] | None = None


def catalog(reload: bool = False) -> list[dict]:
    """可选字体。**自带的排前面**——那些才是换台电脑也长一样的。"""
    global _CACHE
    if _CACHE is not None and not reload:
        return _CACHE
    out: list[dict] = []
    man = _manifest()
    if ASSETS.is_dir():
        for p in sorted(ASSETS.iterdir()):
            if p.suffix.lower() not in FONT_SUFFIX:
                continue
            try:
                if p.stat().st_size < 4096:      # 下载中断留下的空壳
                    continue
            except OSError:
                continue
            meta = man.get(p.name) or {}
            out.append({
                "name": meta.get("name") or _family(p) or p.stem,
                "label": meta.get("label") or p.stem,
                "source": "bundled",
                "file": str(p),
                "index": int(meta.get("index") or 0),
                "license": meta.get("license") or "",
            })

    for name, (fname, idx, label) in SYSTEM.items():
        p = SYSTEM_DIR / fname
        if p.exists():
            out.append({"name": name, "label": label, "source": "system",
                        "file": str(p), "index": idx, "license": "系统字体"})
    _CACHE = out
    return out


def resolve(name: str) -> Path | None:
    """字体名 → 文件路径。找不到返回 None（调用方按原逻辑回退系统匹配）。"""
    if not name:
        return None
    for f in catalog():
        if f["name"] == name or f["label"] == name:
            return Path(f["file"])
    return None


def index_of(name: str) -> int:
    for f in catalog():
        if f["name"] == name or f["label"] == name:
            return int(f["index"])
    return 0


def preview(name: str, text: str = "永字八法 字幕样式 Aa 123",
            width: int = 640, height: int = 132) -> bytes:
    """渲一张示例字回 PNG。下拉框里只有一个名字，用户没法判断长什么样。"""
    from PIL import Image, ImageDraw, ImageFont

    path = resolve(name)
    if path is None:
        raise FileNotFoundError(f"没有这个字体：{name}")
    img = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    size = 40
    try:
        font = ImageFont.truetype(str(path), size, index=index_of(name))
    except OSError:
        font = ImageFont.truetype(str(path), size)
    # 太宽就缩，保证示例不溢出
    while size > 18 and draw.textlength(text, font=font) > width - 24:
        size -= 2
        font = ImageFont.truetype(str(path), size, index=index_of(name))
    tw = draw.textlength(text, font=font)
    draw.text(((width - tw) / 2, (height - size) / 2 - 6), text,
              font=font, fill=(24, 24, 24))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()
