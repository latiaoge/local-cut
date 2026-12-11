"""一句话改片（P4）：把「剪掉第一段前 3 秒」翻成时间线上的 op。

三条规矩来自改造计划 §5，落地时一条没改：

1. **只产 op，不写工程**。落盘永远走 `project.mutate → ops.apply_ops`，校验只有一份。
   模型出错的表现和「手滑点错」一样，Ctrl+Z 能退——这是它敢直接落地的唯一理由。
2. **模糊指令只出提案**。分界线是**指令里有没有可核对的数字 / 序数 / 引号里的原文**，
   不是模型自不自信。「让它更紧凑一点」不落地；「剪掉第一段前 3 秒」直接落。
   模型说它很确定也没用——`is_specific()` 说了算，这是代码判据，不是感觉。
3. **模型不可用就说清楚**。宁可回「AI 没连上，先手动改」，也不要假装改好了。

**不碰磁盘**：时间线和素材信息由调用方（server.py）读好传进来。这样它和 `ops.py`
一样能在没有工程文件的地方被单独测，模型也能用 `chat_fn` 顶替掉。

    python helpers/ai_edit.py --dir <作业目录> --say "剪掉第一段前 3 秒" [--apply]
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ops  # noqa: E402


class AiError(RuntimeError):
    """给用户看的话术：模型连不上、输出不是 JSON、指令是空的。"""


# 一条指令最多能翻出多少 op。再多就不是「一句话」了，也让提案面板放不下。
MAX_OPS = 12

# 「有没有可核对的对象」的三条判据。命中任一 → 直接落地。
#   「第 2 段」「最后一段」——序数，指向明确
#   「3 秒」「0.5s」——数量，可核对
#   「把『一次搞定』改成」——引号里的原文，指向明确
# 注意「开头 / 结尾」不算：它只是方向，没有量。「把开头剪掉一点」剪多少是用户的
# 审美决定，模型猜一个 0.5 秒替他按下去，就是这条规矩要防的事。
_ORDINAL = re.compile(r"第\s*[一二三四五六七八九十两\d]+\s*(?:段|条|句|个)|"
                      r"最后\s*[一那]?\s*(?:段|条|句)|"
                      r"倒数第\s*[一二三四五六七八九十两\d]+\s*(?:段|条|句)")
_QUANTITY = re.compile(r"\d+(?:\.\d+)?\s*(?:秒|s|S|分)|[一二两三四五六七八九十]+\s*(?:秒|段)")
_QUOTED = re.compile(r"[「『“\"]([^」』”\"]{1,60})[」』”\"]")

# 第四类：**有选区时**，指代词不再是歧义。
# 但「这段剪短一点」光解开位置还不够——剪多少仍然要模型猜，所以还要求动作本身不带量。
# 判据是「指代 + 无参数动词」两条都中，而不是「有指代」，这样「剪短一点」照样出提案。
_DEICTIC = re.compile(r"这\s*[段条句个处]|该\s*[段条句]|它|这里")
_BARE_VERB = re.compile(r"删|去掉|移除|保留|恢复|取消")
# 「删掉后面那部分」——动作明确、位置由选区解开，可「那部分」是多大？还是要问。
# 范围一旦模糊，第四类判据就不成立（前三类不受影响：「剪掉前 3 秒」有数量，照样落）。
_VAGUE_SPAN = re.compile(r"部分|一半|半截|前半|后半|前段|后段|一些|一点|些")

_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def is_specific(text: str, sel_valid: bool = False) -> bool:
    """这句话有没有可核对的对象。有 → 落地；没有 → 只出提案等确认。

    为什么不用模型的 confidence：模型对「让它紧凑点」也很自信，而它给出的 op 是猜的。
    「紧凑」到底剪哪一段、剪多少，是用户的审美决定，不该由模型替他按下去。

    `sel_valid=True` 表示界面上有选中项、且这个 id 在时间线里确实存在。此时「这段/这条/它」
    的指向已经由界面确定，可以算一个可核对的对象——**但只在动作不含量的时候**：
    「把它删掉」落，「这段剪短一点」还是要问（剪多少没人说）。
    """
    s = str(text or "")
    if _ORDINAL.search(s) or _QUANTITY.search(s) or _QUOTED.search(s):
        return True
    if _VAGUE_SPAN.search(s):
        return False
    return bool(sel_valid and _DEICTIC.search(s) and _BARE_VERB.search(s))


def _resolve_sel(data: dict, sel: dict | None) -> str | None:
    """把界面传来的选区翻成一行说明。对不上就返回 None，当作「没选」。

    故意不报错：选区只是辅助信息，前端传了脏 id（时间线刚被改过、id 已经没了）
    不该让整句话作废——退回没有选区的老行为，顶多是多问一句。
    """
    if not isinstance(sel, dict):
        return None
    sid = str(sel.get("id") or "").strip()
    if not sid:
        return None
    want = str(sel.get("track") or "").strip()
    for tr in data.get("tracks") or []:
        kind = str(tr.get("type") or "")
        if want and kind != want:
            continue
        for c in tr.get("clips") or []:
            if str(c.get("id") or "") != sid:
                continue
            if kind == "video":
                return (f"当前选中：{sid}（视频轨，轴上 {_t(c.get('start'))}–"
                        f"{_t((c.get('start') or 0) + (c.get('dur') or 0))}s，"
                        f"源片 {_t(c.get('in'))}–{_t(c.get('out'))}s）")
            if kind == "subtitle":
                return (f"当前选中：{sid}（字幕轨，{_t(c.get('start'))}–"
                        f"{_t(c.get('end'))}s「{str(c.get('text') or '')}」）")
            return f"当前选中：{sid}（{kind} 轨）"
    return None


def _t(v) -> str:
    return f"{float(v or 0):.2f}"


def describe_timeline(data: dict, media: dict | None = None) -> str:
    """把时间线写成人能读、模型也读得准的一段文字。

    只写**能把指令对上号**的东西：id、轴上位置、源片入出点、字幕原文、转场。
    缩略图地址、文件路径这类不写——它们对翻译指令没帮助，只会把上下文撑长。
    """
    lines: list[str] = []
    name = str(data.get("name") or "").strip()
    if name:
        lines.append(f"片名：{name}")
    head = float(data.get("cover_head") or 0)
    fin = data.get("final_duration")
    dur = float(data.get("duration") or 0)
    tail = f"；成片 {_t(fin)}s" + (f"（前面 {_t(head)}s 是封面）" if head > 0 else "") \
        if fin else ""
    lines.append(f"剪辑轴总长 {_t(dur)}s{tail}")

    for tr in data.get("tracks") or []:
        kind = tr.get("type")
        clips = tr.get("clips") or []
        lock = "" if not tr.get("readonly") else "，只读快照"
        if kind == "video":
            lines.append(f"视频轨（{len(clips)} 段{lock}）：")
            for c in clips:
                seg = (f"  {c.get('id')} 轴上 {_t(c.get('start'))}–"
                       f"{_t((c.get('start') or 0) + (c.get('dur') or 0))}s"
                       f"（{_t(c.get('dur'))}s）"
                       f"，源片 {_t(c.get('in'))}–{_t(c.get('out'))}s")
                if float(c.get("speed") or 1) != 1:
                    seg += f"，{float(c['speed']):.2f} 倍速"
                tn = c.get("trans_out") or {}
                if tn.get("dur"):
                    seg += (f"｜这段后面接"
                            f"{ops.TRANS_TYPES.get(str(tn.get('type')), '转场')} "
                            f"{_t(tn.get('dur'))}s")
                lines.append(seg)
        elif kind == "subtitle":
            lines.append(f"字幕轨（{len(clips)} 条{lock}）：")
            for c in clips:
                lines.append(f"  {c.get('id')} {_t(c.get('start'))}–{_t(c.get('end'))}s"
                             f"「{str(c.get('text') or '')}」")
        elif kind == "voice":
            lines.append(f"旁白轨（{len(clips)} 段，只读）：")
            for c in clips:
                lines.append(f"  {c.get('id')} {_t(c.get('start'))}–"
                             f"{_t((c.get('start') or 0) + (c.get('dur') or 0))}s")

    if media:
        # 源片全长决定 trim 的边界，模型不知道这个数就会开出剪不动的量
        spans = [f"{mid} {_t(m.get('dur'))}s"
                 for mid, m in media.items() if isinstance(m, dict) and m.get("dur")]
        if spans:
            lines.append("素材全长：" + "，".join(spans))
    return "\n".join(lines)


# ---------- 提示词 ----------

SYSTEM = """你是视频剪辑台的指令翻译器。用户说一句话，你把它翻译成时间线上的原子操作（op）。

