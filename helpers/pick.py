"""长素材挑高光：把话题段分批交给模型，问出「哪几段能剪成独立短视频」。

和 `plan.py` 是两件相反的事：`plan` 判「这句要不要」（局部，判废话），
这里判「这段能不能独立发出去」（全局，判完整度与钩子）。所以 SYSTEM 不能复用。

规矩三条，都是为了让「挑错」的代价可见：
  1. 段号与句下标必须落在真实范围内，越界一律丢——模型编出来的时间码切不出片子；
  2. 时长不在 [min_s, max_s] 内的丢，不替它拉伸——拉伸等于用它的名义改了它的判断；
  3. 模型挂了就返回空列表并说明，不抛异常——挑不出候选该让人看到「没挑到」，
     而不是让整个作业失败。
"""

from __future__ import annotations

import llm

SYSTEM = """你是短视频编导。给你一段长视频里连续几个话题段的逐字稿，你要挑出可以直接剪成独立短视频的片段。

每一条必须同时满足这四条，缺一条就不要挑：
1. 独立看得懂：单独发出去，没看过前文的人也能明白。开头不能是「所以 / 然后 / 但是 / 这个 / 那」这类承接词，结尾必须把话说完。
2. 时长 15~60 秒。
3. 一条只讲一件事。不许把两段不相干的内容拼在一起。
4. 有钩子。优先挑：反常识的判断、具体数字、冲突或反转、能直接当标题的一句话。
   平淡的流程叙述、客套话、纯操作演示，不要挑。

同一个话题段里可以挑多条，只要它们讲的是不同的事。

不要做的事：
- 不要为了凑数挑没意思的段落，宁可少挑。
- 不要挑片头寒暄、片尾感谢、下集预告。
- 不要改写字幕原文，你只负责标出范围。

只输出 JSON：
{"picks": [{"seg": 2, "from_phrase": 218, "to_phrase": 233,
            "title": "不超过 14 字的标题", "reason": "一句话说清为什么值得单独发",
            "score": 85}], "note": ""}

seg 是段号，from_phrase / to_phrase 是这一段里句子序号（用给你的全局序号，含两端）。
score 是 0~100 的推荐分，用来排序，别都给同一个分。"""


def build_prompt(chunk: list[dict], topic: str, min_s: int, max_s: int,
                 limit: int) -> str:
    head = f"素材主题：{topic}\n\n" if topic.strip() else ""
    parts = [head, f"下面是 {len(chunk)} 个话题段。挑出最多 {limit} 条，"
                   f"每条 {min_s}~{max_s} 秒。\n"]
    for seg in chunk:
        dur = seg["end"] - seg["start"]
        n = seg["j"] - seg["i"] + 1
        per = dur / n if n else 0
        # 给模型一个换算基准：它按句数估时长，而口播一句是 4~6 秒不是 1 秒，
        # 不告诉它平均句长，它会把 81 秒的段落当成「8 句 = 30 秒」。
        parts.append(
            f"\n【第 {seg['id']} 段】句号 {seg['i']}~{seg['j']}"
            f"｜时间 {seg['start']:.1f}-{seg['end']:.1f}"
            f"（共 {n} 句、{dur:.0f} 秒，平均每句 {per:.1f} 秒）\n"
            f"{seg['text']}\n")
    return "".join(parts)


def _clean(raw: dict, chunk: list[dict], phrases: list[dict],
           min_s: int, max_s: int) -> list[dict]:
    """把模型输出过一遍筛子：越界的段号/句号直接丢，太短的也丢。

    时长只筛「太短」不筛「太长」：模型对时长估计不准，一个 81 秒的段落它常
    当成 30 秒报上来。太长的交给 `slice.py` 从尾部往前收（保开头，开头是钩子），
    在提示阶段就整条丢掉会白白损失好素材。太短的不补——补长只能补进别的意思。
    """
    by_id = {s["id"]: s for s in chunk}
    out: list[dict] = []
    for item in raw.get("picks") or []:
        if not isinstance(item, dict):
            continue
        try:
            seg = by_id[int(item.get("seg"))]
            a = int(item.get("from_phrase"))
            b = int(item.get("to_phrase"))
        except (KeyError, TypeError, ValueError):
            continue
        if a > b:
            a, b = b, a
        # 句号必须落在这一段里；跨段就说明模型自己把两段拼了
        if a < seg["i"] or b > seg["j"] or b >= len(phrases):
            continue
        start = float(phrases[a]["start"])
        end = float(phrases[b]["end"])
        dur = end - start
        if dur < min_s:
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        try:
            score = int(float(item.get("score") or 0))
        except (TypeError, ValueError):
            score = 0
        out.append({
            "seg": seg["id"],
            "a": a,
            "b": b,
            "start": round(start, 3),
            "end": round(end, 3),
            "dur": round(dur, 1),
            "over": dur > max_s,        # 交给 slice.py 从尾部收，收完再看够不够
            "title": title[:20],
            "reason": str(item.get("reason") or "").strip()[:120],
            "score": max(0, min(100, score)),
        })
    return out


def ask(cfg: dict, segs: list[dict], phrases: list[dict], want: int = 8,
        min_s: int = 15, max_s: int = 60, batch: int = 12,
        topic: str = "", mode: str | None = None) -> tuple[list[dict], list[str]]:
    """按段分批挑，返回 (候选列表, 提示语)。候选按 score 从高到低，最多 want 条。

    分批是为了不让模型一次读太多——87 分钟素材有 40 段左右，一次全给会漏。
    每批都只说「这一段里有什么值得挑的」，最后统一排序取前 want 条，
    这样不会因为批的划分而漏掉好片段。
    """
    if not segs:
        return [], ["没有可挑的段落（素材里没识别到成段的内容）"]

    notes: list[str] = []
    picks: list[dict] = []
    total = len(segs)
    for start in range(0, total, batch):
        chunk = segs[start:start + batch]
        # 每批最多挑多少：按这一批占总段数的比例放大 1.5 倍，至少 2 条
        limit = max(2, round(want * len(chunk) / total * 1.5))
        msgs = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": build_prompt(chunk, topic, min_s, max_s, limit)}]
        data = llm.chat_json(cfg, msgs, mode)
        picked = _clean(data if isinstance(data, dict) else {}, chunk, phrases, min_s, max_s)
        for p in picked:
            picks.append(p)
        if isinstance(data, dict) and data.get("note"):
            notes.append(str(data["note"]).strip())

    picks.sort(key=lambda p: p["score"], reverse=True)
    return picks[:want], notes
