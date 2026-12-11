"""一句话 → 出片参数。

**只翻译，不执行**：这里不建任务、不写文件、不碰素材列表。返回的是一份「准备填进
表单的字段」，填不填、要不要按下去是用户的事。所以它可以随便试、随便错。

为什么不让模型直接做决定：
- 模型对「转成竖屏」也会很自信地答 9:16，可 9:16 和 4:5 都是竖屏，猜错了用户要
  把整条片子重跑一遍。所以规矩是**值必须在白名单里，缺的槽位进 `ask`，不猜**；
- 反过来，模型答了个 `7:3` 这种不存在的比例，我们不能悄悄替他改成 9:16——那等于
  用他的嘴说了一句他没说的话。放进 `rejected` 说清楚，让他自己改。

分工：正则先扫一遍**确定性表达**（数字比例、字体名、格式后缀、1080/720），模型只补
模糊表达（「做成手机那种」「压小一点」）。正则优先，模型补空。模型连不上时正则那部分
照样能用——一句话入口不该因为模型挂了就整个不能点。
"""

from __future__ import annotations

import re

import canvas
import convert
import fonts


class NlError(RuntimeError):
    """给用户看的话术：这句话没法用、模型连不上。"""


# 一句话里最多认这么多动作。再多就不是一句话了，表单也放不下。
MAX_ACTIONS = 6

# 前端表单的字段名，`fields` 直接按这个顺序回填
FIELD_ORDER = ("ratio", "fit", "res", "sub_font", "cover_font", "format", "auto_edit")

VALID_RATIOS = tuple(canvas.RATIOS.keys())          # 9:16 / 16:9 / 1:1 / 4:5 / 3:4 / 4:3 / 21:9
VALID_FITS = tuple(canvas.FITS)                     # pad / crop / blur
VALID_RES = tuple(canvas.RESOLUTIONS)               # 1080 / 720
VALID_FORMAT = tuple(convert.CONTAINERS.keys()) + tuple(convert.AUDIO.keys())

# ── 正则：只认有把握的写法 ────────────────────────────────────────────────

# 9比16 / 9:16 / 9：16 / 16/9 / "16 比 9"
_RATIO_NUM = re.compile(r"(\d{1,2})\s*[比:：/]\s*(\d{1,2})")

# 「竖屏」「横屏」这类方向词。它们给了方向但没给到具体比例，所以只在没有数字比例
# 时才用，并且要在 say 里把推断说出来。
_RATIO_WORD = [
    (re.compile(r"竖屏|竖版|手机屏|刷手机|抖音|快手|视频号|小紅書|小红书|reels|shorts", re.I), "9:16"),
    (re.compile(r"横屏|横版|宽屏|电脑看|B站|b站|哔哩|youtube|油管", re.I), "16:9"),
    (re.compile(r"方形|方图|正方形|头像"), "1:1"),
    (re.compile(r"宽银幕|电影感|电影画幅|超宽"), "21:9"),
]

_FIT_WORD = [
    (re.compile(r"模糊|虚化|毛玻璃|高斯|背景糊"), "blur"),
    (re.compile(r"裁切|裁掉|裁剪|铺满|填满|不留黑边|没有黑边|去掉黑边"), "crop"),
    (re.compile(r"加边|补边|黑边|留白|加黑框|上下加"), "pad"),
]

_RES_WORD = [
    (re.compile(r"(?<!\d)1080\s*(?:p|P)?(?!\d)|全高清|高清1080|蓝光"), 1080),
    (re.compile(r"(?<!\d)720\s*(?:p|P)?(?!\d)|标清"), 720),
]

_AUTO_EDIT = re.compile(
    r"自动剪|剪一下|剪一条|剪成|出片|出成片|做成视频|生成视频|自动生成|直接剪|"
    r"开始剪|帮我剪|帮我做|剪辑一下|auto", re.I)

# 「转成 mp4」「要 mp3」「换成 mov 格式」——格式是容器，不是比例。
# 捕获必须以**字母开头**：否则「转成16:9」会抓到一个 `16`，然后报「不支持输出 16」。
_FORMAT_AFTER = re.compile(
    r"(?:转成|转|换成|换|导出成|导出为|要|存成|另存成|变成|做成)\s*"
    r"([a-zA-Z][a-zA-Z0-9]{1,4})\s*(?:格式|文件)?", re.I)
