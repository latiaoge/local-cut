"""长素材切片：把挑出的候选变成能直接发的多条短视频。

两件事：
  1. `normalize()` —— 纯计算，把模型给的候选修成「能渲染的区间」：
     超长从尾部收、太短丢掉、重叠的留分高的。
  2. `render_all()` —— 逐条调 `render.render()` 出片。

渲多条为什么不走 `render.py` 命令行：那个从 `edit_dir/edl.json` 读 EDL，
出 5 条就要 5 份 EDL + 5 个目录。`render()` 是纯函数，直接传 dict 更省事。

**输出目录必须是干净的**（`<edit_dir>/slices/`）：`render()` 会读
`out_path.parent` 里的 `subs.json` / `voiceover.json`，有就盖掉自动字幕——
切片目录里绝不能出现这两个文件，否则每条切片都会套上整片的字幕轴。
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

PAD_HEAD = 0.08      # 起点回退，留一口气；不退回听着像话被切断
PAD_TAIL = 0.12      # 终点前进，收住尾音
OVERLAP_MAX = 0.5    # 两条重叠超过「较短那条」的这个比例，就算同一段
NAME_MAX = 30        # 文件名里标题最多留几个字：Windows 路径上限 260，别让长标题顶满


def safe_stem(text: str, fallback: str = "切片") -> str:
    """标题 → 能直接当文件名的部分。

    下载下来是「01.mp4」的时候，人根本分不清哪条是哪条；按主题命名之后
    文件名本身就是索引。只去掉 Windows 不认的字符和首尾的点/空格，中文照留。
    """
    t = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", str(text or ""))
    t = re.sub(r"\s+", " ", t).strip(" .")
    return t[:NAME_MAX].strip(" .") or fallback


def clip_name(item: dict) -> str:
    """一条切片的文件名（不含扩展名）：序号 + 主题，序号保证按片子顺序排。"""
    return f"{int(item['id']):02d}-{safe_stem(item.get('title'), '切片')}"


def _dur(p: dict) -> float:
    return float(p["end"]) - float(p["start"])


def _shrink(p: dict, phrases: list[dict], max_s: int) -> dict:
    """超长的从尾部往前丢句子，保开头——开头是钩子，丢掉就没人看了。"""
    a, b = int(p["a"]), int(p["b"])
    while b > a and float(phrases[b]["end"]) - float(phrases[a]["start"]) > max_s:
        b -= 1
    start = float(phrases[a]["start"])
    end = float(phrases[b]["end"])
    return {**p, "b": b, "start": round(start, 3), "end": round(end, 3),
            "dur": round(end - start, 1), "over": False}


def _overlap(a: dict, b: dict) -> float:
    """重叠比例按「较短那条」算：一条 20 秒完全落在一条 60 秒里，算 100% 重复。"""
    lo = max(a["start"], b["start"])
    hi = min(a["end"], b["end"])
    if hi <= lo:
        return 0.0
    shorter = min(_dur(a), _dur(b))
    return (hi - lo) / shorter if shorter > 0 else 0.0


def _dedup(picks: list[dict], limit: float = OVERLAP_MAX) -> list[dict]:
    kept: list[dict] = []
    for p in sorted(picks, key=lambda x: -int(x.get("score") or 0)):
        if any(_overlap(p, k) > limit for k in kept):
            continue
        kept.append(p)
    return kept


def normalize(picks: list[dict], phrases: list[dict],
              min_s: int = 15, max_s: int = 60) -> list[dict]:
    """候选 -> 可渲染区间。顺序：先收超长，再筛太短，最后去重叠。

    先收再筛：一条 81 秒的候选收完可能只剩 12 秒，那就没意义了，
    应该在收缩之后被判掉，而不是按原来的 81 秒放行。
    """
    fixed: list[dict] = []
    for p in picks:
        q = _shrink(p, phrases, max_s) if (_dur(p) > max_s or p.get("over")) else dict(p)
        if _dur(q) < min_s:
            continue
        fixed.append(q)

    kept = _dedup(fixed)
    for n, p in enumerate(kept, 1):
        p["id"] = n
    return kept


def _keep_plain(out_dir: Path, out: Path, with_subs: bool) -> str:
    """留一份「没烧字幕」的切片画面，封面从它抽帧。

    render() 在烧字之前会先拼出 `.work/joined.mp4`（画幅已经裁好、字幕还没烧），
    但那个文件下一条渲染就覆盖了，所以每条渲完立刻拷一份。
    封面直接用带字幕的成片抽帧的话，封面图底部会带一句随机的台词——
    整条成片的封面是没字幕的，切片不该两样。
    """
    if not with_subs:
        return ""
    plain = out_dir / ".work" / "joined.mp4"
    if not plain.exists():
        return ""
    dst = out_dir / ".work" / "cover_src"
    dst.mkdir(parents=True, exist_ok=True)
    target = dst / out.name
    try:
        shutil.copyfile(plain, target)
    except OSError:
        return ""
    return str(target)


def render_all(cfg: dict, source: Path, transcript: dict, picks: list[dict],
               edit_dir: Path, with_subs: bool = True,
               canvas: dict | None = None) -> tuple[list[dict], list[dict]]:
    """逐条出片。返回 (成功, 失败)。

    单条失败不中断其余——5 条里坏 1 条，剩下 4 条仍然该交到用户手上，
    失败那条连同原因一起回报，不悄悄吞掉。
    """
    from render import render as render_one

    out_dir = Path(edit_dir) / "slices"
    out_dir.mkdir(parents=True, exist_ok=True)
    total = float(transcript.get("duration") or 0)

    done: list[dict] = []
    failed: list[dict] = []
    for item in picks:
        start = max(0.0, float(item["start"]) - PAD_HEAD)
        end = float(item["end"]) + PAD_TAIL
        if total > 0:
            end = min(total, end)
        if end - start <= 0.05:
            failed.append({**item, "error": "区间太短，切不出画面"})
            continue
        out = out_dir / f"{clip_name(item)}.mp4"
        edl: dict = {"source": str(source),
                     "segments": [{"start": round(start, 3), "end": round(end, 3)}]}
        if canvas:
            edl["canvas"] = canvas
        try:
            render_one(cfg, edl, transcript, out, with_subs=with_subs)
            done.append({**item, "file": out.name, "path": str(out),
                         "cover_src": _keep_plain(out_dir, out, with_subs),
                         "start": round(start, 3), "end": round(end, 3)})
        except SystemExit as ex:
            failed.append({**item, "error": str(ex)})
        except Exception as ex:  # noqa: BLE001 - 单条失败不该带走整批
            failed.append({**item, "error": f"{type(ex).__name__}: {ex}"})
    return done, failed