只输出一个 JSON 对象，不要解释、不要 markdown 围栏：
{"say":"一句话说明你要做什么（不超过 30 字）","track":"video","ops":[...]}

track 只能是 video（剪画面）或 subtitle（改字幕），一次只改一条轨。
op 只能是下面这些形状，一个字段都不要多：

video：{"op":"trim","clip":"c1","edge":"in","delta":3}     剪掉开头 3 秒（edge=out 剪结尾）
       {"op":"trim","clip":"c1","edge":"out","to":5}        把出点挪到源片第 5 秒
       {"op":"split","clip":"c1","at":4}                    在轴上的 4 秒处切开
       {"op":"delete","clip":"c1"}
       {"op":"move","clip":"c2","to_index":0}               挪到第 1 位（0 起算）
       {"op":"add_transition","clip":"c1","type":"black","dur":0.5}
       {"op":"remove_transition","clip":"c1"}
subtitle：{"op":"set_text","clip":"s1","text":"新的一句"}
          {"op":"retime","clip":"s1","start":1.0,"end":2.4}
          {"op":"add_cue","start":1.0,"end":2.4,"text":"新的一句"}
          {"op":"delete_cue","clip":"s1"}

规则：
1. clip 只能用时间线里列出的 id；「第一段/第一句」是列出的第一条，「最后一条」是最后一条。
2. 用户给的数字照抄，不要凑整、不要吸附到别的时间点。
3. 做不了的事（配乐、变速、调色、写文案、加特效）或说不清改哪里时，ops 给 []，
   在 say 里一句话说清楚，不要猜一个动作出来。