_FORMAT_BARE = re.compile(
    r"\b(mp4|mov|mkv|webm|avi|flv|ts|mp3|m4a|wav|flac|ogg)\b", re.I)

# 字体：「字幕用黑体」「字体用霞鹜文楷」「封面字体是楷体」
_SUB_FONT_HINT = re.compile(r"字幕.{0,6}字体|字幕用|字幕是|字幕换|字的字体", re.I)
_COVER_FONT_HINT = re.compile(r"封面.{0,6}字体|封面用|标题用|标题字体|封面字", re.I)
_FONT_ANY = re.compile(r"字体|用.*体|换成.*体")

# 「不要字幕」「别烧字幕」这类否定，别把它当成「用某个字体」
_NEG = re.compile(r"不要|别|无需|去掉|关掉|取消|不用")

# 模型给回来的字段（res 用 0 表示没说，因为 JSON 里 null 模型经常给成 "null"）
_MODEL_KEYS = ("ratio", "fit", "res", "sub_font", "cover_font", "format", "auto_edit")


def _ratio_ok(a: str, b: str) -> str | None:
    """把「9」「16」变成一个白名单里的比例；不是已知比例就 None。

    不做「写反也算」（16:9 写成 9:16 是另一件事），认不出就让人改，别替他翻。
    """
    try:
        pair = (int(a), int(b))
    except (TypeError, ValueError):
        return None
    for name, val in canvas.RATIOS.items():
        if val == pair:
            return name
    return None


def _font_names() -> list[dict]:
    """字体清单（name + label）。label 是给人看的中文名，「黑体」「楷体」走它。"""
    try:
        return fonts.catalog()
    except Exception:                         # noqa: BLE001 字体目录读不出来不该拖垮解析
        return []


def _match_font(text: str, cat: list[dict]) -> str:
    """从文本里认出用户说的是哪款字体。认不出就返回空串。

    先比 label（中文名），再比 name（family name）。长的 label 先试，
    免得「微软雅黑 粗」被「微软雅黑」抢先匹配掉。
    """
    hits: list[tuple[int, str]] = []
    for f in cat:
        for key in (f.get("label") or "", f.get("name") or ""):
            k = str(key).strip()
            if len(k) >= 2 and k.lower() in text.lower():
                hits.append((len(k), f["name"]))
    if not hits:
        return ""
    hits.sort(reverse=True)
    return hits[0][1]


def _regex_pass(text: str) -> dict:
    """确定性的那部分。返回只含「有把握」的字段。"""
    out: dict = {}

    # 比例：数字优先，方向词兜底
    m = _RATIO_NUM.search(text)
    if m:
        r = _ratio_ok(m.group(1), m.group(2))
        if r:
            out["ratio"] = r
        else:
            out.setdefault("rejected", []).append(
                f"「{m.group(1)}比{m.group(2)}」不是能用的画面比例，"
                f"可用的是 {'、'.join(VALID_RATIOS)}")
    if "ratio" not in out:
        for rx, val in _RATIO_WORD:
            if rx.search(text):
                out["ratio"] = val
                out["ratio_guessed"] = True
                break

    # 填充
    for rx, val in _FIT_WORD:
        if rx.search(text):
            out["fit"] = val
            break

    # 清晰度
    for rx, val in _RES_WORD:
        if rx.search(text):
            out["res"] = val
            break

    # 格式：先看「转成 xxx」这种带动词的，再看裸后缀
    m = _FORMAT_AFTER.search(text)
    if m:
        v = m.group(1).lower()
        if v in VALID_FORMAT:
            out["format"] = v
        else:
            # 「转成 rar」「要 png」——说了但做不到，要说清，不能当没听见
            out.setdefault("rejected", []).append(
                f"不支持输出 {v}，能选的是 {'、'.join(VALID_FORMAT)}")
    elif "ratio" not in out:
        # 没有「转成」这种动词时，裸后缀多半是在描述**源文件**
        # （「把 mp4 转成 9:16」里的 mp4 是输入）。所以有比例诉求的句子不认它，
        # 免得把源格式当成目标格式、白转一遍。
        m = _FORMAT_BARE.search(text)
        if m:
            out["format"] = m.group(1).lower()

    # 字体：字幕 / 封面分别认，分不清就两边都填（用户说「字体用 X」通常指全部）
    cat = _font_names()
    if cat and not _NEG.search(text.split("字体")[0][-6:] if "字体" in text else ""):
        name = _match_font(text, cat)
        if name:
            if _COVER_FONT_HINT.search(text) and not _SUB_FONT_HINT.search(text):
                out["cover_font"] = name
            elif _SUB_FONT_HINT.search(text) and not _COVER_FONT_HINT.search(text):
                out["sub_font"] = name
            else:
                out["sub_font"] = name
                out["cover_font"] = name

    # 自动剪辑
    if _AUTO_EDIT.search(text):
        out["auto_edit"] = True

    return out


