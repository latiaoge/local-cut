"""工程文件（project.json）：edl.json 的编辑态视图。

改造计划 §2 定的分工是「编辑发生在 project.json，出片仍然只认 edl.json」，
所以「没把老功能改坏」不靠小心，靠这条机械契约：

    edl.json  →  edl_to_project()  →  project_to_edl()  →  edl.json'
                                                    必须逐字段相等

对任何**没被编辑过**的老作业，上面这条必须成立（计划 §0.2 的第一道关）。
过不了，后面的时间线、手动剪辑、AI 对话全部不做。

P0 的边界，写在这里免得下一轮忘了：
- 没有 op 执行器、没有 undo、没有 UI，也**没有任何现有文件来调它**——现有链路一行未改。
- 声音轨 / 字幕轨是**只读快照**（`readonly: true`），数据分别来自 voiceover.json 和
  final.srt。P0 只负责读出来给时间线画，导回时**不**写这两个文件。真要能改字幕，
  得先有 subtitle.py 的反向写回，那是 P3 的事。
P3 之后补上的两部分：
- 字幕轨可以改了（`subs.json`）。改过的字幕存在 subs.json（**剪辑轴**时间），render
  见到它就不再从旁白推字幕；没改过就什么都不写，仍是 `final.srt` 的只读快照。
- 转场写在 clip 的 `trans_out` 上，导出成 `segments[i].trans`。只做**不吃时长**的
  黑场/白场：吃过时长的叠化会让旁白和字幕整体对不上，那要先能重算配音。
- bgm 仍不在工程里：它由 config.json 的 music 决定，render 时现算。

命令：
    python helpers/project.py --roundtrip <作业目录> [更多目录...]   # 只读自检（默认）
    python helpers/project.py --write <作业目录>                     # 落一份 project.json
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import config  # noqa: E402  补时间线要探原片时长，得知道 ffprobe 在哪
import ops  # noqa: E402   P2 的原子操作（撤销栈就在它那里）
import subtitle  # noqa: E402  读回 final.srt

PROJECT_FILE = "project.json"
EDL_FILE = "edl.json"
# 用户改过的字幕。**剪辑轴**时间（0 = 第一个画面，不含封面片头那 1.2s），
# 与 render 烧字幕用的坐标一致。有这个文件，render 就优先用它。
SUBS_FILE = "subs.json"
VERSION = 1

# 转换器生成的素材 id。改这里等于改工程文件格式，老工程的引用会失效——别随手改。
MEDIA_VIDEO = "m1"
MEDIA_VOICE = "ma1"

# 差异最多列这么多行，再多就看不出重点了
DIFF_LIMIT = 8


# ---------- 读写 ----------

def project_path(edit: Path) -> Path:
    return Path(edit) / PROJECT_FILE


def edl_path(edit: Path) -> Path:
    return Path(edit) / EDL_FILE


def _read_json(p: Path) -> dict | None:
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


# ---------- edl → 工程 ----------

def _voice_track(edit: Path) -> tuple[dict | None, dict]:
    """声音轨：只取时间，稿子和语速留在 voiceover.json 里当唯一真相。"""
    vo = _read_json(Path(edit) / "voiceover.json") or {}
    dur = float(vo.get("duration") or 0.0)
    if not dur:
        return None, {}
    track = {"id": "a1", "type": "voice", "readonly": True, "clips": [
        {"id": "a1c", "media": MEDIA_VOICE, "in": 0.0, "out": dur, "offset": 0.0}]}
    return track, {MEDIA_VOICE: {"path": "voiceover.mp3", "dur": dur}}


def _subs_track(edit: Path) -> dict | None:
    """字幕轨：用户改过就读 subs.json（可写），否则从 final.srt 读一份只读快照。

    两个源的时间基准不一样，这一点必须在这里抹平：
      · `subs.json` 是**剪辑轴**（render 烧字幕用的坐标，0 = 第一个画面）；
      · `final.srt` 是**成片轴**——cover.py 贴封面时把它整体后移了 `head_seconds`。
    不减去这个偏移，真实作业上的字幕块会整体右移 1.2s，看着像「字幕都晚了一句」。
    """
    p = Path(edit) / SUBS_FILE
    edited = p.exists()
    if not edited:
        p = Path(edit) / "final.srt"
    if not p.exists():
        return None
    try:
        cues = subtitle.read_srt(p)
    except OSError:
        return None
    if not cues:
        return None
    head = 0.0 if edited else _subs_head_offset(edit)
    clips = []
    for i, c in enumerate(cues, 1):
        start = max(0.0, c["start"] - head)
        end = max(start + 0.05, c["end"] - head)
        clips.append({"id": f"s{i}", "text": c["text"].replace(r"\N", " "),
                      "start": round(start, 3), "end": round(end, 3)})
    return {"id": "t1", "type": "subtitle", "readonly": not edited, "clips": clips}


def _canvas(edit: Path) -> dict | None:
    """画幅从体检报告里捡：有 final.report.json 就有准确值，没有就留空由 P1 用 ffprobe 补。"""
    rep = _read_json(Path(edit) / "final.report.json") or {}
    for chk in rep.get("checks") or []:
        if chk.get("key") != "canvas":
            continue
        s = f"{chk.get('value') or ''} {chk.get('detail') or ''}"
        m = re.search(r"(\d{2,5})x(\d{2,5})\D+?(\d+(?:\.\d+)?)\s*fps", s)
        if m:
            fps = float(m.group(3))
            return {"w": int(m.group(1)), "h": int(m.group(2)),
                    "fps": int(fps) if fps == int(fps) else fps}
    return None


def edl_to_project(edl: dict, edit: Path | None = None) -> dict:
    """edl → 工程。segments 变成视频轨的 clip，其余字段原样进 _extra（不认识的字段也不丢）。

    `edit` 只用来补声音轨/字幕轨/画幅这些「edl 里没有、但磁盘上有」的东西；
    传 None 就是纯转换（测试与工具用得上）。
    """
    edit = Path(edit) if edit is not None else None
    source = str(edl.get("source") or "")
    total = float(edl.get("duration") or 0.0)
    segs = edl.get("segments") or []

    media: dict[str, dict] = {}
    vclips: list[dict] = []
    if source or segs:
        media[MEDIA_VIDEO] = {"path": source, "dur": total}
        for i, seg in enumerate(segs, 1):
            clip = {
                "id": f"c{i}", "media": MEDIA_VIDEO,
                "in": float(seg["start"]), "out": float(seg["end"]),
                "speed": 1.0, "gain_db": 0,
                "fade_in": 0.0, "fade_out": 0.0,
                "trans_in": None, "trans_out": None, "fx": [],
            }
            # 一段来自另一个文件（打散重组）：extract() 认 `source`，导回时不能丢
            if seg.get("source"):
                clip["src"] = str(seg["source"])
            if isinstance(seg.get("trans"), dict):
                clip["trans_out"] = {"type": str(seg["trans"].get("type") or "black"),
                                     "dur": float(seg["trans"].get("dur") or 0.0)}
            vclips.append(clip)

    tracks: list[dict] = [{"id": "v1", "type": "video", "clips": vclips}]
    if edit is not None:
        vt, vmedia = _voice_track(edit)
        if vt:
            tracks.append(vt)
            media.update(vmedia)
        st = _subs_track(edit)
        if st:
            tracks.append(st)

    proj = {
        "version": VERSION,
        "name": edit.name if edit is not None else "",
        "canvas": _canvas(edit) if edit is not None else None,
        "media": media,
        "tracks": tracks,
        # 关键：edl 里那些「不是时间线」的字段（removed/gaps/topic/llm，以及将来别人
        # 加的未知字段）全部原样留着。宁可带个没用的字段，也不吃掉别人写的东西。
        "_extra": {"edl": {k: v for k, v in edl.items()
                           if k not in ("source", "duration", "segments")}},
    }
    return proj


# ---------- 工程 → edl ----------

def _track(proj: dict, kind: str) -> dict | None:
    for t in proj.get("tracks") or []:
        if t.get("type") == kind:
            return t
    return None


def project_to_edl(proj: dict) -> dict:
    """工程 → edl。只认视频轨的 in/out；声音轨和字幕轨不进 edl（render 也不读）。"""
    base = dict((proj.get("_extra") or {}).get("edl") or {})
    media = proj.get("media") or {}
    clips = (_track(proj, "video") or {}).get("clips") or []

    mid = clips[0].get("media") if clips else MEDIA_VIDEO
    m = media.get(mid) or {}

    # 不做 round()：老 edl 里的 start/end 是 whisper 给的原始浮点，取整就再也对不回去了。
    # 真要做「按帧对齐」是 P2 执行器的责任，不该藏在导出里。
    segs: list[dict] = []
    for c in clips:
        seg: dict = {"start": float(c["in"]), "end": float(c["out"])}
        if c.get("src"):
            seg["source"] = str(c["src"])
        # 段级音量和静音：render 的 extract() 会读这两个字段。只在真有时才写，
        # 这样没动过音量的工程导出的 edl 与改造前逐字节相同。
        g = float(c.get("gain_db") or 0)
        if abs(g) >= 0.05:
            seg["gain_db"] = round(g, 2)
        if c.get("mute"):
            seg["mute"] = True
        t = c.get("trans_out")
        if isinstance(t, dict) and t.get("type") and float(t.get("dur") or 0) > 0:
            seg["trans"] = {"type": str(t["type"]), "dur": round(float(t["dur"]), 3)}
        segs.append(seg)

    out: dict = {}
    src = str(m.get("path") or "")
    if src:
        out["source"] = src
    if m:
        out["duration"] = float(m.get("dur") or 0.0)
    if m or segs:
        out["segments"] = segs
    for k, v in base.items():
        out[k] = v

    # 音频轨：绝对时间，原样交给 render 的 mix_ext。没有就**不写这个键**——
    # 没加过音频的工程导出的 edl 才与改造前逐字节相同。
    atracks: list[dict] = []
    for c in (_track(proj, "audio") or {}).get("clips") or []:
        p = str(c.get("src") or ((media.get(c.get("media")) or {}).get("path") or ""))
        try:
            a, b = float(c.get("in") or 0.0), float(c.get("out") or 0.0)
        except (TypeError, ValueError):
            continue
        if not p or b - a <= 0:
            continue          # 素材丢了或长度非法：跳过，别让渲染跑到一半才炸
        atracks.append({"path": p, "start": round(float(c.get("start") or 0.0), 3),
                        "in": round(a, 3), "out": round(b, 3),
                        "gain_db": round(float(c.get("gain_db") or 0.0), 2)})
    if atracks:
        out["audio_tracks"] = atracks
    else:
        out.pop("audio_tracks", None)
    return out


def load_project(edit: Path) -> dict:
    """读工程：有 project.json 就用它；没有就从 edl.json 现转一个。

    project.json 存在但读不动时**报错，不偷偷从 edl 重建**——那会把手动编辑过的内容
    无声地丢掉，比直接失败糟糕得多。
    """
    p = project_path(edit)
    if p.exists():
        proj = _read_json(p)
        if proj is None:
            raise ValueError(f"{p} 读不出来（不是合法 JSON），修好或删掉它再试")
        return proj
    edl = _read_json(edl_path(edit))
    if edl is None:
        raise FileNotFoundError(f"{edit} 里既没有 {PROJECT_FILE} 也没有 {EDL_FILE}")
    return edl_to_project(edl, edit)


# ---------- 切片作业补时间线 ----------

def _job_source(edit: Path) -> Path | None:
    """作业自己记下的原片。切片作业不产 edl，只有 `.work/render_opts.json` 里记着它。"""
    opts = _read_json(Path(edit) / ".work" / "render_opts.json") or {}
    for v in opts.get("videos") or []:
        p = Path(str(v))
        if p.is_file():
            return p
    return None


def _probe_duration(path: Path) -> float:
    r = subprocess.run([config.load()["ffprobe"], "-v", "error",
                        "-show_entries", "format=duration", "-of", "csv=p=0",
                        str(path.resolve())],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def ensure_edl(edit: Path) -> dict | None:
    """没有 edl/project 时，用作业记的原片补一份「整条原片」的时间线。

    切片作业（`mode=slice`）只出几条切片、不写 edl.json，于是点「时间线剪辑」会
    撞上「不是作业目录」。可是原片路径明明记在 `.work/render_opts.json` 里——
    拿它建一条 0~全长的段，人就能重新剪这条原片了。

    补出来的 edl 带 `bootstrapped` 标记，界面会说明「时间线用的是原片整条」，
    免得把整条原片当成某条切片去剪。返回 None 表示补不了（没有原片记录或探不出时长）。
    """
    edit = Path(edit)
    if edl_path(edit).exists() or project_path(edit).exists():
        return None
    src = _job_source(edit)
    if not src:
        return None
    dur = _probe_duration(src)
    if dur <= 0:
        return None
    edl = {"source": str(src), "duration": round(dur, 3),
           "segments": [{"start": 0.0, "end": round(dur, 3)}],
           "bootstrapped": "slice-source"}
    edl_path(edit).write_text(json.dumps(edl, ensure_ascii=False, indent=1),
                              encoding="utf-8")
    return edl


def fit_edl(edit: Path, seconds: float) -> dict | None:
    """从尾巴往前把时间线收到 `seconds` 秒：旁白说完了就收画面。

    为什么要有这一步：手写稿常常比画面短（这次 136 字 / 23.4s 配 40.8s 画面），
    后半截没有声音、画面也不动，看着像卡住。配音是主线、画面是配的，所以默认让画面
    跟着声音结束，而不是反过来把配音拖长（语速拖到 -12% 已经是听感下限）。

    只在「plan 直接产出、没进过编辑器」的作业上做：`project.json` 存在说明人已经
    剪过这条时间线，动它就是拿机器的手改人的东西。返回 {"was","now","cut"}；
    没动（已经够短 / 被编辑过 / 没 edl）返回 None。
    """
    edit = Path(edit)
    if project_path(edit).exists():
        return None
    edl = _read_json(edl_path(edit))
    if not edl:
        return None
    segs = edl.get("segments")
    if not isinstance(segs, list) or not segs:
        return None
    try:
        total = sum(float(s["end"]) - float(s["start"]) for s in segs)
    except (KeyError, TypeError, ValueError):
        return None
    # 用户点名「这段别剪」（用户在主题里写了「保留前面10秒」）时，收画面不能把它切掉：
    # 尾部窗口在最后面，从尾巴往前收必然先砍到它，那就干脆不收；
    # 只保了开头，就把底线抬到那个点，收得再短也不碰前 10 秒。
    keep: list[tuple[float, float]] = []
    raw_keep = edl.get("keep")
    if isinstance(raw_keep, list):
        for k in raw_keep:
            try:
                keep.append((float(k["start"]), float(k["end"])))
            except (KeyError, TypeError, ValueError):
                continue
    if any(a > 1e-3 for a, _ in keep):
        return None
    if keep:
        seconds = max(float(seconds), max(b for _, b in keep))
    if seconds <= 0 or seconds >= total - 0.5:
        return None

    kept: list[dict] = []
    left = float(seconds)
    for s in segs:
        if left <= 0:
            break
        a, b = float(s["start"]), float(s["end"])
        take = min(b - a, left)
        left -= take
        # 砍出来不足 0.25s 的段等于没有画面，直接不要（宁可短一点）
        if take >= 0.25:
            kept.append({"start": round(a, 3), "end": round(a + take, 3)})
    if not kept:
        return None

    was = round(total, 3)
    now = round(sum(k["end"] - k["start"] for k in kept), 3)
    edl["segments"] = kept
    # 记下来龙去脉：以后看 edl 就知道这条被收过，以及原来多长
    edl["fitted_to_voice"] = {"was": was, "now": now}
    mute = edl.get("mute")
    if isinstance(mute, dict) and "kept" in mute:
        # plan 写的「挑出多少秒」跟着改，否则日志里那句「挑出 40.8s」跟实际对不上
        mute["kept"] = now
    edl_path(edit).write_text(json.dumps(edl, ensure_ascii=False, indent=1),
                              encoding="utf-8")
    return {"was": was, "now": now, "cut": round(was - now, 3)}


def save_project(edit: Path, proj: dict) -> Path:
    p = project_path(edit)
    p.write_text(json.dumps(proj, ensure_ascii=False, indent=1), encoding="utf-8")
    return p


def export_edl(edit: Path) -> dict:
    """把工程导回 edl.json（+ 必要时导出一份 subs.json）。只写这两个文件——
    render/audit/tts 全都只认 edl.json 和（可选的）subs.json。

    写之前先留一份底：
    - `.work/edl.before-edit.json` 只在第一次导出时写，是**这台作业原始的样子**；
    - `.work/edl.prev.json` 每次都覆盖，是**上一次导出**的样子。
    两个都不进 git、不影响出片；只是给「导错了想退回去」留条路，因为 edl.json 是
    render 的唯一输入，覆盖了没地方找回来。
    """
    edit = Path(edit)
    proj = load_project(edit)
    edl = project_to_edl(proj)
    old = _read_json(edl_path(edit))
    if old is not None:
        work = edit / ".work"
        work.mkdir(parents=True, exist_ok=True)
        origin = work / "edl.before-edit.json"
        if not origin.exists():
            origin.write_text(json.dumps(old, ensure_ascii=False, indent=1), encoding="utf-8")
        (work / "edl.prev.json").write_text(
            json.dumps(old, ensure_ascii=False, indent=1), encoding="utf-8")
    edl_path(edit).write_text(json.dumps(edl, ensure_ascii=False, indent=1), encoding="utf-8")
    export_subs(edit, proj)
    return edl


def export_subs(edit: Path, proj: dict | None = None) -> bool:
    """把改过的字幕落成 subs.json（render 见到它就用它，不再从旁白推字幕）。

    没改过（轨道仍是只读快照）就**什么都不做**——不写也不删。删掉一个不存在的文件或者
    留一个空文件，都会让「我到底改没改过字幕」这件事说不清。
    """
    edit = Path(edit)
    proj = proj if proj is not None else load_project(edit)
    t = _track(proj, "subtitle")
    if not t or t.get("readonly"):
        return False
    cues = [{"start": round(float(c.get("start") or 0), 3),
             "end": round(float(c.get("end") or 0), 3),
             "text": str(c.get("text") or "").strip()}
            for c in t.get("clips") or [] if str(c.get("text") or "").strip()]
    (edit / SUBS_FILE).write_text(
        json.dumps({"cues": cues}, ensure_ascii=False, indent=1), encoding="utf-8")
    return True


def mutate(edit: Path, ops_list: list[dict] | None = None,
           action: str = "apply", kind: str = "video") -> tuple[dict, list[str]]:
    """执行一次编辑并落盘。apply / undo / redo / rebase / reset_subs 都走这一个口子。

    只写 project.json，**不动 edl.json**：编辑和出片是两件事，导出要用户自己按
    （或者由 render 之前的流程显式调 export_edl）。这样编辑过程中随时可以整批放弃，
    而不会出现「改了一半，成片已经是半成品」的状态。

    `kind` 选哪条轨：video（默认）/ subtitle / audio。三条轨各有自己的撤销栈，互不干扰。
    """
    edit = Path(edit)
    proj = load_project(edit)
    kind = kind if kind in ("video", "subtitle", "audio") else "video"
    if action == "apply":
        if not ops_list:
            raise ops.OpError("没给操作")
        proj, notes = ops.apply_ops(proj, ops_list, kind)
    elif action in ("undo", "redo"):
        bad = ops.check_consistency(proj, kind)
        if bad:
            raise ops.OpError("工程文件和操作日志对不上（可能被手工改过）："
                              + "；".join(bad[:2]) + "。先点「放弃历史」再继续")
        proj, notes = (ops.undo(proj, kind) if action == "undo"
                       else ops.redo(proj, kind))
    elif action == "rebase":
        # 逃生口：把手改过（或日志坏了）的工程当成新起点，历史清空
        key = ops.HIST_KEY[kind]
        items = ops._items(proj, kind)
        proj = dict(proj)
        proj[key] = {"base_clips": items, "ops": [], "cursor": 0}
        notes = ["已把当前内容当成新起点，撤销历史清空了"]
    elif action == "reset_subs":
        # 撤销全部字幕编辑：删掉 subs.json，字幕轨退回「从 final.srt 读的只读快照」
        p = edit / SUBS_FILE
        if p.exists():
            p.unlink()
        proj = dict(proj)
        proj["tracks"] = [t for t in proj.get("tracks") or []
                          if t.get("type") != "subtitle"]
        fresh = _subs_track(edit)
        if fresh:
            proj["tracks"].append(fresh)
        proj.pop(ops.HIST_KEY["subtitle"], None)
        notes = ["字幕回到自动生成（subs.json 已删除），下次出片按旁白重新排字幕"]
    else:
        raise ValueError(f"不认识的编辑动作：{action}")
    save_project(edit, proj)
    return proj, notes


# ---------- 给界面用的纯数据（不含 URL、不含 HTTP） ----------

def timeline(edit: Path) -> dict:
    """在工程之上把「每条 clip 落在第几秒」算好，给只读时间线用。

    这活儿必须由后端算：多轨一叠，前端各自累加就一定会各算一套，P2 之后还要跟
    出片对齐，更不能有两份互相打架的时长。前端只负责画。

    坐标轴是**剪辑轴**（视频轨 0 起），不是成片轴——贴封面会把所有内容整体后移
    `cover_head` 秒，那个关系放在 `cover_head / final_duration` 里给界面显示。
    """
    edit = Path(edit)
    proj = load_project(edit)
    media = proj.get("media") or {}

    tracks: list[dict] = []
    total = 0.0        # 视频轨总长：出片时真正被拼起来的长度
    span = 0.0         # 所有轨里最靠后的结束点
    for t in proj.get("tracks") or []:
        kind = t.get("type")
        clips: list[dict] = []
        cursor = 0.0
        for c in t.get("clips") or []:
            if kind == "video":
                speed = float(c.get("speed") or 1.0) or 1.0
                dur = max(0.0, (float(c["out"]) - float(c["in"])) / speed)
                start, cursor = cursor, cursor + dur
            elif kind == "voice":
                start = float(c.get("offset") or 0.0)
                dur = max(0.0, float(c["out"]) - float(c.get("in") or 0.0))
                start += float(c.get("in") or 0.0)
            elif kind == "audio":
                # 音频轨是绝对时间：起点自己带着，长度由 in/out 决定。
                # 它和视频轨的「首尾相接」不是一回事——可以重叠、可以留空。
                start = float(c.get("start") or 0.0)
                dur = max(0.0, float(c["out"]) - float(c.get("in") or 0.0))
            else:                                   # 字幕本来就存全局时间
                start = float(c.get("start") or 0.0)
                dur = max(0.0, float(c.get("end") or 0.0) - start)
            item = {"id": c.get("id"), "start": round(start, 3), "dur": round(dur, 3)}
            # `end` 是字幕条的本体字段（开始/结束），必须一起给：只给 start+dur 的话，
            # 前端算「拖完的新结束点」时会拿到 undefined，发出去的 op 里那个会被
            # JSON.stringify 变成 null，后端只会回一句「retime 缺少参数 end」。
            for k in ("in", "out", "start", "end", "speed", "text", "media",
                      "trans_out", "gain_db", "mute"):
                if k in c and c[k] is not None:
                    item[k] = c[k]
            if c.get("media") in media:
                item["path"] = media[c["media"]].get("path") or ""
            clips.append(item)
            span = max(span, start + dur)
        end = max((x["start"] + x["dur"] for x in clips), default=0.0)
        if kind == "video":
            total = end
        tracks.append({"id": t.get("id"), "type": kind,
                       "readonly": bool(t.get("readonly")), "clips": clips})

    head = _head_seconds(edit)
    fin = _final_duration(edit)
    src = ""
    for t in tracks:
        if t["type"] == "video" and t["clips"]:
            src = t["clips"][0].get("path") or ""
            break

    subs_track = _track(proj, "subtitle")
    subs_edited = bool(subs_track) and not subs_track.get("readonly")

    return {
        "dir": str(edit), "name": proj.get("name") or edit.name,
        "canvas": proj.get("canvas"),
        "duration": round(total, 3), "span": round(span, 3),
        "cover_head": head, "final_duration": fin,
        "source": src,
        "has_project": project_path(edit).exists(),
        # 切片作业补出来的时间线（见 ensure_edl）：界面要说明「这是原片整条」，
        # 不然容易当成某条切片在剪
        "bootstrap": (_read_json(edl_path(edit)) or {}).get("bootstrapped") or "",
        "subs": {
            "edited": subs_edited,
            "count": len((subs_track or {}).get("clips") or []),
            "source": (SUBS_FILE if subs_edited else
                       ("final.srt" if subs_track else "")),
        },
        "history": _history_view(proj, "video"),
        "history_subs": _history_view(proj, "subtitle"),
        "history_audio": _history_view(proj, "audio"),
        "export_pending": export_pending(edit),
        "tracks": tracks,
    }


def _history_view(proj: dict, kind: str = "video") -> dict:
    """撤销栈 + 一致性。不一致说明有人手改过 project.json，界面要黄条提示、不许撤销。

    宁可说清楚「文件和日志对不上，撤销会把你的手改冲掉」，也不要让用户按一下 Ctrl+Z
    发现自己刚手动改的东西没了。
    """
    hb = ops.history_brief(proj, kind)
    bad = ops.check_consistency(proj, kind)
    hb["consistent"] = not bad
    hb["mismatch"] = bad
    return hb


def export_pending(edit: Path) -> bool:
    """工程改了但还没导回 edl.json / subs.json —— 界面要提醒「不出片就不生效」。

    直接比对内容而不是记一个 dirty 标记：用户可能手工改过 edl.json，也可能用命令行
    导过一次，标记会过期，比对不会。
    """
    proj_on_disk = project_path(edit)
    if not proj_on_disk.exists():
        return False
    proj = load_project(edit)
    if subs_pending(edit, proj):
        return True
    edl = _read_json(edl_path(edit))
    if edl is None:
        return True
    return bool(diff_fields(edl, project_to_edl(proj)))


def subs_pending(edit: Path, proj: dict | None = None) -> bool:
    """字幕改过但 subs.json 还是旧的（或者该删没删）。"""
    edit = Path(edit)
    proj = proj if proj is not None else load_project(edit)
    t = _track(proj, "subtitle")
    p = edit / SUBS_FILE
    if t is None:
        return False
    if t.get("readonly"):
        return p.exists()      # 已经恢复自动字幕了，文件还留着就是没导出
    want = [{"start": round(float(c.get("start") or 0), 3),
             "end": round(float(c.get("end") or 0), 3),
             "text": str(c.get("text") or "").strip()}
            for c in t.get("clips") or [] if str(c.get("text") or "").strip()]
    got = (_read_json(p) or {}).get("cues")
    return want != got


def _head_seconds(edit: Path) -> float:
    c = _read_json(Path(edit) / "cover.json") or {}
    try:
        return max(0.0, float(c.get("head_seconds") or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _subs_head_offset(edit: Path) -> float:
    """final.srt 现在是不是「已经贴过封面」的那一版；是就返回要减掉的秒数。

    判据不用 mtime（作业目录一复制/同步就对不上），用**内容**：cover.py 贴封面之前会把
    shift 之前的 srt 留在 `.work/body.srt`，它才是剪辑轴版本。把两条文件逐条比一遍：
    条数相同、文字相同、每条时间都正好差 `head` —— 三条都成立才认，说明 final.srt 是
    贴过封面的那一份，减掉 head 就回到剪辑轴。

    这样也能自动排除「重新渲染过」：那时 final.srt 是新的、body.srt 是上一版，
    文字或时间一定对不上，判定为「不用减」。
    """
    head = _head_seconds(edit)
    if head <= 0:
        return 0.0
    body = Path(edit) / ".work" / "body.srt"
    final = Path(edit) / "final.srt"
    if not body.exists() or not final.exists():
        return 0.0
    try:
        a, b = subtitle.read_srt(body), subtitle.read_srt(final)
    except OSError:
        return 0.0
    if not a or len(a) != len(b):
        return 0.0
    for x, y in zip(a, b):
        if x["text"] != y["text"]:
            return 0.0
        if abs((y["start"] - x["start"]) - head) > 0.02:
            return 0.0
        if abs((y["end"] - x["end"]) - head) > 0.02:
            return 0.0
    return head


def _final_duration(edit: Path) -> float | None:
    r = _read_json(Path(edit) / "final.report.json") or {}
    try:
        return round(float(r["duration"]), 3)
    except (KeyError, TypeError, ValueError):
        return None


def project_dirs(root: Path, limit: int = 200) -> list[dict]:
    """扫一层子目录，挑出有 edl.json 的作业目录，新的在前。

    界面要一个「选作业」的入口，而 Web 那边的作业注册表只在内存里——重启就没了。
    所以按磁盘扫，不依赖运行时状态。
    """
    root = Path(root)
    out: list[dict] = []
    if not root.is_dir():
        return out
    try:
        entries = list(root.iterdir())
    except OSError:
        return out
    for d in entries[:limit]:
        if not d.is_dir() or not edl_path(d).exists():
            continue
        edl = _read_json(edl_path(d)) or {}
        segs = edl.get("segments") or []
        try:
            mtime = d.stat().st_mtime
        except OSError:
            mtime = 0.0
        out.append({
            "dir": str(d), "name": d.name, "mtime": round(mtime, 1),
            "segments": len(segs),
            "duration": round(sum(float(s["end"]) - float(s["start"]) for s in segs), 2),
            "final_duration": _final_duration(d),
        })
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


# ---------- 自检 ----------

def _fmt(v) -> str:
    s = json.dumps(v, ensure_ascii=False)
    return s if len(s) <= 60 else s[:57] + "..."


def _diff(a, b, path: str, out: list[str]) -> None:
    if len(out) >= DIFF_LIMIT:
        return
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            sub = f"{path}.{k}" if path else k
            if k not in a:
                out.append(f"{sub}: 多出 {_fmt(b[k])}")
            elif k not in b:
                out.append(f"{sub}: 丢了 {_fmt(a[k])}")
            else:
                _diff(a[k], b[k], sub, out)
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append(f"{path}: 长度 {len(a)} → {len(b)}")
            return
        for i, (x, y) in enumerate(zip(a, b)):
            _diff(x, y, f"{path}[{i}]", out)
    elif a != b:
        out.append(f"{path}: {_fmt(a)} → {_fmt(b)}")


def diff_fields(a: dict, b: dict) -> list[str]:
    out: list[str] = []
    _diff(a, b, "", out)
    return out


def roundtrip(edit: Path) -> list[str]:
    """edl → 工程 → edl，返回差异（空列表 = 通过）。"""
    orig = _read_json(edl_path(edit))
    if orig is None:
        return [f"没有可读的 {EDL_FILE}"]
    return diff_fields(orig, project_to_edl(edl_to_project(orig, Path(edit))))


def project_stable(edit: Path) -> list[str]:
    """工程 → edl → 工程 也要回到同一份工程（否则 id 会在两个方向上来回变）。"""
    orig = _read_json(edl_path(edit))
    if orig is None:
        return [f"没有可读的 {EDL_FILE}"]
    edit = Path(edit)
    p1 = edl_to_project(orig, edit)
    p2 = edl_to_project(project_to_edl(p1), edit)
    return diff_fields(p1, p2)


def _summary(edit: Path, proj: dict) -> str:
    n_seg = sum(1 for t in proj.get("tracks") or [] if t.get("type") == "video"
                for _ in t.get("clips") or [])
    return f"{edit.name}: edl {len(proj['_extra']['edl']) + 3} 字段 / {n_seg} 段 / " \
           f"{len(proj.get('tracks') or [])} 轨"


# ---------- 命令行 ----------

def main() -> None:
    ap = argparse.ArgumentParser(description="工程文件 ↔ 剪辑清单双向转换（P0 只读自检）")
    ap.add_argument("dirs", nargs="+", type=Path, help="作业目录（里面要有 edl.json）")
    ap.add_argument("--roundtrip", action="store_true", help="自检：edl→工程→edl 逐字段比对（默认行为）")
    ap.add_argument("--write", action="store_true", help="把 project.json 写进作业目录")
    ap.add_argument("--force", action="store_true", help="配合 --write，允许覆盖已有 project.json")
    args = ap.parse_args()

    bad = 0
    for d in args.dirs:
        if args.write:
            p = project_path(d)
            if p.exists() and not args.force:
                print(f"{d.name}: {PROJECT_FILE} 已存在，加 --force 才覆盖")
                bad += 1
                continue
            proj = edl_to_project(_read_json(edl_path(d)) or {}, d)
            print(f"→ {save_project(d, proj)}")
            continue

        diffs = roundtrip(d)
        stable = project_stable(d)
        proj = edl_to_project(_read_json(edl_path(d)) or {}, d)
        head = _summary(d, proj)
        if not diffs and not stable:
            print(f"  OK  {head}  → 逐字段相等")
            continue
        bad += 1
        print(f"  FAIL {head}")
        for line in diffs or stable:
            print(f"       {line}")

    if not args.write:
        print(f"\n{len(args.dirs) - bad}/{len(args.dirs)} 通过")
    raise SystemExit(1 if bad else 0)


if __name__ == "__main__":
    main()
