"""降级标记：某条路走不通、改用保底做法时，把这件事单独说出来。

只说，不改：调用点的行为一个字都不变，唯一区别是这件事会出现在页面上，
而不是埋在几千行 ffmpeg 输出中间（「配了旁白却没字」就是这么被埋掉的）。

输出固定一行 `[degrade] kind | 人话`，由 web/pipeline.py 的 run_cmd 认出来收进作业快照。
kind 用小写点号分段（render.font_fallback），同一 kind + 同一句只报一次。
"""

from __future__ import annotations

PREFIX = "[degrade]"


def note(kind: str, detail: str) -> None:
    """记一条降级。detail 是给人看的一句话，说清「改成了什么」和「后果是什么」。"""
    one_line = " ".join(str(detail).split())
    print(f"{PREFIX} {kind} | {one_line}", flush=True)
