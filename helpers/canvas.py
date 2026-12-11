"""画幅与填充：比例 → 目标尺寸、三种填充的滤镜片段。

只做两件事，好让渲染那边不必知道「比例」这个概念：
  · `size_for()` 把 "9:16" 换算成具体宽高
  · `fit_filter()` 给出把任意素材塞进该画幅的滤镜串

三种填充的差别只在「多出来的部分给谁」：
  pad  → 保内容，留边（默认，最安全，不可逆的损失为零）
  crop → 保画面，切边（好看，但切掉的回不来）
  blur → 保画面，多出来的部分用同一帧模糊撑满（竖屏平台常见）

`blur` 需要 split 成两路再做 overlay，所以它返回的是带分号的完整图；
调用方把它整体接到输入后面即可，**不要再用逗号拆开**。
"""

from __future__ import annotations

# 比例 → (宽, 高) 的比值。顺序按用户日常说法排，不按数值。
RATIOS: dict[str, tuple[int, int]] = {
    "9:16": (9, 16),     # 竖屏（抖音/快手/视频号）
    "16:9": (16, 9),     # 横屏（B 站/YouTube）
    "1:1": (1, 1),       # 方形（朋友圈/Instagram）
    "4:5": (4, 5),       # 小红书竖版
    "3:4": (3, 4),       # 竖版 4:3
    "4:3": (4, 3),       # 老式横屏
    "21:9": (21, 9),     # 宽银幕
}

FITS = ("pad", "crop", "blur")
FIT_LABEL = {"pad": "加边", "crop": "裁切", "blur": "模糊边"}
DEFAULT_FIT = "pad"

# 短边像素档位。1080 够平台用，720 给「只想快点出」的场合。
RESOLUTIONS = (1080, 720)


def even(n: float) -> int:
    """编码器要求宽高是偶数，奇数差一个像素就会失败。"""
    v = int(round(n))
    return v - v % 2 if v % 2 else v


def size_for(ratio: str, res: int = 1080) -> tuple[int, int]:
    """按「短边 = res」算目标宽高。

    短边固定、长边跟着比例长，好处是同一条素材切成不同比例时，
    清晰度不会忽高忽低（9:16 是 1080×1920，21:9 是 2520×1080，短边都是 1080）。
    """
    if ratio not in RATIOS:
        raise ValueError(f"不支持的画面比例：{ratio}")
    a, b = RATIOS[ratio]
    res = int(res) if int(res) in RESOLUTIONS else 1080
    if a >= b:                      # 横的：短边是高
        h = res
        w = even(res * a / b)
    else:                           # 竖的：短边是宽
        w = res
        h = even(res * b / a)
    return w, h


def fit_chain(fit: str, w: int, h: int, tag: str = "") -> str:
    """把任意尺寸的输入塞进 w×h 的滤镜段（不含 setsar/fps）。

    `tag` 只用于同一张图里出现多路时的 label 去重（多素材合并时每路一个）。
    """
    if fit not in FITS:
        fit = DEFAULT_FIT

    if fit == "crop":
        # 先按「填满」放大，再把溢出部分居中裁掉。画面不变形，但两侧会丢。
        return (f"scale={w}:{h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{h}")

    if fit == "blur":
        # 背景：放大填满 + 模糊；前景：缩小到完整可见；再居中叠上去。
        # 三路 label 都必须带 tag，否则多素材合并时会撞名。
        bg, fg = f"kb{tag}", f"kf{tag}"
        return (f"split=2[{bg}][{fg}];"
                f"[{bg}]scale={w}:{h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{h},gblur=sigma=24[{bg}z];"
                f"[{fg}]scale={w}:{h}:force_original_aspect_ratio=decrease[{fg}z];"
                f"[{bg}z][{fg}z]overlay=(W-w)/2:(H-h)/2")

    # pad：完整保留，四周补边（默认黑边；要白边另说，这里不参数化）
    return (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2")


def fit_filter(fit: str, w: int, h: int, fps: float, tag: str = "") -> str:
    """完整滤镜串：填进去 + 统一像素形状 + 统一帧率。后面可以直接接 `,fade=...`。"""
    fps = min(60, max(24, round(float(fps or 30))))
    return f"{fit_chain(fit, w, h, tag)},setsar=1,fps={fps}"