def _model_messages(text: str, draft: dict) -> list[dict]:
    cat = _font_names()
    font_line = "、".join(f"{f.get('label')}（{f.get('name')}）" for f in cat) or "（无可用字体）"
    sys = (
        "你把用户的一句话拆成视频出片参数。只输出一个 JSON 对象，不要解释、不要 markdown。\n\n"
        "字段与可用值：\n"
        f"- ratio：画面比例，只能从 {'、'.join(VALID_RATIOS)} 里选。"
        "「竖屏」按 9:16、「横屏」按 16:9。\n"
        f"- fit：多出来的画面怎么处理，只能是 {'、'.join(VALID_FITS)}"
        "（pad=加边留黑、crop=裁切铺满、blur=背景模糊）。\n"
        f"- res：短边像素，只能是 {'、'.join(str(r) for r in VALID_RES)}。\n"
        f"- sub_font / cover_font：字体名，只能从这份清单里原样抄一个 name：{font_line}\n"
        f"- format：要转成的**容器格式**，只能从 {'、'.join(VALID_FORMAT)} 里选。"
        "注意「转成 9 比 16」说的是画面比例，不是容器。\n"
        "- auto_edit：是否要自动剪出一条成片（true/false）。\n"
        "- say：一句话复述你的理解，给用户看。\n"
        "- ask：缺少必要信息时，要问用户的话（数组）。\n"
        "- rejected：用户说了但值不合法时，说明为什么不合法（数组）。\n\n"
        "规矩：\n"
        "1. 用户没提到的字段给空串（res 给 0），**不要猜**。\n"
        "2. 值不在上面的集合里就放进 rejected 说明，绝对不要替换成别的值。\n"
        "3. 只输出 JSON。"
    )
    known = {k: v for k, v in draft.items() if k in _MODEL_KEYS}
    user = f"用户说：{text}\n\n（已由规则确定的部分，照抄即可：{known or '无'}）"
    return [{"role": "system", "content": sys}, {"role": "user", "content": user}]


def _call_model(cfg, msgs, chat_fn) -> dict:
    """拿一份 dict。`chat_fn` 用来在测试里顶掉真模型。"""
    if chat_fn is not None:
        try:
            raw = chat_fn(msgs)
        except NlError:
            raise
        except Exception as e:                # noqa: BLE001
            raise NlError(f"模型没连上（{type(e).__name__}）") from e
        if isinstance(raw, dict):
            return raw
        from llm import parse_json
        try:
            return parse_json(str(raw))
        except Exception as e:                # noqa: BLE001
            raise NlError(f"模型输出不是 JSON：{str(raw)[:120]}") from e

    import config
    import llm
    try:
        return llm.chat_json(cfg or config.load(), msgs)
    except Exception as e:                    # noqa: BLE001
        raise NlError(f"模型没连上（{type(e).__name__}）") from e


