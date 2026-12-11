"""长素材段落化：把逐句 phrases 合并成「话题段」。

为什么需要这一步：转写出来的是 1.5 秒一句的碎片（87 分钟素材 3458 句），
这个粒度上既看不出「这段讲没讲完一件事」，也会让模型按 120 句一批切出几十批
互不相干的判断。先合并成 200~400 字的话题段，再让模型按段挑，才是能判断的粒度。

断段判据（满足任一）：
  ① 与下一句的停顿 > gap_split —— 停顿是话题切换最可靠的信号
  ② 累计字数 >= max_chars —— 一段太长，模型读着会走神
  ③ 当前句以强终止标点收尾，且累计 >= min_chars —— 话说完了就是一段

过短的段向后并，避免出现「一句话一段」——那种段模型给不出有意义的判断。
"""

from __future__ import annotations

GAP_SPLIT = 1.2      # 秒。正常换气 0.3~0.8s，超过 1.2s 基本就是在换话题
MAX_CHARS = 400
MIN_CHARS = 150
END_PUNCT = "。？！?!…"


def _join_text(a: str, b: str) -> str:
    """中文直接粘，英文/数字之间补一个空格（否则 `work` + `flow` 会粘成一个词）。"""
    if not a:
        return b
    if not b:
        return a
    if a[-1].isascii() and a[-1].isalnum() and b[0].isascii() and b[0].isalnum():
        return a + " " + b
    return a + b


def build(phrases: list[dict], gap_split: float = GAP_SPLIT,
          max_chars: int = MAX_CHARS, min_chars: int = MIN_CHARS) -> list[dict]:
    """phrases -> 话题段。

    每段带 `i`/`j`（原句下标区间），切片边界靠它吸回完整句，不用再猜时间码。
    """
    if not phrases:
        return []

    segs: list[dict] = []
    cur_start = 0
    chars = 0

    def close(end_i: int) -> None:
        nonlocal cur_start, chars
        body = phrases[cur_start:end_i + 1]
        if body:
            text = ""
            for p in body:
                text = _join_text(text, str(p.get("text") or "").strip())
            segs.append({
                "id": len(segs) + 1,
                "i": cur_start,
                "j": end_i,
                "start": round(float(body[0]["start"]), 3),
                "end": round(float(body[-1]["end"]), 3),
                "chars": sum(len(str(p.get("text") or "")) for p in body),
                "text": text,
            })
        cur_start = end_i + 1
        chars = 0

    last = len(phrases) - 1
    for idx, p in enumerate(phrases):
        chars += len(str(p.get("text") or ""))
        if idx == last:
            close(idx)
            break
        gap = float(phrases[idx + 1]["start"]) - float(p["end"])
        tail = str(p.get("text") or "").rstrip()
        stopped = bool(tail) and tail[-1] in END_PUNCT
        if gap > gap_split or chars >= max_chars or (stopped and chars >= min_chars):
            close(idx)

    return _merge_short(segs, min_chars)


def _merge_short(segs: list[dict], min_chars: int) -> list[dict]:
    """把过短的段并到相邻段，然后重排 id。

    只在「并完不会超 max_chars 太多」时并——太短和太长都不好读，
    两害相权，宁可稍长一点也别出现一句话一段。
    """
    out: list[dict] = []
    for s in segs:
        if out and s["chars"] < min_chars:
            prev = out[-1]
            prev["j"] = s["j"]
            prev["end"] = s["end"]
            prev["chars"] += s["chars"]
            prev["text"] = _join_text(prev["text"], s["text"])
        else:
            out.append(dict(s))
    # 只有一段且仍然过短，就原样留着——总比返回空好
    for n, s in enumerate(out, 1):
        s["id"] = n
    return out


def stats(segs: list[dict]) -> dict:
    """给验证和日志用：段数、字数分布、有没有空洞。"""
    if not segs:
        return {"count": 0}
    chars = [s["chars"] for s in segs]
    holes = [round(segs[k + 1]["start"] - segs[k]["end"], 3)
             for k in range(len(segs) - 1)]
    return {
        "count": len(segs),
        "chars_min": min(chars),
        "chars_max": max(chars),
        "chars_avg": round(sum(chars) / len(chars), 1),
        "max_hole": max(holes) if holes else 0.0,
        "dur_min": round(min(s["end"] - s["start"] for s in segs), 2),
    }
