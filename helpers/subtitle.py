"""把逐词时间戳映射到成片时间轴，生成 ASS 字幕（同时导出 srt 备查）。

断句规则针对中文口播调过：按标点和停顿断开，单行不超过 max_chars 字，
最多两行；英文按空格还原。字重、描边、位置都写进 ASS 样式，由 libass 烧录。
"""

from __future__ import annotations

import re
from pathlib import Path

PUNCT_BREAK = "，。！？；：、,.!?;:…"
# 上一条字幕撑到下一句开口的最长跨度（秒）。句子里的停顿长不过这么多，
# 再长就是两句之间真的空着，让它黑着才对。
HOLD_GAP = 0.6
CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")


def has_cjk(text: str) -> bool:
    return bool(CJK_RE.search(text))


def map_words(words: list[dict], segments: list[dict]) -> list[dict]:
    """源时间轴 → 输出时间轴。落在被删区间的词直接丢弃。

    每个词带上 seg 序号：两个剪切点之间的词属于不同段，字幕必须在这里断开，
    否则「上一段末尾的残字 + 下一段开头的词」会被粘成一条（实测出现过
    「…哪有不封 / 的而是让我们变得开始」）。
    """
    out: list[dict] = []
    offset = 0.0
    for i, seg in enumerate(segments):
        s0, s1 = seg["start"], seg["end"]
        for w in words:
            if w["end"] <= s0:
                continue
            if w["start"] >= s1:
                break
            ws, we = max(w["start"], s0), min(w["end"], s1)
            if we - ws < 0.02:
                continue
            out.append({"text": w["text"], "start": ws - s0 + offset,
                        "end": we - s0 + offset, "seg": i})
        offset += s1 - s0
    return out


def _is_punct(text: str) -> bool:
    return all(ch in PUNCT_BREAK or ch in "」』）)。，、 " for ch in text)


def _join(words: list[dict]) -> str:
    text = "".join(w["text"] for w in words) if has_cjk(words[0]["text"]) \
        else " ".join(w["text"] for w in words)
    return text.strip()