def _clean_model(data: dict) -> tuple[dict, list[str]]:
    """把模型给的值过一遍白名单。不合法的进 rejected，不替换、不丢。"""
    out: dict = {}
    bad: list[str] = []

    def pick(k):
        v = data.get(k)
        return v if v not in (None, "", 0, "0", "null", "None") else None

    r = pick("ratio")
    if r is not None:
        r = str(r).strip().replace("：", ":")
        if r in VALID_RATIOS:
            out["ratio"] = r
        else:
            bad.append(f"「{r}」不是能用的画面比例，可用的是 {'、'.join(VALID_RATIOS)}")

    f = pick("fit")
    if f is not None:
        f = str(f).strip().lower()
        if f in VALID_FITS:
            out["fit"] = f
        else:
            bad.append(f"「{f}」不是能用的填充方式，可用的是 {'、'.join(VALID_FITS)}")

    n = pick("res")
    if n is not None:
        try:
            n = int(float(str(n).rstrip("pP")))
        except ValueError:
            n = None
        if n in VALID_RES:
            out["res"] = n
        elif n is not None:
            bad.append(f"「{n}」不是能用的清晰度，可选 {'、'.join(str(x) for x in VALID_RES)}")

    allowed_fonts = {x["name"]: x for x in _font_names()}
    for k in ("sub_font", "cover_font"):
        v = pick(k)
        if v is None:
            continue
        v = str(v).strip()
        # 模型常把 label 抄回来，转成 name；两者都不认识就拒
        hit = v if v in allowed_fonts else next(
            (x["name"] for x in allowed_fonts.values()
             if str(x.get("label") or "").strip() == v), "")
        if hit:
            out[k] = hit
        else:
            bad.append(f"没有「{v}」这款字体，可用的是 "
                       f"{'、'.join(str(x.get('label') or x['name']) for x in allowed_fonts.values())}")

    v = pick("format")
    if v is not None:
        v = str(v).strip().lower().lstrip(".")
        if v in VALID_FORMAT:
            out["format"] = v
        else:
            bad.append(f"不支持输出 {v}，能选的是 {'、'.join(VALID_FORMAT)}")

    ae = data.get("auto_edit")
    if isinstance(ae, bool):
        out["auto_edit"] = ae
    elif str(ae).lower() in ("true", "1", "yes", "是"):
        out["auto_edit"] = True

    return out, bad


def _filter_ask(asked: list[str], fields: dict) -> list[str]:
    """把模型「为了周全而问」的问句筛掉。

    实测模型会把每个空字段都问一遍（「请指定输出容器格式 mp4/mov/mkv/…」
    「请指定短边分辨率 1080/720」），可用户压根没说要转格式、清晰度也有默认值。
    卡片上一堆无谓的问句，比不问还烦。只留**用户确实要做那件事**时缺的参数。
    """
    keep: list[str] = []
    for q in asked:
        if ("容器" in q or "格式" in q) and not fields.get("format"):
            continue
        if ("分辨率" in q or "短边" in q or "像素" in q) and not fields.get("res"):
            continue
        # 填充：没换画幅就谈不上「多出来的画面怎么办」；填充已定了也不用再问
        if any(k in q for k in ("填充", "加边", "裁切", "模糊", "黑边", "pad", "crop", "blur")) \
                and (fields.get("fit") or not fields.get("ratio")):
            continue
        if ("比例" in q or "竖屏" in q or "横屏" in q) and not fields.get("ratio"):
            continue
        if ("字体" in q) and (fields.get("sub_font") or fields.get("cover_font")):
            continue
        # 「要不要出成片」这种问法：用户真想出片会说，说了就有了；没说就是没这打算
        if any(k in q for k in ("自动剪辑", "成片", "出片")) and not fields.get("auto_edit"):
            continue
        keep.append(q)
    return keep


def _label(name: str) -> str:
    """字体 name → 给人看的中文名。`fields` 里存 name（下拉的 value 是这个），
    但复述要用 label，否则用户看到 `LXGW WenKai` 会以为选错了。"""
    for f in _font_names():
        if f.get("name") == name:
            return str(f.get("label") or name)
    return name


def _kind_of(field: str) -> str:
    return {"ratio": "ratio", "fit": "ratio", "res": "ratio",
            "sub_font": "font", "cover_font": "font",
            "format": "format", "auto_edit": "auto_edit"}[field]


