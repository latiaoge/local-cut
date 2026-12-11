"""时间线的原子操作（P2）：人拖一下、AI 说一句，最后都落到这里的 op 上。

为什么要有这一层：界面拖一下是 `trim`，AI 说「剪掉第一段前 3 秒」也是 `trim`。
人和模型走同一条路，模型出错时的表现就跟「手滑点错」一样，Ctrl+Z 能退——这是改造
计划 §5 的第一条硬规定。校验也只在**这里**做一次；界面再算一套时间算术，迟早两套
结果打架。

四个约定：

1. **视频轨和字幕轨各有一个独立的撤销栈**（`history` / `history_subs`）。分开是为了
   让「改字幕」不会顺手把剪好的片段撤回去——两条轨的时间模型都不一样，共用一个游标
   必然会出现「撤销一次，两条轨各退半步」。声音轨仍是只读快照（稿子在 voiceover.json，
   改字等于重配，不在这一层做）。
2. **时间一律用剪辑轴秒**（用户看到的那条轴）。源片内时间只在 `trim` 的 `to` 参数
   里出现，其余都用轴上的位置。
3. **校验不过抛 `OpError`**，`str(e)` 直接给用户看：中文、带数字、说清为什么不行
   （「这段只剩 2.4s，再剪 3s 就没了」比「参数越界」有用）。
4. **不做帧对齐**。老 edl 里的 start/end 是 whisper 给的原始浮点，取整就回不去了；
   而且 render 那边本来就是 `-ss/-t` 亚帧精度。真要按帧切，用户会看到自己填的
   3.00 变成 3.04，反而像 bug。

    python helpers/ops.py --demo        # 跑一遍内置的小剧本，看行为
"""

from __future__ import annotations

import copy
import re
import sys
from pathlib import Path

# 单段最短。低于 0.3s 在 24fps 上是 7 帧，屏幕上就闪一下，听感上是个"咔"。
MIN_CLIP = 0.3

# 音频块最短。比画面宽松：0.1s 的音效听得出是个"嗒"，不算噪声。
AUDIO_MIN = 0.1

# 时长变化超过这个数就提醒字幕没跟着挪。1e-3 是浮点噪声的下限。
SILENT_EPS = 1e-3

TYPE_CN = {"video": "视频", "voice": "旁白", "subtitle": "字幕", "bgm": "音乐",
           "audio": "音频"}

# 每条轨自己的撤销栈字段名。视频轨沿用 P2 的 "history"（已有工程文件不用迁移），
# 字幕轨和音频轨各起一个。三条轨的游标各管各的，互不干扰。
HIST_KEY = {"video": "history", "subtitle": "history_subs", "audio": "history_audio"}

# 转场：只做**不吃时长**的那两种（黑场 / 白场）。
# 为什么不做叠化（xfade）：叠化要让两段画面同时出现，成片总长必然少掉一个转场的时长，
# 而旁白是按老总长合成好的——少 0.4s 就会出现「话音没落画面就断了」。要吃得下这个
# 变化，得连旁白一起重算，那是另一个量级的事，不在 P3。
TRANS_TYPES = {"black": "黑场", "white": "白场"}

# 8 帧（24fps）以下看着像闪了一下，不是转场
TRANS_MIN, TRANS_MAX = 0.12, 2.0

# 一条字幕的下限：比这更短，字幕还没读完就没了
CUE_MIN = 0.2

# 一条字幕最多这么多字。两行 × 14 字是 28，留一点余量给标点；
# 再长就会烧到画面外（write_ass 的 size 和 margin 是固定的）。
CUE_MAX = 40


class OpError(ValueError):
    """op 不合法。消息直接给用户看，不要写「参数越界」这种话。"""


# ---------- 时间算术 ----------

def span(c: dict) -> float:
    """一条 clip 在剪辑轴上占多长（源片长度 ÷ 倍速）。"""
    speed = float(c.get("speed") or 1.0) or 1.0
    return max(0.0, (float(c["out"]) - float(c["in"])) / speed)


def starts(clips: list[dict]) -> list[float]:
    """每条 clip 的入点（视频轨首尾相接，所以是累加）。"""
    out: list[float] = []
    cur = 0.0
    for c in clips:
        out.append(round(cur, 6))
        cur += span(c)
    return out


def total(clips: list[dict]) -> float:
    return round(sum(span(c) for c in clips), 6)


def ends(clips: list[dict]) -> float:
    return round(sum(span(c) for c in clips), 6)


# ---------- 定位 ----------

def _locate(clips: list[dict], cid) -> tuple[int, dict]:
    for i, c in enumerate(clips):
        if str(c.get("id")) == str(cid):
            return i, c
    # 给了个不在视频轨上的 id：说清楚，别让用户以为坏了
    if not str(cid or "").startswith("c"):
        raise OpError(f"{cid} 不在视频轨上——这一版只能剪视频，字幕和旁白要等 P3")
    raise OpError(f"找不到片段 {cid}（可能已经被删了，刷新一下页面）")