def _parts(words: list[dict], limit: int) -> list[list[dict]]:
    """超容量的一条在词边界上均分成几条，保证每条的正文不超过 limit 字。

    以前是尽量往一条里塞满 max_chars×max_lines，塞不下就交给 wrap 硬断，
    可 wrap 为了让字不丢，会允许某一行超过 max_chars。720 宽竖屏实测出来
    就是「11 个字排满一行、最后一个字顶到安全区外面」，所以现在改成
    超容量就按词的时间点另起一条字幕——行宽永远够用，不用缩字也不用挤。
    """
    total = sum(len(w["text"]) for w in words)
    if total <= limit:
        return [words]
    n_parts = -(-total // limit)          # 要几条才装得下
    target = -(-total // n_parts)         # 均分，别让最后一条只剩两个字
    out: list[list[dict]] = []
    buf: list[dict] = []
    n = 0
    for w in words:
        if buf and n + len(w["text"]) > target:
            out.append(buf)
            buf, n = [], 0
        buf.append(w)
        n += len(w["text"])
    if buf:
        out.append(buf)
    return out


def build_cues(words: list[dict], max_chars: int = 14, gap_break: float = 0.35,
               max_cue: float = 5.0, max_lines: int = 2) -> list[dict]:
    """一条字幕的容量是 max_chars × max_lines，先按停顿和标点断，超容量才硬断。"""
    limit = max_chars * max_lines
    cues: list[dict] = []
    segs: list[int | None] = []
    cur: list[dict] = []

    def flush() -> None:
        if not cur:
            return
        for part in _parts(cur, limit):
            text = _join(part)
            if not text or not any(not _is_punct(c) for c in text):
                continue
            if (part[-1]["end"] - part[0]["start"]) < 0.15:
                continue
            cues.append({"start": part[0]["start"], "end": part[-1]["end"], "text": text})
            segs.append(part[-1].get("seg"))
        cur.clear()

    for w in words:
        txt = w["text"]
        punct = _is_punct(txt)
        if not cur:
            if punct:
                continue
            cur.append(w)
            continue
        gap = w["start"] - cur[-1]["end"]
        # 标点也占画面宽度，所以算容量时一并计入——以前把标点排除在外，
        # 「…所以，一」这种 21 字的条就是这样多出来的
        length = sum(len(x["text"]) for x in cur) + (0 if punct else len(txt))
        if not punct and (w.get("seg") != cur[-1].get("seg")     # 跨剪切点必断
                          or gap > gap_break
                          or length > limit
                          or (w["end"] - cur[0]["start"]) > max_cue
                          or cur[-1]["text"][-1] in PUNCT_BREAK):
            flush()
        cur.append(w)
    flush()

    # 句子里的停顿不留黑：旁白在逗号上要停半拍（edge 实测 0.33s、本机语音 0.45s），
    # 超过 0.35s 的断句会把上一条提前收掉，画面就是「字闪一下没了」，一句话闪两三次。
    # 同一段里把上一条撑到下一句开口；跨剪切点（seg 不同）不撑——那是两段画面。
    for i in range(len(cues) - 1):
        gap = cues[i + 1]["start"] - cues[i]["end"]
        if 0 < gap <= HOLD_GAP and segs[i] == segs[i + 1]:
            cues[i]["end"] = cues[i + 1]["start"]

    if max_lines > 1:
        for c in cues:
            c["text"] = wrap(c["text"], max_chars, max_lines)
    return cues


# 断行避让：这两个表只影响「在哪断」，不影响「断不提」。
# NO_TAIL 里的字如果落在行尾，下一行会从半截词开始（「开始变 / 得犹豫」就是「变」被切开）。
NO_TAIL = "得地着的了过们儿么吗吧呢啊呀是不没很太更最并都把被让给对向于在和与就也都还又而且为从"
# NO_HEAD 里的字不适合当行首，必须跟着上一行。
# NO_HEAD 里的字不适合当行首，必须跟着上一行。「的了是」是纯结构助词/判断词，
# 没有哪个词以它们开头，落在行首就是「中控台缝隙 / 的这什么隔音条」这种半截话
NO_HEAD = "得地着们儿么吗吧呢啊呀的了是"


def _split_point(text: str, per_line: int, max_chars: int) -> int:
    """在 per_line 附近挑一个不把词切开的断点。没有标点可用时只能靠字性判断。

    权重是拿两条真实坏例子调出来的，两边都不能再动：
      「而是让我们开始变 / 得犹豫丧失信心」→ 得 落在行首
      「其实呀拖延的坏处也 / 并不是单纯的耽误」→ 也 落在行尾
    """
    n = len(text)
    lo, hi = max(1, per_line - 3), min(n - 1, per_line + 3)
    # 先把「断完会超宽」的位置剔掉：两行都装得下才算候选，一行排满顶到边框就不好看了
    cands = [k for k in range(lo, hi + 1) if k <= max_chars and n - k <= max_chars]
    if not cands:
        cands = list(range(lo, hi + 1))       # 两行实在装不下：只能按均分断，不丢字优先
    best, best_score = per_line, None
    for k in cands:
        score = abs(k - per_line) * 1.0          # 越接近均分越好
        if text[k - 1] in PUNCT_BREAK:
            score -= 6                            # 断在标点后最理想
        if text[k - 1] in NO_TAIL:
            score += 1.5
        if text[k] in NO_HEAD:
            score += 2.5
        if k > max_chars or n - k > max_chars:
            score += 3                            # 超宽是次优，但好过断词
        if best_score is None or score < best_score:
            best, best_score = k, score
    return best


def wrap(text: str, max_chars: int, max_lines: int) -> str:
    if len(text) <= max_chars:
        return text
    if has_cjk(text):
        # 行数不够时宁可每行略宽，也不丢字（旧版会静默吞掉末尾的字）
        if max_lines <= 1:
            return text
        lines = min(max_lines, -(-len(text) // max_chars))
        per_line = -(-len(text) // max(lines, 1))
        k = _split_point(text, per_line, max_chars)
        return r"\N".join([text[:k], text[k:]][:lines])
    words, lines, buf = text.split(), [], ""
    for w in words:
        if buf and len(buf) + len(w) + 1 > max_chars:
            lines.append(buf)
            buf = w
        else:
            buf = f"{buf} {w}".strip()
    if buf:
        lines.append(buf)
    if len(lines) > max_lines:                    # 不丢字：溢出部分并回最后一行
        lines = lines[:max_lines - 1] + [" ".join(lines[max_lines - 1:])]
    return r"\N".join(lines)


def _ts(sec: float) -> str:
    sec = max(0.0, sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def _esc(text: str) -> str:
    """只转义 ASS 的覆盖标记括号；反斜杠要留着，\\N 是换行。"""
    return text.replace("{", "｛").replace("}", "｝")


def write_ass(cues: list[dict], dest: Path, width: int, height: int,
              font: str = "Microsoft YaHei", margin_ratio: float = 0.06) -> Path:
    # 竖屏（口播短视频主场景）字号略小，横屏放大，保证在手机上都读得清
    ratio = 0.048 if height > width else 0.058
    size = max(28, round(height * ratio))
    # margin_ratio 是距画面底边的比例。原片自带烧录字幕时由调用方调小，
    # 把自己的字幕压到最下面，避免两套文字挤在同一高度打架。
    margin_v = round(height * margin_ratio)
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 2
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font},{size},&H00FFFFFF,&H000000FF,&H00000000,&H64000000,0,0,0,0,100,100,1,0,1,3,1,2,{round(width * 0.06)},{round(width * 0.06)},{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [header]
    for c in cues:
        lines.append(f"Dialogue: 0,{_ts(c['start'])},{_ts(c['end'])},Default,,0,0,0,,{_esc(c['text'])}")
    dest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dest


def write_srt(cues: list[dict], dest: Path) -> Path:
    def ts(sec: float) -> str:
        ms = int(round(sec * 1000))
        h, rem = divmod(ms, 3600000)
        m, rem = divmod(rem, 60000)
        s, ms = divmod(rem, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    out = []
    for i, c in enumerate(cues, 1):
        out.append(f"{i}\n{ts(c['start'])} --> {ts(c['end'])}\n{c['text'].replace(chr(92) + 'N', chr(10))}\n")
    dest.write_text("\n".join(out), encoding="utf-8")
    return dest


_SRT_TS = re.compile(r"(\d+):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*"
                     r"(\d+):(\d{2}):(\d{2})[,.](\d{1,3})")


def read_srt(path: Path) -> list[dict]:
    """读回 srt。多行字幕还原成 `\\N`，与 build_cues 的输出口径一致。

    拼片时要用它把每条片段的字幕重新对到成片时间轴上（每条都从 00:00 起）。
    """
    cues: list[dict] = []
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = block.splitlines()
        idx = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if idx is None:
            continue
        m = _SRT_TS.search(lines[idx])
        if not m:
            continue
        a = [int(x) for x in m.group(1, 2, 3, 4)]
        b = [int(x) for x in m.group(5, 6, 7, 8)]
        body = [l.strip() for l in lines[idx + 1:] if l.strip()]
        if not body:
            continue
        cues.append({"start": a[0] * 3600 + a[1] * 60 + a[2] + a[3] / 1000,
                     "end": b[0] * 3600 + b[1] * 60 + b[2] + b[3] / 1000,
                     "text": r"\N".join(body)})
    return cues


def shift(cues: list[dict], offset: float) -> list[dict]:
    """整条字幕往后挪 offset 秒。拼片时 offset = 前面所有片段的时长之和。"""
    if not offset:
        return [dict(c) for c in cues]
    return [{"start": c["start"] + offset, "end": c["end"] + offset, "text": c["text"]}
            for c in cues]