def parse(cfg: dict | None = None, text: str = "", ctx: dict | None = None,
          chat_fn=None, use_model: bool = True) -> dict:
    """一句话 → 表单字段。**纯函数**：不建任务、不写文件。

    `ctx` 目前只用来知道「现在有没有素材」，没有素材时不推测「要不要出片」。
    `chat_fn` 注入假模型，给测试用；`use_model=False` 只跑正则（离线可用）。
    """
    text = str(text or "").strip()
    if not text:
        raise NlError("先说一句要做什么，比如「转成 9:16，字幕用黑体，然后自动剪辑」")
    if len(text) > 300:
        text = text[:300]

    draft = _regex_pass(text)
    rejected = list(draft.pop("rejected", []))
    say = ""
    used_model = False
    asked: list[str] = []

    if use_model:
        try:
            raw = _call_model(cfg, _model_messages(text, draft), chat_fn)
            mfields, mbad = _clean_model(raw if isinstance(raw, dict) else {})
            rejected += mbad
            say = str((raw or {}).get("say") or "").strip()[:200]
            asked += [str(x)[:120] for x in ((raw or {}).get("ask") or []) if str(x).strip()]
            used_model = True
            # 正则认得的不让模型改（数字比例、字体名这些正则更准）
            for k, v in mfields.items():
                draft.setdefault(k, v)
        except NlError:
            if chat_fn is not None:
                raise                     # 测试里注入的模型挂了就是真失败，别吞
            # 真模型挂了：正则那部分照用，前端会提示「只认出了这些」
            used_model = False

    # 收口：只留白名单内的字段
    fields = {k: "" for k in FIELD_ORDER}
    if draft.get("ratio") in VALID_RATIOS:
        fields["ratio"] = draft["ratio"]
    if draft.get("fit") in VALID_FITS:
        fields["fit"] = draft["fit"]
    if draft.get("res") in VALID_RES:
        fields["res"] = draft["res"]
    for k in ("sub_font", "cover_font"):
        if draft.get(k):
            fields[k] = draft[k]
    if draft.get("format") in VALID_FORMAT:
        fields["format"] = draft["format"]
    fields["auto_edit"] = bool(draft.get("auto_edit"))

    # 「竖屏」是推断出来的，要说出来让人有机会反驳
    if draft.get("ratio_guessed") and fields["ratio"]:
        asked.insert(0, f"「竖屏/横屏」我按 {fields['ratio']} 理解的，"
                        f"要别的比例（{'、'.join(VALID_RATIOS)}）直接改下拉。")

    # 缺槽：说了要动画面但没说怎么处理多出来的部分
    if fields["ratio"] and not fields["fit"]:
        fields["fit"] = canvas.DEFAULT_FIT
        asked.append(f"没说多出来的画面怎么办，先按「{canvas.FIT_LABEL[canvas.DEFAULT_FIT]}」"
                     f"（可选 {'、'.join(canvas.FIT_LABEL[f] for f in VALID_FITS)}）。")

    # 两条路互斥：转格式和出成片不是一个按钮能干完的
    conflict = ""
    if fields["format"] and fields["auto_edit"]:
        conflict = ("「转格式」和「自动剪辑」是两条路：转格式只换封装，不出片；"
                    "自动剪辑出的成片本来就是你选的格式。两个都要，先转格式再切到自动剪辑。")
        fields["auto_edit"] = False

    actions = []
    for k in FIELD_ORDER:
        if k == "fit" and not fields["ratio"]:
            continue                      # 没换画幅时填充没意义
        v = fields[k]
        if v in ("", False):
            continue
        actions.append({"kind": _kind_of(k), "field": k, "value": v})
        if len(actions) >= MAX_ACTIONS:
            break

    # 先筛掉模型的过度发问，再补「一句都没认出来」的兜底话术
    # （兜底那句本身带「格式」两个字，放在过滤前会被误杀）
    asked = _filter_ask(asked, fields)
    if not actions:
        asked.append("这句话里没认出可执行的事，说具体点：转成什么比例、字幕用什么字体、"
                     "还是转成哪种格式。")

    if not say:
        bits = []
        if fields["ratio"]:
            bits.append(f"画面 {fields['ratio']}"
                        f"（{canvas.FIT_LABEL.get(fields['fit'], fields['fit'])}）")
        if fields["sub_font"]:
            bits.append(f"字幕字体 {_label(fields['sub_font'])}")
        if fields["cover_font"]:
            bits.append(f"封面字体 {_label(fields['cover_font'])}")
        if fields["format"]:
            bits.append(f"转成 {fields['format'].upper()}")
        if fields["auto_edit"]:
            bits.append("然后自动剪辑出片")
        say = "；".join(bits) if bits else "没认出要做的事"

    return {"ok": bool(actions), "fields": fields, "actions": actions,
            "say": say, "ask": asked[:6], "rejected": rejected[:6],
            "conflict": conflict, "model": used_model}