4. 出现「当前选中：xxx」时，指令里的「这段/这条/这句/它」默认就指它；但指令明确说的是
   别的位置（「第一段」「最后一句」）时，按指令说的来，别被选中项带跑。

例子：
指令：剪掉第一段开头 3 秒
{"say":"剪掉第一段开头 3 秒","track":"video","ops":[{"op":"trim","clip":"c1","edge":"in","delta":3}]}

指令：把这段剪到 5 秒以内
{"say":"从结尾剪到 5 秒，保留开头","track":"video","ops":[{"op":"trim","clip":"c1","edge":"out","to":5}]}

指令：把第二句字幕往后挪 0.5 秒
{"say":"第二句字幕整体后移 0.5 秒","track":"subtitle","ops":[{"op":"retime","clip":"s2","start":3.02,"end":4.57}]}

指令：帮我配一段欢快的音乐
{"say":"配乐还没做，现在只能改画面和字幕","ops":[]}"""


def _messages(desc: str, text: str, history: list[dict] | None,
              sel_line: str | None = None) -> list[dict]:
    msgs = [{"role": "system", "content": SYSTEM}]
    for h in (history or [])[-6:]:
        if not isinstance(h, dict):        # 前端传什么都可能，别为一条坏数据整句作废
            continue
        role = "assistant" if str(h.get("role")) == "assistant" else "user"
        content = str(h.get("content") or "").strip()[:400]
        if content:
            msgs.append({"role": role, "content": content})
    body = f"时间线：\n{desc}"
    if sel_line:
        # 放在时间线之后、指令之前：模型的注意力正好落在「指令里的那个它」上
        body += f"\n\n{sel_line}"
    body += f"\n\n指令：{text}"
    msgs.append({"role": "user", "content": body})
    return msgs


def _down(e: Exception) -> AiError:
    """模型这头出任何事（连不上、超时、协议变了）都归成这一句。"""
    return AiError(f"AI 没连上（{type(e).__name__}），这一步先手动改；"
                   f"模型恢复后再试一次。")


def _call_model(cfg, msgs, chat_fn):
    """拿一份 dict 回来。chat_fn 用来在测试里顶掉真模型。"""
    if chat_fn is not None:
        try:
            raw = chat_fn(msgs)
        except AiError:
            raise
        except Exception as e:              # noqa: BLE001 和真模型走同一套降级
            raise _down(e) from e
        if isinstance(raw, dict):
            return raw
        from llm import parse_json          # 延迟导入：纯函数测试用不到 requests
        try:
            return parse_json(str(raw))
        except Exception as e:              # noqa: BLE001
            raise AiError(f"模型输出不是 JSON：{str(raw)[:120]}") from e

    import config
    import llm
    try:
        return llm.chat_json(cfg or config.load(), msgs)
    except Exception as e:                  # noqa: BLE001 连不上、超时、协议变了都算
        raise _down(e) from e


def _items(data: dict, track: str) -> tuple[list[dict], float]:
    """从时间线数据里取出某条轨的 items + 字幕的边界（画面总长）。"""
    for tr in data.get("tracks") or []:
        if tr.get("type") == track:
            return list(tr.get("clips") or []), float(data.get("duration") or 0)
    return [], float(data.get("duration") or 0)


def _summary(items: list[dict], track: str) -> dict:
    if track == "video":
        return {"段数": str(len(items)), "总长": _t(ops.total(items)) + "s"}
    return {"条数": str(len(items)),
            "最晚": _t(max((float(c.get("end") or 0) for c in items), default=0)) + "s"}


def _span(c: dict) -> str:
    return f"{_t(c.get('start'))}–{_t(c.get('end'))}s"


def _trans_text(c: dict) -> str:
    t = c.get("trans_out") or {}
    if not t.get("dur"):
        return "无"
    return f"{ops.TRANS_TYPES.get(str(t.get('type')), '转场')} {_t(t['dur'])}s"


def _diff_rows(before: list[dict], after: list[dict], track: str) -> list[dict]:
    """提案面板要看的对照：整体变了多少 + 具体哪几条变了。

    只列「看得出差别」的字段——把每条 clip 的全部字段铺开，用户反而不看。
    """
    a, b = _summary(before, track), _summary(after, track)
    rows = [{"k": k, "a": a[k], "b": b[k]} for k in a if a[k] != b[k]]

    old = {str(c.get("id")): c for c in before}
    new = {str(c.get("id")): c for c in after}
    for cid, c in new.items():
        o = old.get(cid)
        if o is None:
            rows.append({"k": f"{cid} 新增", "a": "—",
                         "b": (f"「{c.get('text')}」" if track == "subtitle" else "一段")})
            continue
        if track == "subtitle" and str(o.get("text")) != str(c.get("text")):
            rows.append({"k": f"{cid} 文字", "a": str(o.get("text")), "b": str(c.get("text"))})
        if track == "subtitle" and _span(o) != _span(c):
            rows.append({"k": f"{cid} 时间", "a": _span(o), "b": _span(c)})
        if track == "video":
            if float(o.get("in") or 0) != float(c.get("in") or 0):
                rows.append({"k": f"{cid} 源片入点",
                             "a": _t(o.get("in")) + "s", "b": _t(c.get("in")) + "s"})
            if float(o.get("out") or 0) != float(c.get("out") or 0):
                rows.append({"k": f"{cid} 源片出点",
                             "a": _t(o.get("out")) + "s", "b": _t(c.get("out")) + "s"})
            if _trans_text(o) != _trans_text(c):
                rows.append({"k": f"{cid} 转场", "a": _trans_text(o), "b": _trans_text(c)})
    for cid in old:
        if cid not in new:
            rows.append({"k": f"{cid} 删除", "a": "有", "b": "—"})
    return rows[:8]


def nl_to_ops(instruction: str, data: dict, media: dict | None = None,
              cfg: dict | None = None, chat_fn=None,
              history: list[dict] | None = None,
              sel: dict | None = None) -> dict:
    """一句话 → 一串 op（已经过干跑校验）。

    返回 dict，不会抛异常给调用方（除了空指令）：
        say / track / ops / describes / diff / need_confirm / error

    `error` 非空 = 这条指令不能落地（越界、校验不过、模型没给出 op），
    此时 `ops` 仍原样返回，方便界面把「它想干什么」也显示出来。

    `sel` = 界面上选中的那一项（`{"id": "s3", "track": "subtitle"}`）。给了就写进提示词，
    让「这句」有一个确定的指向；id 对不上时间线时当没给。
    """
    text = str(instruction or "").strip()
    if not text:
        raise AiError("先说一句要改什么")

    desc = describe_timeline(data, media)
    sel_line = _resolve_sel(data, sel)
    raw = _call_model(cfg, _messages(desc, text, history, sel_line), chat_fn)

    if not isinstance(raw, dict):
        raise AiError("模型返回的不是对象")
    ops_raw = raw.get("ops")
    ops_list = [o for o in (ops_raw if isinstance(ops_raw, list) else [])
                if isinstance(o, dict)][:MAX_OPS]
    say = str(raw.get("say") or "").strip()
    track = "subtitle" if str(raw.get("track") or "").strip().lower() == "subtitle" else "video"

    names = {str(o.get("op") or "") for o in ops_list}
    has_sub = bool(names & set(ops.SUB_OP_NAMES))
    has_vid = bool(names & set(ops.OP_NAMES))
    out = {"say": say, "track": track, "ops": ops_list,
           "describes": [ops.describe(o) for o in ops_list],
           "diff": [], "need_confirm": not is_specific(text, bool(sel_line)),
           "error": None}
    if not out["say"]:
        # 模型经常只给 ops 不给话：界面上总得有一句能读的
        out["say"] = "；".join(out["describes"])

    if not ops_list:
        out["error"] = say or "这句话我没听出要改哪里。可以说「剪掉第一段开头 3 秒」这种带具体位置的。"
        return out
    if has_sub and has_vid:
        # 两条轨各有自己的撤销栈，混在一批里「撤一步」到底撤哪本账说不清
        out["error"] = ("一句话里既要剪画面又要改字幕，分两次说——"
                        "先剪好画面，再说字幕的事。")
        return out
    if has_sub:
        track = "subtitle"
        out["track"] = track

    # insert 需要「哪个素材的哪一段」，这两样都不在模型手里——它编一个 media id 出来
    # 只会得到「素材不在表里」这种看不懂的话。直接说清该去哪儿加。
    if "insert" in names:
        out["error"] = ("加素材要在左边素材库里点「＋」或者把卡片拖到视频轨上，"
                        "一句话改片这一版不做插入。")
        return out

    unknown = names - set(ops.OP_NAMES) - set(ops.SUB_OP_NAMES)
    if unknown:
        out["error"] = f"这个操作还没实现：{'、'.join(sorted(unknown))}。"
        return out

    items, limit = _items(data, track)
    if not items and track == "video":
        out["error"] = "视频轨是空的，没有可改的片段。"
        return out
    if not items and track == "subtitle":
        out["error"] = "这个作业还没有字幕轨——先出一次片，有字幕了才谈得上改。"
        return out

    notes: list[str] = []
    try:
        after = ops.replay(items, ops_list, media or {}, notes, track, limit)
    except ops.OpError as e:
        # 话术原样透出去：ops.py 里那句「这段只剩 2.4 秒，剪 3 秒就剪没了」比
        # 「参数越界」有用得多，模型和用户看的是同一句
        out["error"] = str(e)
        return out

    out["diff"] = _diff_rows(items, after, track)
    return out


# ---------- 命令行：验收用，也方便单条指令排查 ----------

def main() -> None:
    ap = argparse.ArgumentParser(description="把一句话翻成时间线操作（不落盘，除非 --apply）")
    ap.add_argument("--dir", required=True, help="作业目录（有 project.json 或 edl.json）")
    ap.add_argument("--say", required=True, help="要改什么")
    ap.add_argument("--sel", default=None,
                    help="选中项 id（可带轨：s3 或 subtitle:s3），等价于界面上点中它")
    ap.add_argument("--apply", action="store_true", help="确认无误后真的落盘")
    args = ap.parse_args()

    import project
    d = Path(args.dir)
    data = project.timeline(d)
    proj = project.load_project(d)
    sel = None
    if args.sel:
        tr, _, sid = str(args.sel).partition(":")
        sel = {"id": sid or tr, "track": tr if sid else ""}
    plan = nl_to_ops(args.say, data, proj.get("media") or {}, sel=sel)

    print(f"轨道：{plan['track']}")
    if plan["say"]:
        print(f"AI：{plan['say']}")
    for s in plan["describes"]:
        print(f"  · {s}")
    for row in plan["diff"]:
        print(f"  {row['k']}: {row['a']} → {row['b']}")
    if plan["need_confirm"]:
        print("（指令里没有具体位置/数量，只出提案）")
    if plan["error"]:
        print(f"不能落地：{plan['error']}")
        return
    if args.apply:
        project.mutate(d, plan["ops"], "apply", plan["track"])
        print("已落盘")
    else:
        print("（干跑，没写文件；加 --apply 才落地）")


if __name__ == "__main__":
    main()
