"""把主题框里的那句话拆成「讲什么」+「怎么剪」+「还有什么要求」。

用户真正想说的是几件事，但只会写在同一个格子里：
「LOCAL CUT AI自动剪辑演示 保留视频前面10秒 旁白要符合主题」——
前半是主题，中间是剪法，后半是要求（提示词）。
剪法有两种：点名留某几秒（保留前面10秒），或者整条不剪（不用剪片直接成片）。

整句原样传下去的坏结果：
  · 当主题喂给模型 → 稿子会去写「保留」「十秒」「要求」这些字，正片反而跑偏；
  · 当主题当文件名 → 下载下来叫「LOCAL CUT AI自动剪辑演示 保留前面10秒 旁…」，
    名字被硬切在中间（实测就是这一串）；
  · 只当主题、剪法和要求丢掉 → 用户还得另找一个地方设置，而且找不到。

所以在这里拆一次：
  · 主题 —— 清干净后给 plan/tts/封面/作业目录名/下载名；
  · 剪法 —— 「保留前/后 N 秒」变成 head/tail，「不用剪片」变成 no_cut；
  · 要求 —— 按对象分给 tts（旁白）或 cover（标题），只影响写法，不进文件名。

两条判据都是结构化的，不做语义词猜测，也不问模型（模型不可用时这条拆分会失效，
而它恰好是决定文件名的前置步骤）：

1. 剪法：**「前/后 + 数字 + 秒」附近 10 字内必须出现「保留 / 不要剪 / 别动」这类词**。
   两种语序都认（「保留前面10秒」「前面10秒不要剪」），而「前10秒抓住人」这种内容描述
   不会被当成剪法——它附近没有那些词。
2. 要求：**小句必须以对象词开头、紧跟祈使词**。所以「旁白要符合主题」「标题要短」算要求，
   「孩子要不要上补习班」「前10秒抓住人」不算。开头不是对象词的整句一律留在主题里——
   宁可漏剥（顶多名字长一点），不许误剥（会把用户唯一写的那句吃掉）。
3. 不剪片：**整小句就是一个「别剪」的说法**（「不用剪片」「直接成片」「原片直出」），
   后面最多再跟一句「直接拼接/成片」。所以「不剪辑也能火」这种内容句子不会被剥掉，
   「不要剪孩子的头发」也不算——那不是在说片子。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# 长的排前面：「要留着」先于「要留」，否则会剩一个「着」在主题里
_ASK = (r"(?:不要剪掉|不要剪|别剪掉|别剪|不要动|别动|不剪|必须留|一定要留"
        r"|要留着|要留下|要留|留着|留下|留住|保留|留)")
_WHERE = r"(?P<where>前面|前头|开头|片头|前|头|后面|后头|结尾|片尾|最后|末尾|后|尾)"
_NUM = r"(?P<num>\d+(?:\.\d+)?|[一二两三四五六七八九十]{1,3})"
_UNIT = r"\s*(?:秒钟|秒|s|S)"
_GAP = r"[^，。,.；;：:\n]{0,6}?"

# 只找「方位 + 数字 + 秒」，是否算指令看它前后有没有 _ASK
_SPOT = re.compile(_WHERE + _GAP + _NUM + _UNIT)
_PUNCT = re.compile(r"[，。,.；;：:\n]")

_CN_DIGIT = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}

_HEAD_WORDS = ("前面", "前头", "开头", "片头", "前", "头")

# ---- 要求（提示词）----
# 只认这两种对象：它们是这条管线上真能照做的地方（旁白交给 tts，标题交给 cover）。
# 「字幕要小一点」这类剥出来没处放，与其悄悄丢掉，不如留在主题里。
_WANT_KINDS = (
    ("voice", ("旁白", "旁边", "配音", "解说", "画外音", "文案", "稿子")),
    ("title", ("标题", "封面")),
)
KIND_CN = {"voice": "旁白", "title": "标题"}

# 对象词后面紧跟祈使词才算要求：「旁白要…」「标题别…)」。
# 中间最多隔两个字（「旁白的句子要…」）；隔着三个字的通常是主题本身。
_WANT_ASK = re.compile(r"^[^，,。；;：:]{0,2}?(?:要|需要|必须|请|别|不要|尽量|记得|务必|最好|不准|不许)")

# 一个小句：标点或空白切开。用户混写时不一定打标点（这次就是空格），
# 所以空白也必须算分隔符，否则「…演示 旁边要符合主题」会整句算一个。
_SEG = re.compile(r"[^，,。；;：:\s]+")

# ---- 不剪片（整条直出）----
# 用户的原话：「不用剪片直接成片」——他要的不是「少剪一点」，是整条画面都留着，
# 多段素材只拼接。所以这是一个**开关级**的剪法，不是 head/tail 那种秒数。
#
# 判据必须整小句成立（^…$），因为「不剪」这两个字在内容句里很常见：
#   「不剪辑也能火」 → 后面还有「也能火」，不是指令，不剥；
#   「不要剪孩子的头发」 → 「剪」后面接的是「孩子」，不是在说片子，不剥；
#   「剪片要快一点」 → 开头没有否定词，不剥。
_NO_CUT_HEAD = (
    r"一刀不剪|一刀别剪"
    r"|(?:不用|不要|不需要|无需|不必|别|甭|不)\s*(?:再\s*)?"
    r"(?:剪片|剪辑|剪接|剪视频|剪素材|剪一刀|剪一帧|剪)"
    r"|(?:直接|原样|原片|整条|整段)\s*"
    r"(?:拼接|合成|成片|出片|直出|导出|保留|留着|不剪|别剪|不动|拼起来|连起来)"
)
# 后半句：「…直接成片 / 直接拼接 / 拼起来」。最多一条，多了就不是一句指令了。
_NO_CUT_TAIL = r"(?:\s*(?:直接)?\s*(?:拼接|合成|成片|出片|直出|导出|拼起来|连起来))?"
# 前面的主语是可省的：「这条不用剪片」「视频直接成片」
_NO_CUT = re.compile(r"^(?:(?:这条|这次|这个|本片|视频|素材|片子|画面)\s*)?(?:"
                     + _NO_CUT_HEAD + r")" + _NO_CUT_TAIL + r"$")


@dataclass
class Brief:
    topic: str = ""                 # 剥掉剪法/要求之后剩下的主题
    head: float = 0.0               # 开头必须保留的秒数
    tail: float = 0.0               # 结尾必须保留的秒数
    no_cut: bool = False            # 整条不剪，只拼接（「不用剪片直接成片」）
    said: list[str] = field(default_factory=list)   # 读出来的剪法原话，用于日志
    wants: list[tuple[str, str]] = field(default_factory=list)   # [(kind, 原话)]

    def want(self, kind: str) -> str:
        """这一类要求合成一句给人/模型看的话；没写就是空串。"""
        return "；".join(t for k, t in self.wants if k == kind)


def _num(text: str) -> float:
    """「10」「10.5」「十」「十五」「二十」都认。认不出来算 0（宁可不动）。"""
    text = text.strip()
    if text[:1].isdigit():
        try:
            return float(text)
        except ValueError:
            return 0.0
    if "十" not in text:
        return float(_CN_DIGIT.get(text, 0))
    left, _, right = text.partition("十")
    tens = _CN_DIGIT.get(left, 1) if left else 1
    ones = _CN_DIGIT.get(right, 0) if right else 0
    return float(tens * 10 + ones)


def _ask_near(raw: str, a: int, b: int) -> tuple[int, int] | None:
    """把指令片段扩到包含「保留」这类词，返回要删掉的区间；不是在说留就别删。"""
    # 「结尾保留五秒」这种，词就在片段里面
    if re.search(_ASK, raw[a:b]):
        return a, b
    # 前面 14 字找不到就放宽到 28 字：中间可能夹着「视频」「这一段」这类词。
    # 窗口被切断时（最后一个匹配贴在窗口开头）再放宽一次，否则会只剩一个「留」字。
    for width in (14, 28):
        base = max(0, a - width)
        pre = raw[base:a]
        cut = _PUNCT.search(pre)
        if cut:                                  # 只认同一个小句里的词
            base += cut.end()
            pre = pre[cut.end():]
        hit = list(re.finditer(_ASK, pre))
        if hit and not (hit[-1].start() == 0 and base > 0):
            return base + hit[-1].start(), b
    # 「前面10秒不要剪掉」：词在后面
    post = raw[b:b + 10]
    cut2 = _PUNCT.search(post)
    if cut2:
        post = post[:cut2.start()]
    hit2 = list(re.finditer(_ASK, post))
    if hit2:
        return a, b + hit2[0].end()
    return None


def _merge(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """两条指令重叠时（「保留片头15s、片尾3s」）并成一段，否则删串会错位。"""
    out: list[list[int]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def _want_kind(seg: str) -> str:
    """这一小句是不是「对象 + 祈使」的要求，是的话返回对象类别。"""
    for kind, words in _WANT_KINDS:
        for w in words:
            if not seg.startswith(w):
                continue
            if not _WANT_ASK.match(seg[len(w):]):
                continue
            # 「旁边」是「旁白」的错别字（用户这次就写成「旁边要符合主题」）。
            # 只在同一小句里提到「主题」时才认：否则「海边旁边要有个人」这种在
            # 说画面里有什么的句子会被当成要求剥掉，主题就没了。
            if w == "旁边" and "主题" not in seg:
                continue
            return kind
    return ""


def _wants(raw: str) -> list[tuple[str, str, int, int]]:
    """找出所有「要求」小句：[(类别, 原话, 起, 止)]。"""
    out: list[tuple[str, str, int, int]] = []
    for m in _SEG.finditer(raw):
        kind = _want_kind(m.group(0))
        if kind:
            out.append((kind, m.group(0), m.start(), m.end()))
    return out


def _no_cut(raw: str) -> list[tuple[str, int, int]]:
    """找出「不用剪片」这类整小句指令：[(原话, 起, 止)]。"""
    return [(m.group(0), m.start(), m.end()) for m in _SEG.finditer(raw)
            if _NO_CUT.match(m.group(0))]


def _tidy(out: str) -> str:
    """删完指令后的收尾：吃掉残留的「主题是」前缀、空括号、连写标点。"""
    out = re.sub(r"^[\s，,、；;：:]*(?:主题是|题目是|主题|题目|讲的是|内容是)"
                 r"\s*[：:，,、\s]*", "", out)
    out = re.sub(r"[（(]\s*[）)]", "", out)          # 删空的括号
    out = re.sub(r"[，,、；;：:]{2,}", "，", out)
    return re.sub(r"\s+", " ", out).strip(" ，,、；;：:。.")


def _cut(raw: str, spans: list[tuple[int, int]]) -> str:
    """按区间删串。从后往前删，前面的下标才不会错位。"""
    out = raw
    for a, b in sorted(_merge(spans), reverse=True):
        out = out[:a] + " " + out[b:]
    return out


def parse(text: str) -> Brief:
    """返回主题、头尾秒数、不剪片、要求。什么都没写时全是默认值，主题原样保留。"""
    raw = (text or "").strip()
    if not raw:
        return Brief()

    head = tail = 0.0
    cuts: list[tuple[int, int]] = []

    for m in _SPOT.finditer(raw):
        sec = _num(m.group("num"))
        if sec <= 0:
            continue
        span = _ask_near(raw, m.start(), m.end())
        if not span:
            continue
        if m.group("where") in _HEAD_WORDS:
            head = max(head, sec)
        else:
            tail = max(tail, sec)
        cuts.append(span)

    cuts = _merge(cuts)
    wants = _wants(raw)
    nocut = _no_cut(raw)
    nc_spans = [(a, b) for _, a, b in nocut]
    if not cuts and not wants and not nc_spans:
        return Brief(topic=raw)

    topic = _tidy(_cut(raw, cuts + [(a, b) for _, _, a, b in wants] + nc_spans))
    if len(topic) < 2:
        if nc_spans:
            # 主题句里只有「不用剪片直接成片」这类指令：那是指令，不是主题。
            # 留空让下游退到素材名；剩下的要求（「旁白要符合主题」）照旧生效。
            topic = ""
        else:
            # 剥完只剩一两个字：这句本来就不是「主题 + 附注」的结构（比如只写了
            # 「旁白要符合主题」）。宁可原样当主题，也别把用户唯一写的那句吃掉。
            topic = _tidy(_cut(raw, cuts))
            if wants:
                wants = []

    return Brief(topic=topic, head=head, tail=tail, no_cut=bool(nocut),
                 said=[raw[a:b].strip() for a, b in cuts],
                 wants=[(k, t) for k, t, _, _ in wants])