def _media_dur(media: dict, c: dict) -> float:
    m = (media or {}).get(c.get("media")) or {}
    try:
        return max(0.0, float(m.get("dur") or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _speed(c: dict) -> float:
    return float(c.get("speed") or 1.0) or 1.0


def _next_id(clips: list[dict]) -> str:
    n = 0
    for c in clips:
        m = re.fullmatch(r"c(\d+)", str(c.get("id") or ""))
        if m:
            n = max(n, int(m.group(1)))
    return f"c{n + 1}"


def _num(op: dict, key: str, default=None) -> float:
    v = op.get(key, default)
    if v is None:
        raise OpError(f"{op.get('op')} 缺少参数 {key}")
    try:
        return float(v)
    except (TypeError, ValueError):
        raise OpError(f"{op.get('op')} 的 {key} 不是数字：{v!r}") from None


# ---------- 四个操作 ----------

def _trim(clips: list[dict], op: dict, media: dict, notes: list[str]) -> None:
    """裁一头。`delta` 是「把这条边往里推多少秒」（正数=变短，负数=把剪掉的要回来）。

    两种写法：
      {"op":"trim","clip":"c2","edge":"in","delta":3}    前 3 秒不要
      {"op":"trim","clip":"c2","edge":"out","to":7.5}    出点落在源片 7.5s
    """
    i, c = _locate(clips, op.get("clip"))
    edge = str(op.get("edge") or "in")
    if edge not in ("in", "out"):
        raise OpError("trim 的 edge 只能是 in 或 out")

    speed = _speed(c)
    src_in, src_out = float(c["in"]), float(c["out"])
    cur = span(c)
    if op.get("to") is not None:
        new = _num(op, "to")
    else:
        delta = _num(op, "delta", 0.0)
        new = (src_in + delta) if edge == "in" else (src_out - delta)

    m_dur = _media_dur(media, c)
    if edge == "in":
        lo, hi = 0.0, src_out - MIN_CLIP * speed
        if hi < lo:                      # 本来就短于下限：只要求还在里面
            hi = src_out
        moved = new - src_in
        if new < lo - 1e-9:
            raise OpError(f"{c['id']} 的入点不能到 {new:.2f}s（源片从 0s 开始）")
        if new > hi + 1e-9:
            raise OpError(f"{c['id']} 这段只剩 {cur:.2f}s，再剪 {moved:.2f}s 就剪没了"
                          f"（每段至少留 {MIN_CLIP}s）")
        c["in"] = round(new, 3)
    else:
        lo, hi = src_in + MIN_CLIP * speed, (m_dur if m_dur > 0 else float("inf"))
        if hi < lo:
            hi = float("inf")
        moved = src_out - new
        if new > hi + 1e-9:
            raise OpError(f"{c['id']} 的出点不能到 {new:.2f}s（源片只有 {m_dur:.2f}s）")
        if new < lo - 1e-9:
            raise OpError(f"{c['id']} 这段只剩 {cur:.2f}s，再剪 {moved:.2f}s 就剪没了"
                          f"（每段至少留 {MIN_CLIP}s）")
        c["out"] = round(new, 3)


def _split(clips: list[dict], op: dict, media: dict, notes: list[str]) -> None:
    """在轴上某一秒切一刀，切成两条独立 clip（后面就能分别裁/删）。

    `at` 是**剪辑轴**上的秒数。界面点播放头切，给的就是这个数；换回源片时间由这里做，
    因为只有这里知道这条 clip 的 in 和 speed。
    """
    i, c = _locate(clips, op.get("clip"))
    at = _num(op, "at")
    st = starts(clips)[i]
    dur = span(c)
    left = at - st
    if left < MIN_CLIP - 1e-9 or dur - left < MIN_CLIP - 1e-9:
        raise OpError(f"切点太靠边：{c['id']} 长 {dur:.2f}s，切在 {max(0.0, left):.2f}s 处，"
                      f"两边都得留 {MIN_CLIP}s 以上")
    cut = float(c["in"]) + left * _speed(c)
    tail = copy.deepcopy(c)
    tail["id"] = _next_id(clips)
    tail["in"] = round(cut, 3)
    c["out"] = round(cut, 3)
    # 切开之后，原来的「出点转场」属于后半段（它才是接到下一段的那一头）；
    # 前后两半之间是同一个镜头连着放，不该凭空多一个黑场。
    c["trans_out"] = None
    clips.insert(i + 1, tail)


def _delete(clips: list[dict], op: dict, media: dict, notes: list[str]) -> None:
    """删一条。视频轨首尾相接，删掉自然就合上了（没有"洞"要填）。"""
    i, c = _locate(clips, op.get("clip"))
    if len(clips) <= 1:
        raise OpError("最后一段不能删——删了就没有画面了。想留一半可以先「切一刀」再删")
    clips.pop(i)


def _move(clips: list[dict], op: dict, media: dict, notes: list[str]) -> None:
    """换顺序。只支持同轨内挪位置，搬到别的轨道要等 P3（轨道类型不相容）。"""
    i, c = _locate(clips, op.get("clip"))
    if op.get("to_track"):
        raise OpError("这一版只能在视频轨内部换顺序，搬轨道要等 P3")
    try:
        to = int(op.get("to_index"))
    except (TypeError, ValueError):
        raise OpError("move 要带 to_index（挪到第几段，从 0 数）") from None
    n = len(clips)
    if not 0 <= to < n:
        raise OpError(f"目标位置 {to} 越界——这条轨只有 {n} 段（位置从 0 数）")
    if to == i:
        return
    clips.pop(i)
    clips.insert(to, c)


def _insert(clips: list[dict], op: dict, media: dict, notes: list[str]) -> None:
    """从素材库往视频轨插一段：在 `at` 这个轴位置插进一段**别的文件**。

    视频轨首尾相接，插进去后面的画面自然整体后移——这就是剪映的「插入」，不是覆盖。
    代价写在契约里：**旁白是整条录音，不会跟着后移**，插入点之后的声画会错开
    `新段时长`。字幕能在 apply_ops 里补（跟着挪），旁白补不了。

    `at` 落在某个片段中间时先切一刀再插；贴着段首/段尾就插在缝上，不做无谓的切。
    """
    mid = str(op.get("media") or "").strip()
    m = (media or {}).get(mid) or {}
    if not mid or not m:
        raise OpError(f"素材 {mid or '(没给)'} 不在这个工程的素材表里——从素材库重新拖一次")
    mdur = float(m.get("dur") or 0.0)
    if mdur <= 0:
        raise OpError(f"素材「{Path(str(m.get('path') or mid)).name}」读不出时长，插不进来"
                      f"（文件可能已经被移走或改名）")

    a = _num(op, "in", 0.0)
    b = _num(op, "out", mdur)
    if a < -1e-9:
        raise OpError("插入素材的入点不能是负数")
    if b > mdur + 1e-6:
        raise OpError(f"取段超出素材长度：这个素材只有 {mdur:.2f}s，要的是 0–{b:.2f}s")
    if b - a < MIN_CLIP - 1e-9:
        raise OpError(f"插入的片段至少 {MIN_CLIP}s，现在只有 {b - a:.2f}s")

    at = max(0.0, _num(op, "at", 0.0))
    st = starts(clips)
    idx = len(clips)
    for i, c in enumerate(clips):
        if at < st[i] + span(c) - 1e-6:
            idx = i
            break
    if idx < len(clips):
        left = at - st[idx]
        if left > MIN_CLIP and span(clips[idx]) - left > MIN_CLIP:
            _split(clips, {"clip": clips[idx]["id"], "at": round(at, 3)}, media, notes)
            idx += 1                    # 切完刀口后面那段才是插入点的下一段
        elif left > MIN_CLIP:
            idx += 1                    # 贴着段尾：插在这段后面

    new = {
        "id": _next_id(clips), "media": mid,
        "in": round(a, 3), "out": round(b, 3), "speed": 1.0, "gain_db": 0,
        "fade_in": 0.0, "fade_out": 0.0, "trans_in": None, "trans_out": None, "fx": [],
    }
    src = str(m.get("path") or "")
    if src:
        # 导回 edl 时写成 segment.source——render 的 extract() 按它取片，
        # 所以「一段来自别的文件」这件事只靠这一个字段表达
        new["src"] = src
    clips.insert(idx, new)
    name = Path(src).name if src else mid
    notes.append(f"已插入「{name}」（{b - a:.2f}s）到 {at:.2f}s 处，后面的画面整体后移")


def _trans_cap(a: dict, b: dict) -> float:
    """两段之间能放多长的转场。

    黑场/白场是「A 的后半截渐暗 + B 的前半截渐亮」，各占 `dur/2`，所以 dur 不能超过
    较短那段的时长——否则片段还没亮起来就该切下一段了，看着是一段黑屏。
    """
    return max(0.0, min(span(a), span(b)))


def _set_transition(clips: list[dict], op: dict, media: dict, notes: list[str]) -> None:
    """在「这条 clip 与下一段之间」加一个转场。

    `dur` 是**整个转场的时长**（黑场 0.4s = 前一段最后 0.2s 渐暗 + 后一段头 0.2s 渐亮）。
    """
    i, c = _locate(clips, op.get("clip"))
    if i >= len(clips) - 1:
        raise OpError(f"{c['id']} 是最后一段，后面没有画面，转场要加在两段之间")
    kind = str(op.get("type") or "black")
    if kind not in TRANS_TYPES:
        raise OpError(f"不认识的转场「{kind}」——现在只有 "
                      f"{' / '.join(f'{k}（{v}）' for k, v in TRANS_TYPES.items())}")
    dur = _num(op, "dur", 0.4)
    nxt = clips[i + 1]
    cap = _trans_cap(c, nxt)
    if dur < TRANS_MIN - 1e-9:
        raise OpError(f"转场至少 {TRANS_MIN}s（现在 {dur:.2f}s），再短看着像画面闪了一下")
    if dur > cap + 1e-9:
        raise OpError(f"转场 {dur:.2f}s 放不下：{c['id']} 长 {span(c):.2f}s、"
                      f"{nxt['id']} 长 {span(nxt):.2f}s，最多 {cap:.2f}s"
                      f"（两边各让一半，不能让到片段都没了）")
    if dur > TRANS_MAX:
        raise OpError(f"转场最多 {TRANS_MAX}s，再长就不是转场是黑屏了")
    c["trans_out"] = {"type": kind, "dur": round(dur, 3)}
    notes.append(f"{c['id']} 和 {nxt['id']} 之间加了 {TRANS_TYPES[kind]} {dur:.2f}s"
                 f"（总长不变，旁白和字幕不用重配）")


def _remove_transition(clips: list[dict], op: dict, media: dict, notes: list[str]) -> None:
    i, c = _locate(clips, op.get("clip"))
    if not c.get("trans_out"):
        return
    c["trans_out"] = None


def _settle_transitions(clips: list[dict], notes: list[str]) -> None:
    """每次 op 之后统一收拾一遍「放不下的转场」。

    放在这里而不是塞进 trim：删段、换顺序同样会让转场落到过短的两段之间，
    一处漏了就要等出片时才炸（那时候用户已经以为是剪辑的问题了）。
    规则是确定的，所以重放日志的结果也确定——撤销之后转场会原样回来。
    """
    for i, c in enumerate(clips):
        t = c.get("trans_out")
        if not t:
            continue
        if i >= len(clips) - 1:
            c["trans_out"] = None
            notes.append(f"{c['id']} 后面没有画面了，接在它后面的转场已去掉")
            continue
        try:
            dur = float(t.get("dur") or 0)
        except (TypeError, ValueError):
            dur = 0.0
        if dur < TRANS_MIN - 1e-9 or dur > _trans_cap(c, clips[i + 1]) + 1e-9:
            c["trans_out"] = None
            notes.append(f"{c['id']} 变短了，和 {clips[i + 1]['id']} 之间的转场放不下，已去掉")


# ---------- 字幕轨的四个操作 ----------

def _set_gain(clips: list[dict], op: dict, media: dict, notes: list[str]) -> None:
    """调这一段自己的原声音量。画面不动，只动它那条音轨。

    `gain_db` 是相对量（0 = 原样）。上下限 -40…+24 与配乐的 `max_gain_db` 同口径：
    再低已经听不见，再高就是把底噪一起放大。
    """
    _, c = _locate(clips, op.get("clip"))
    g = _num(op, "gain_db", 0.0)
    if not -40.0 <= g <= 24.0:
        raise OpError(f"音量 {g:+.1f}dB 超出范围（-40…+24）")
    if abs(g) < 0.05:
        c.pop("gain_db", None)   # 回到 0 就删字段：导出的 edl 才与没动过一样
        notes.append(f"{c['id']} 原声音量复原")
        return
    c["gain_db"] = round(g, 2)
    notes.append(f"{c['id']} 原声 {g:+.1f}dB")


def _set_mute(clips: list[dict], op: dict, media: dict, notes: list[str]) -> None:
    """关掉或打开这一段的原声。只影响它自己，隔壁段照旧。"""
    _, c = _locate(clips, op.get("clip"))
    on = bool(op.get("mute", True))
    if on:
        c["mute"] = True
        notes.append(f"{c['id']} 原声已静音")
    else:
        c.pop("mute", None)
        notes.append(f"{c['id']} 原声已恢复")


# ---------- 音频轨 ----------
#
# 和视频轨是两套时间模型：视频轨首尾相接（删一段就自然合上），音频轨是**绝对时间**，
# 可以重叠、可以留空、可以只响三秒。所以这里的 op 名字都带 _audio 后缀，
# 不跟视频轨的 delete/move 混用——同一个名字在两条轨上语义完全不同，混了迟早出事。

def _next_audio_id(clips: list[dict]) -> str:
    n = 0
    for c in clips:
        m = re.fullmatch(r"m(\d+)", str(c.get("id") or ""))
        if m:
            n = max(n, int(m.group(1)))
    return f"m{n + 1}"


def _audio_media_dur(media: dict, c: dict, op: dict | None = None) -> float:
    """素材有多长。op 里带了就以它为准（素材库记录可能缺 dur），否则查 media 表。"""
    for src in ((op or {}).get("media_dur"), (media.get(c.get("media")) or {}).get("dur")):
        try:
            v = float(src or 0)
        except (TypeError, ValueError):
            v = 0.0
        if v > 0:
            return v
    return 0.0


def _add_audio(clips: list[dict], op: dict, media: dict, notes: list[str]) -> None:
    """往音频轨放一段。`start` 是落在轴上的第几秒，`in/out` 是从素材里取哪一段。

    和 `insert`（视频轨）最大的区别：**它不推挤任何东西**。音频轨没有"后面后移"
    这回事，想对齐就自己摆 start。
    """
    mid = str(op.get("media") or "").strip()
    src = str(op.get("path") or "").strip()
    if not mid and not src:
        raise OpError("add_audio 要带 media（素材库里的 id）或 path")
    dur_media = _audio_media_dur(media, {"media": mid}, op)
    a = _num(op, "in", 0.0)
    b = float(op["out"]) if op.get("out") is not None else dur_media
    if b <= 0:
        raise OpError("不知道这段音频有多长：op 里要带 out 或 media_dur")
    if a < -1e-9:
        raise OpError(f"入点不能是负的（{a:.2f}s）")
    if b <= a + 1e-9:
        raise OpError(f"出点 {b:.2f}s 得大于入点 {a:.2f}s")
    if dur_media > 0 and b > dur_media + 1e-6:
        raise OpError(f"取到 {b:.2f}s 超出素材长度 {dur_media:.2f}s")
    if b - a < AUDIO_MIN - 1e-9:
        raise OpError(f"这段只有 {b - a:.2f}s，至少要 {AUDIO_MIN}s")
    g = _num(op, "gain_db", 0.0)
    if not -40.0 <= g <= 24.0:
        raise OpError(f"音量 {g:+.1f}dB 超出范围（-40…+24）")
    start = _num(op, "start", 0.0)
    if start < -1e-9:
        raise OpError(f"起点不能是负的（{start:.2f}s）")
    item: dict = {"id": _next_audio_id(clips), "start": round(start, 3),
                  "in": round(a, 3), "out": round(b, 3), "gain_db": round(g, 2)}
    if mid:
        item["media"] = mid
    if src:
        item["src"] = src
    clips.append(item)
    notes.append(f"加了 {b - a:.2f}s 音频，{start:.2f}s 起")


def _delete_audio(clips: list[dict], op: dict, media: dict, notes: list[str]) -> None:
    """删一条音频块。音频轨允许删空——跟视频轨不同，没有画面就什么都没有了。"""
    i, _ = _locate(clips, op.get("clip"))
    clips.pop(i)


def _move_audio(clips: list[dict], op: dict, media: dict, notes: list[str]) -> None:
    """把音频块挪到另一个起点。长度不变，只改它在轴上的位置。"""
    _, c = _locate(clips, op.get("clip"))
    s = _num(op, "start")
    if s < -1e-9:
        raise OpError(f"起点不能是负的（{s:.2f}s）")
    c["start"] = round(s, 3)


def _trim_audio(clips: list[dict], op: dict, media: dict, notes: list[str]) -> None:
    """裁音频块取用的区间：拖左边改 in，拖右边改 out。**起点不动**——它和画面不同，
    改长度不该顺带把位置挪走。
    """
    _, c = _locate(clips, op.get("clip"))
    edge = str(op.get("edge") or "in")
    if edge not in ("in", "out"):
        raise OpError("trim_audio 的 edge 只能是 in 或 out")
    cur_in, cur_out = float(c.get("in") or 0.0), float(c["out"])
    if op.get("to") is not None:
        new = _num(op, "to")
    else:
        d = _num(op, "delta", 0.0)
        new = (cur_in + d) if edge == "in" else (cur_out - d)
    if edge == "in":
        if new < -1e-9:
            raise OpError(f"入点不能是负的（{new:.2f}s）")
        if new > cur_out - AUDIO_MIN + 1e-9:
            raise OpError(f"只剩 {cur_out - new:.2f}s，至少要 {AUDIO_MIN}s")
        c["in"] = round(new, 3)
    else:
        dur_media = _audio_media_dur(media, c)
        if dur_media > 0 and new > dur_media + 1e-6:
            raise OpError(f"出点不能到 {new:.2f}s（素材只有 {dur_media:.2f}s）")
        if new < cur_in + AUDIO_MIN - 1e-9:
            raise OpError(f"只剩 {new - cur_in:.2f}s，至少要 {AUDIO_MIN}s")
        c["out"] = round(new, 3)


def _set_audio_gain(clips: list[dict], op: dict, media: dict, notes: list[str]) -> None:
    """调这条音频块的音量。范围与段级原声同一口径。"""
    _, c = _locate(clips, op.get("clip"))
    g = _num(op, "gain_db", 0.0)
    if not -40.0 <= g <= 24.0:
        raise OpError(f"音量 {g:+.1f}dB 超出范围（-40…+24）")
    c["gain_db"] = round(g, 2)


def _sub_locate(cues: list[dict], cid) -> tuple[int, dict]:
    for i, c in enumerate(cues):
        if str(c.get("id")) == str(cid):
            return i, c
    raise OpError(f"找不到字幕 {cid}（可能已经被删了，刷新一下页面）")


def _next_sid(cues: list[dict]) -> str:
    n = 0
    for c in cues:
        m = re.fullmatch(r"s(\d+)", str(c.get("id") or ""))
        if m:
            n = max(n, int(m.group(1)))
    return f"s{n + 1}"


def _cue_text(op: dict) -> str:
    text = str(op.get("text") if op.get("text") is not None else "").strip()
    if not text:
        raise OpError("字幕不能是空的——想删掉这条请用「删除」")
    if len(text) > CUE_MAX:
        raise OpError(f"一条字幕最多 {CUE_MAX} 字（现在 {len(text)} 字），"
                      f"再长会烧到画面外；长句请切成两条")
    return re.sub(r"\s*\n\s*", " ", text)


def _check_cue(start: float, end: float, limit: float, cid: str = "") -> None:
    who = f"{cid} 的" if cid else "这条字幕的"
    if start < -1e-9:
        raise OpError("字幕不能从负数开始")
    if end - start < CUE_MIN - 1e-9:
        raise OpError(f"{who}时长只有 {max(0.0, end - start):.2f}s，"
                      f"至少 {CUE_MIN}s 才读得完")
    if limit and end > limit + 0.05:
        raise OpError(f"{who}结束点 {end:.2f}s 超过画面长度 {limit:.2f}s")


def _set_text(cues: list[dict], op: dict, media: dict, notes: list[str],
              limit: float = 0.0) -> None:
    _, c = _sub_locate(cues, op.get("clip"))
    c["text"] = _cue_text(op)


def _retime(cues: list[dict], op: dict, media: dict, notes: list[str],
            limit: float = 0.0) -> None:
    """改起止。两端可以一起给（一次改完不会出现「中间态超界」，校验只看结果）。"""
    _, c = _sub_locate(cues, op.get("clip"))
    start = _num(op, "start", c.get("start"))
    end = _num(op, "end", c.get("end"))
    _check_cue(start, end, limit, str(c.get("id")))
    c["start"], c["end"] = round(start, 3), round(end, 3)


def _add_cue(cues: list[dict], op: dict, media: dict, notes: list[str],
             limit: float = 0.0) -> None:
    start = _num(op, "start", 0.0)
    end = _num(op, "end", start + 1.0)
    text = _cue_text(op)
    _check_cue(start, end, limit)
    cues.append({"id": _next_sid(cues), "start": round(start, 3),
                 "end": round(end, 3), "text": text})
    # 按时间排好：时间线按顺序画，导出也按顺序写，乱序会让页面和成片对不上
    cues.sort(key=lambda x: (float(x.get("start") or 0), str(x.get("id"))))


def _delete_cue(cues: list[dict], op: dict, media: dict, notes: list[str],
                limit: float = 0.0) -> None:
    i, _ = _sub_locate(cues, op.get("clip"))
    cues.pop(i)


_VIDEO_OPS = {
    "trim": _trim, "split": _split, "delete": _delete, "move": _move,
    "insert": _insert,
    "add_transition": _set_transition, "remove_transition": _remove_transition,
    "set_gain": _set_gain, "set_mute": _set_mute,
}
_SUB_OPS = {
    "set_text": _set_text, "retime": _retime,
    "add_cue": _add_cue, "delete_cue": _delete_cue,
}
_AUDIO_OPS = {
    "add_audio": _add_audio, "delete_audio": _delete_audio,
    "move_audio": _move_audio, "trim_audio": _trim_audio,
    "set_gain": _set_audio_gain,
}
_OPS_BY_KIND = {"video": _VIDEO_OPS, "subtitle": _SUB_OPS, "audio": _AUDIO_OPS}

# 老的模块级名字：P2 的测试和调用方都按视频轨用，保留
_OPS = _VIDEO_OPS
OP_NAMES = tuple(_VIDEO_OPS)
SUB_OP_NAMES = tuple(_SUB_OPS)
AUDIO_OP_NAMES = tuple(_AUDIO_OPS)


# ---------- 执行 ----------

def apply_op(clips: list[dict], op: dict, media: dict | None = None,
             notes: list[str] | None = None, kind: str = "video",
             limit: float = 0.0) -> list[dict]:
    """跑一条 op，返回新的列表（原列表不动）。不合法抛 `OpError`。

    只吃「一条轨的 items」这一种输入：轨道级的事（哪条轨、能不能动）由调用方判断，
    这里只管时间算术。这样它能在没有磁盘、没有工程文件的地方被单独测。

    `kind="subtitle"` 时 items 是字幕条（start/end/text），`limit` 是画面总长——
    字幕不能挂到画面之外去，而这个数只有调用方知道。
    """
    if not isinstance(op, dict):
        raise OpError("op 得是个对象")
    kind = kind if kind in _OPS_BY_KIND else "video"
    table = _OPS_BY_KIND[kind]
    name = str(op.get("op") or "").strip()
    fn = table.get(name)
    if fn is None:
        names = {"video": OP_NAMES, "subtitle": SUB_OP_NAMES,
                 "audio": AUDIO_OP_NAMES}[kind]
        hint = "只有 " + "/".join(names)
        if kind == "subtitle" and name in _VIDEO_OPS:
            hint = "这是视频轨的操作，字幕轨上只能用 " + "/".join(SUB_OP_NAMES)
        elif kind == "video" and name in _SUB_OPS:
            hint = "这是字幕轨的操作，视频轨上只能用 " + "/".join(OP_NAMES)
        raise OpError(f"不认识的操作「{name}」——{hint}")
    out = copy.deepcopy(list(clips or []))
    if not out and kind == "video":
        raise OpError("视频轨是空的，没有可操作的片段")

    notes = notes if notes is not None else []
    # 字幕条没有 in/out（是 start/end），总长对它没意义，别拿 span() 去算
    before, n_before = (total(out), len(out)) if kind == "video" else (0.0, len(out))
    if kind == "subtitle":
        fn(out, op, media or {}, notes, limit)
    elif kind == "video":
        fn(out, op, media or {}, notes)
        _settle_transitions(out, notes)
    else:                                   # audio：没有首尾相接，也就没有转场要收拾
        fn(out, op, media or {}, notes)
    after, n_after = (total(out), len(out)) if kind == "video" else (0.0, len(out))

    if kind == "video":
        if abs(after - before) > SILENT_EPS and name == "insert":
            # insert 的位移由 apply_ops 在字幕轨上补（见 _shift_subs），这里只说清旁白
            notes.append(f"片子变长 {after - before:.2f}s；旁白是整条录音不会跟着后移，"
                         f"插入点之后的声画会错开这么长——出片前听一遍")
        elif abs(after - before) > SILENT_EPS:
            notes.append(f"视频总长 {before:.2f}s → {after:.2f}s；字幕和旁白还按老时间摆"
                         f"（要一起挪就改字幕轨的时间），出片前看一眼")
        elif n_before == n_after and name == "move":
            notes.append("顺序换了，字幕和旁白还按老时间摆——要么一起调，要么重新生成字幕")
    return out


def replay(base_clips: list[dict], ops: list[dict], media: dict | None = None,
           notes: list[str] | None = None, kind: str = "video",
           limit: float = 0.0) -> list[dict]:
    """从基底重放一串 op。撤销/重做都走这里——日志是唯一真相，不做"反向操作"。"""
    cur = copy.deepcopy(list(base_clips or []))
    for op in ops or []:
        cur = apply_op(cur, op, media, notes, kind, limit)
    return cur


def _hist(proj: dict, kind: str) -> dict | None:
    h = proj.get(HIST_KEY.get(kind, "history"))
    return h if isinstance(h, dict) else None


def _items(proj: dict, kind: str) -> list[dict]:
    """一种轨上的 items：视频轨是 clips，字幕轨是 cues。返回本体，调用方要改先深拷贝。"""
    if kind == "subtitle":
        t = _track(proj, "subtitle")
        if t is None:
            raise OpError("这个作业没有字幕轨——先把片子出一次，有了 final.srt 才谈得上改字幕")
        return t.get("clips") or []
    if kind == "audio":
        # 音频轨可能还不存在（第一次加音频）。返回空表，apply_ops 会现场补一条，
        # 不像字幕那样要求「先出一次片」——加音轨没有前置条件。
        t = _track(proj, "audio")
        return (t.get("clips") or []) if t else []
    return video_clips(proj)


def _track(proj: dict, kind: str) -> dict | None:
    for t in proj.get("tracks") or []:
        if t.get("type") == kind:
            return t
    return None


def _limit(proj: dict) -> float:
    """画面总长：字幕不能挂到它之外。"""
    return total(video_clips(proj))


def _learn_media(media: dict, op: dict) -> None:
    """insert 带的新素材：登记进 media 表，clip 的 `media` 字段才有东西可查。

    只有 op 里同时给了 id 和 path 才登记；只有 id 说明这段素材本来就在表里，
    交给 `_insert` 自己校验，不在这儿瞎补一条空的。
    """
    if not isinstance(op, dict) or op.get("op") != "insert":
        return
    mid = str(op.get("media") or "").strip()
    path = str(op.get("path") or "").strip()
    if not mid or not path:
        return
    try:
        dur = round(float(op.get("media_dur") or 0.0), 3)
    except (TypeError, ValueError):
        dur = 0.0
    media[mid] = {"path": path, "dur": dur}


def _shift_subs(proj: dict, inserts: list[tuple[float, float]]) -> tuple[dict, list[str]]:
    """插入画面之后，把插入点之后的字幕按同样的位移往后挪。

    为什么必须做：字幕是烧在画面上的字，画面后移而字不跟着走，等于每句话都配错画面。
    旁白补不了（voiceover.mp3 是整条录音，见模块头第 1 条），字幕能补就先补上。

    位移走 `apply_ops(..., "subtitle")` 而不是直接改 clips：这样它落进字幕轨自己的
    撤销栈，两本账依然各自独立——视频轨撤一步画面回来，字幕轨撤一步文字回来。
    """
    cues = (_track(proj, "subtitle") or {}).get("clips") or []
    if not cues:
        return proj, []
    limit = total(video_clips(proj))       # 插入之后的画面总长
    moves, skipped = [], 0
    for c in cues:
        d = sum(delta for at, delta in inserts
                if float(c.get("start") or 0.0) >= at - 1e-6)
        if abs(d) <= SILENT_EPS:
            continue
        end = float(c.get("end") or 0.0) + d
        # 挪过去会掉到画面外的，宁可不挪：老作业的字幕本来就常常比画面长
        # （final.srt 是成片轴，减掉封面偏移后仍可能多出几句），
        # 不能因为这几条就让整次插入作废。
        if end > limit + 1e-6:
            skipped += 1
            continue
        moves.append({"op": "retime", "clip": c["id"],
                      "start": round(float(c["start"]) + d, 3),
                      "end": round(end, 3)})
    notes = []
    if skipped:
        notes.append(f"{skipped} 条字幕挪过去会超出画面，没跟着挪")
    if not moves:
        return proj, notes
    out, _ = apply_ops(proj, moves, "subtitle")
    notes.insert(0, f"{len(moves)} 条字幕跟着后移了"
                    f"（字幕轨是另一本账，按字幕轨的「撤」能退回去）")
    return out, notes


def apply_ops(proj: dict, ops: list[dict], kind: str = "video") -> tuple[dict, list[str]]:
    """在工程上应用一批 op，返回（新工程, 提醒）。

    **要么全成要么全不成**：第 3 条不合法就整批不落盘，前两条也不留——否则用户会得到
    一个自己没打算要的中间状态，还看不出是哪一步坏的。

    返回的工程带 `history`（基底 + 日志 + 游标），撤销就靠它；`tracks` 已经按日志重算过，
    所以落盘的文件肉眼可读，不用先重放才知道现在长什么样。
    """
    if not isinstance(ops, list) or not ops:
        raise OpError("op 是空的")
    kind = kind if kind in _OPS_BY_KIND else "video"
    from_tracks = _items(proj, kind)
    h = _hist(proj, kind)
    if h and isinstance(h.get("base_clips"), list):
        base = copy.deepcopy(h["base_clips"])
        keep = list(h.get("ops") or [])[: int(h.get("cursor") or 0)]
    else:
        base = copy.deepcopy(from_tracks)
        keep = []

    media = dict(proj.get("media") or {})
    # 日志里那些 insert 自带素材路径：重放前先补进 media 表，否则
    # 「同一个工程里再插入一次」会因为查不到素材而整批作废
    for op in keep:
        _learn_media(media, op)
    limit = _limit(proj) if kind == "subtitle" else 0.0
    notes: list[str] = []
    cur = replay(base, keep, media, None, kind, limit)   # 撤销过的话，从基底重放到游标处
    inserts: list[tuple[float, float]] = []
    for op in ops:
        _learn_media(media, op)
        t0 = total(cur) if kind == "video" else 0.0
        cur = apply_op(cur, op, media, notes, kind, limit)   # 抛 OpError 就整批作废
        if kind == "video" and isinstance(op, dict) and op.get("op") == "insert":
            grew = total(cur) - t0
            if abs(grew) > SILENT_EPS:
                inserts.append((float(op.get("at") or 0.0), grew))
        keep.append(op)

    out = copy.deepcopy(proj)
    out["media"] = media
    out[HIST_KEY[kind]] = {"base_clips": base, "ops": keep, "cursor": len(keep)}
    t = _track(out, kind)
    if t is None:                       # 这条轨第一次被改：现场补一条
        t = {"id": {"subtitle": "t1", "audio": "a2"}.get(kind, "v1"),
             "type": kind, "readonly": False, "clips": []}
        out.setdefault("tracks", []).append(t)
    t["clips"] = copy.deepcopy(cur)
    t["readonly"] = False               # 改过的轨就不再是只读快照了
    if len(inserts) == 1:
        out, mv = _shift_subs(out, inserts)
        notes.extend(mv)
    elif inserts:
        # 一批里插好几段，每段的 at 都基于「插之前」的坐标，硬算会错位。宁可不挪
        notes.append("一批里插了多段素材：字幕没有跟着挪，出片前要手动对齐")
    # 同一句提醒只留一条：连着裁三刀，字幕的事儿说一遍就够了
    seen, uniq = set(), []
    for n in notes:
        if n not in seen:
            seen.add(n)
            uniq.append(n)
    return out, uniq


def undo(proj: dict, kind: str = "video") -> tuple[dict, list[str]]:
    """撤一步。撤到底（游标 0）时把 tracks 恢复成基底——此时导出必须与原始 edl 相等。"""
    h = _hist(proj, kind)
    if h is None or int(h.get("cursor") or 0) <= 0:
        raise OpError("没有可撤销的操作了")
    return _seek(proj, int(h["cursor"]) - 1, kind)


def redo(proj: dict, kind: str = "video") -> tuple[dict, list[str]]:
    """重做一步。新操作会把 redo 分支截断（apply_ops 里做的）。"""
    h = _hist(proj, kind)
    if not isinstance(h, dict) or int(h.get("cursor") or 0) >= len(h.get("ops") or []):
        raise OpError("没有可重做的操作了")
    return _seek(proj, int(h["cursor"]) + 1, kind)


def _seek(proj: dict, cursor: int, kind: str = "video") -> tuple[dict, list[str]]:
    key = HIST_KEY.get(kind, "history")
    h = proj[key]
    ops = list(h.get("ops") or [])
    cursor = max(0, min(cursor, len(ops)))
    out = copy.deepcopy(proj)
    out[key] = {"base_clips": copy.deepcopy(h["base_clips"]),
                "ops": ops, "cursor": cursor}
    # 同 check_consistency：重放历史不校验画面边界，理由写在那儿
    items = replay(h["base_clips"], ops[:cursor], proj.get("media") or {},
                   None, kind, 0.0)
    t = _track(out, kind)
    if t is not None:
        t["clips"] = items
    return out, []


# ---------- 读工程里那几条 ----------

def _video_track(proj: dict) -> dict:
    for t in proj.get("tracks") or []:
        if t.get("type") == "video":
            return t
    raise OpError("工程里没有视频轨")


def video_clips(proj: dict) -> list[dict]:
    """工程里视频轨那串 clips。返回的是**本体**不是副本（调用方要改请先深拷贝工程）。"""
    return _video_track(proj).get("clips") or []


_video_clips = video_clips   # 模块内还叫老名字，顺手；外面请用 video_clips


def history_brief(proj: dict, kind: str = "video") -> dict:
    """给界面用：能不能撤、能不能重做、撤了会撤掉什么。"""
    h = _hist(proj, kind)
    if not isinstance(h, dict):
        return {"depth": 0, "cursor": 0, "can_undo": False, "can_redo": False,
                "undo_label": "", "redo_label": "", "labels": []}
    ops = list(h.get("ops") or [])
    cur = int(h.get("cursor") or 0)
    labels = [describe(op) for op in ops]
    return {
        "depth": len(ops), "cursor": cur,
        "can_undo": cur > 0, "can_redo": cur < len(ops),
        "undo_label": labels[cur - 1] if cur > 0 else "",
        "redo_label": labels[cur] if cur < len(ops) else "",
        "labels": labels,
    }


def describe(op: dict) -> str:
    """一条 op 的人话摘要，给撤销按钮的 tooltip 和日志用。"""
    name = str((op or {}).get("op") or "")
    cid = (op or {}).get("clip") or ""
    if name == "trim":
        if op.get("to") is not None:
            return f"把 {cid} 的{'入点' if op.get('edge', 'in') == 'in' else '出点'}挪到 {float(op['to']):.2f}s"
        d = float(op.get("delta") or 0)
        edge = "前" if op.get("edge", "in") == "in" else "后"
        return f"剪掉 {cid} {edge} {abs(d):.2f}s" if d >= 0 else f"把 {cid} {edge} {abs(d):.2f}s 要回来"
    if name == "split":
        return f"在 {float(op.get('at') or 0):.2f}s 切开 {cid}"
    if name == "delete":
        return f"删掉 {cid}"
    if name == "move":
        return f"把 {cid} 挪到第 {int(op.get('to_index') or 0) + 1} 段"
    if name == "add_transition":
        t = TRANS_TYPES.get(str(op.get("type") or "black"), "转场")
        return f"{cid} 后加 {t} {float(op.get('dur') or 0.4):.2f}s"
    if name == "remove_transition":
        return f"去掉 {cid} 后的转场"
    if name == "set_text":
        s = str(op.get("text") or "")
        return f"改字幕「{s[:8]}{'…' if len(s) > 8 else ''}」"
    if name == "retime":
        return f"把 {cid} 挪到 {float(op.get('start') or 0):.2f}–{float(op.get('end') or 0):.2f}s"
    if name == "add_cue":
        return f"加一条字幕「{str(op.get('text') or '')[:8]}」"
    if name == "delete_cue":
        return f"删掉字幕 {cid}"
    return name or "（空操作）"


def check_consistency(proj: dict, kind: str = "video") -> list[str]:
    """落盘前自检：tracks 必须等于「基底重放日志」。不等就说明有人手改过文件。

    返回差异描述（空列表 = 一致）。不一致时**不覆盖**，让调用方决定是丢弃历史还是
    按日志重算——两种都会丢东西，所以必须由人看着办。
    """
    h = _hist(proj, kind)
    if not isinstance(h, dict) or not isinstance(h.get("base_clips"), list):
        return []
    # 重放历史不传 limit：这条 retime 在**当时**是合法的，画面后来变短（比如把插入的
    # 那段撤掉）不该让它变成历史里的非法操作——那会把整个时间线读不出来。
    # 画面边界只在真正改字幕时校验（apply_ops 那条路）。
    want = replay(h["base_clips"], list(h.get("ops") or [])[: int(h.get("cursor") or 0)],
                  proj.get("media") or {}, None, kind, 0.0)
    got = _items(proj, kind)
    if len(want) != len(got):
        return [f"条数 日志 {len(want)} / 文件 {len(got)}"]
    bad: list[str] = []
    for i, (a, b) in enumerate(zip(want, got), 1):
        if str(a.get("id")) != str(b.get("id")):
            bad.append(f"第 {i} 条 id：日志 {a.get('id')} / 文件 {b.get('id')}")
            continue
        if kind == "subtitle":
            if str(a.get("text")) != str(b.get("text")):
                bad.append(f"{a.get('id')} 文字：日志「{str(a.get('text'))[:10]}」/ "
                           f"文件「{str(b.get('text'))[:10]}」")
            for k in ("start", "end"):
                try:
                    d = float(a.get(k) or 0) - float(b.get(k) or 0)
                except (TypeError, ValueError):
                    bad.append(f"{a.get('id')} 的 {k} 不是数字")
                    continue
                if abs(d) > 1e-6:
                    bad.append(f"{a.get('id')} {k}：日志 {a.get(k)} / 文件 {b.get(k)}")
            continue
        if kind == "audio":
            # 音频块靠 start 定位、靠 gain_db 定音量，这两项不比对就等于没查
            for k in ("start", "in", "out", "gain_db"):
                try:
                    d = float(a.get(k) or 0) - float(b.get(k) or 0)
                except (TypeError, ValueError):
                    bad.append(f"{a.get('id')} 的 {k} 不是数字")
                    continue
                if abs(d) > 1e-6:
                    bad.append(f"{a.get('id')} {k}：日志 {a.get(k)} / 文件 {b.get(k)}")
            continue
        for k in ("in", "out", "speed"):
            try:
                d = float(a.get(k) or 0) - float(b.get(k) or 0)
            except (TypeError, ValueError):
                bad.append(f"{a.get('id')} 的 {k} 不是数字")
                continue
            if abs(d) > 1e-6:
                bad.append(f"{a.get('id')} {k}：日志 {a.get(k)} / 文件 {b.get(k)}")
        # 转场是 dict，不比对的话手改一个 dur 也能糊过去，而它直接影响出片
        if (a.get("trans_out") or None) != (b.get("trans_out") or None):
            bad.append(f"{a.get('id')} 的转场：日志 {a.get('trans_out')} / 文件 {b.get('trans_out')}")
    return bad[:6]


# ---------- 命令行：一个内置小剧本，改逻辑后先跑它 ----------

def _demo() -> None:
    media = {"m1": {"path": "x.mp4", "dur": 18.42}}
    base = [
        {"id": "c1", "media": "m1", "in": 0.0, "out": 4.32, "speed": 1.0},
        {"id": "c2", "media": "m1", "in": 6.185, "out": 11.9, "speed": 1.0},
        {"id": "c3", "media": "m1", "in": 13.04, "out": 18.42, "speed": 1.0},
    ]
    proj = {"media": media, "tracks": [{"id": "v1", "type": "video", "clips": base}]}
    print(f"起手 {len(base)} 段 / {total(base):.3f}s")

    proj, notes = apply_ops(proj, [{"op": "trim", "clip": "c1", "edge": "in", "delta": 1.0}])
    print(f"剪 c1 前 1s → {total(_video_clips(proj)):.3f}s  {describe(proj['history']['ops'][-1])}")
    proj, _ = apply_ops(proj, [{"op": "split", "clip": "c2", "at": 6.0}])
    print(f"在轴上 6.0s 切一刀 → {[x['id'] for x in _video_clips(proj)]}")
    proj, _ = apply_ops(proj, [{"op": "delete", "clip": "c3"}])
    print(f"删 c3 → {[x['id'] for x in _video_clips(proj)]} / {total(_video_clips(proj)):.3f}s")
    proj, _ = apply_ops(proj, [{"op": "move", "clip": "c4", "to_index": 0}])
    print(f"c4 挪到最前 → {[x['id'] for x in _video_clips(proj)]}")

    proj, n = apply_ops(proj, [{"op": "add_transition", "clip": "c4", "type": "black", "dur": 0.4}])
    print(f"c4 后加黑场 0.4s → {proj['tracks'][0]['clips'][0].get('trans_out')} {n}")
    try:
        apply_ops(proj, [{"op": "add_transition", "clip": "c1", "type": "black", "dur": 9}])
    except OpError as e:
        print("转场太长被拒：", e)

    # 字幕轨：另起一个撤销栈，改字幕不会把剪好的片段撤回去
    subs = {"id": "t1", "type": "subtitle", "readonly": False, "clips": [
        {"id": "s1", "start": 0.5, "end": 2.0, "text": "第一句"},
        {"id": "s2", "start": 2.2, "end": 4.0, "text": "第二句"}]}
    proj["tracks"].append(subs)
    proj, _ = apply_ops(proj, [{"op": "set_text", "clip": "s1", "text": "改过的第一句"}],
                        kind="subtitle")
    proj, _ = apply_ops(proj, [{"op": "add_cue", "start": 4.5, "end": 6.0, "text": "新加一句"}],
                        kind="subtitle")
    print(f"字幕 → {[(c['id'], c['start'], c['text']) for c in proj['tracks'][1]['clips']]}")
    print("视频撤销栈深度", history_brief(proj)["depth"],
          "/ 字幕撤销栈深度", history_brief(proj, "subtitle")["depth"])
    proj, _ = undo(proj, "subtitle")
    print(f"撤字幕一步 → {[c['id'] for c in proj['tracks'][1]['clips']]}"
          f"（视频 {len(_video_clips(proj))} 段没动）")
    try:
        apply_ops(proj, [{"op": "set_text", "clip": "s1", "text": ""}], kind="subtitle")
    except OpError as e:
        print("空字幕被拒：", e)

    for i in range(len(proj["history"]["ops"])):
        proj, _ = undo(proj)
        print(f"撤销 {i + 1} 次 → {[x['id'] for x in _video_clips(proj)]} / "
              f"{total(_video_clips(proj)):.3f}s  can_undo={history_brief(proj)['can_undo']}")
    same = [{"id": f"c{i+1}", "media": "m1", "in": s["start"], "out": s["end"], "speed": 1.0}
            for i, s in enumerate([{"start": 0.0, "end": 4.32},
                                   {"start": 6.185, "end": 11.9},
                                   {"start": 13.04, "end": 18.42}])]
    print("撤到底 == 原始：", _video_clips(proj) == same)

    try:
        apply_ops(proj, [{"op": "trim", "clip": "c1", "edge": "in", "delta": 9}])
    except OpError as e:
        print("越界被拒：", e)
    try:
        apply_ops(proj, [{"op": "delete", "clip": "c1"},
                         {"op": "delete", "clip": "c2"},
                         {"op": "delete", "clip": "c3"}])
    except OpError as e:
        print("删到空被拒：", e, "（前三步都不落盘：",
              len(_video_clips(proj)), "段）")


if __name__ == "__main__":
    if "--demo" in sys.argv or len(sys.argv) == 1:
        _demo()
    else:
        print(__doc__)
        raise SystemExit(2)
    _ = Path  # 保持 import 有意义（命令行里可能被 pyflakes 挑）
