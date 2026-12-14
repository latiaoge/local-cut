"""成片体检：出片后回答「这条片子能不能交」，结论写成 final.report.json。

只读既有产物，不重新剪辑、不改片子。六项：
  时长   成片 vs EDL 计划时长（含封面片头）
  节奏   最长单段——一段到底就意味着观众看到的是一张静止画面
  响度   LUFS 与真峰值，按 render.lufs / -1 dBTP 的目标判
  字幕   条数、最快每秒字数（CPS）、有人声却没字幕
  画幅   成片尺寸 vs EDL 画布、SAR、偶数边长
  产物   final.mp4 / srt / cover / 旁白 的完整性

每条给 ok / warn / fail，最差那条决定 verdict。语义只有两档：
  ok    可以发
  warn  能发，但值得看一眼（不是错，是「这里可能不是你想要的效果」）
  fail  别发

阈值在 config.audit，默认值按本机 5 条真实成片校准过（见 deploy/README-部署.md 4.2），
不是拍脑袋定的。CLI 退出码恒为 0——这是报告不是闸门，要当闸门用加 --strict。

    python audit.py DIR/final.mp4 --edit-dir DIR
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import config  # noqa: E402
import render  # noqa: E402  共用「多低算静音」这条线，免得两边各写一个数
import subtitle  # noqa: E402

SEVERITY = {"ok": 0, "warn": 1, "fail": 2}
LABEL = {"ok": "OK", "warn": "留意", "fail": "不合格"}


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace")


def worst(*statuses: str) -> str:
    return max(statuses, key=lambda s: SEVERITY[s])


def _item(key: str, label: str, status: str, value, detail: str) -> dict:
    return {"key": key, "label": label, "status": status, "value": value, "detail": detail}


# ---------- 事实 ----------

def probe_video(cfg: dict, video: Path) -> dict:
    """一次 ffprobe 拿体检要的全部事实。"""
    r = _run([cfg["ffprobe"], "-v", "error", "-print_format", "json",
              "-show_streams", "-show_format", str(video)])
    if r.returncode != 0:
        raise SystemExit(f"ffprobe 读不了 {video.name}：{r.stderr[-300:]}")
    data = json.loads(r.stdout)
    v = next((s for s in data["streams"] if s["codec_type"] == "video"), None)
    a = next((s for s in data["streams"] if s["codec_type"] == "audio"), None)
    if v is None:
        raise SystemExit(f"{video.name} 里没有视频轨")
    num, _, den = str(v.get("avg_frame_rate") or "0/1").partition("/")
    try:
        fps = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        fps = 0.0
    return {
        "duration": float(data["format"].get("duration") or 0),
        "size_mb": round(int(data["format"].get("size") or 0) / 1048576, 2),
        "width": int(v.get("width") or 0),
        "height": int(v.get("height") or 0),
        "fps": round(fps, 2),
        "sar": str(v.get("sample_aspect_ratio") or "1:1"),
        "has_audio": a is not None,
    }


def measure_tone(cfg: dict, video: Path) -> dict | None:
    err = _run([cfg["ffmpeg"], "-hide_banner", "-nostats", "-i", str(video),
                "-af", "loudnorm=print_format=json", "-f", "null", "-"]).stderr
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", err, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


def count_words(edit: Path) -> int:
    """素材里到底有多少个词（ASR 词表 + 旁白词表，取大的那个）。"""
    n = 0
    vo = edit / "voiceover.json"
    if vo.exists():
        try:
            n = len(json.loads(vo.read_text(encoding="utf-8")).get("words") or [])
        except (json.JSONDecodeError, OSError):
            n = 0
    for f in sorted((edit / "transcripts").glob("*.json")):
        try:
            n = max(n, len(json.loads(f.read_text(encoding="utf-8")).get("words") or []))
        except (json.JSONDecodeError, OSError):
            continue
    return n


def read_edl(edit: Path) -> dict:
    p = edit / "edl.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def head_seconds(edit: Path) -> float:
    p = edit / "cover.json"
    if not p.exists():
        return 0.0
    try:
        return max(0.0, float(json.loads(p.read_text(encoding="utf-8")).get("head_seconds") or 0))
    except (json.JSONDecodeError, OSError, TypeError, ValueError):
        return 0.0


# ---------- 六项检查（带 --not-before 时多一项「新鲜度」） ----------

# 时间戳容差。本地 NTFS 精度 100ns，但 FAT32 只有 2s，网络盘也可能截断，
# 不留余量会在这些盘上把「刚写的」误判成「旧的」。2s 足够宽，且真旧的成片
# 至少是上一轮出片的产物，间隔远大于 2s。
FRESH_TOL_NS = 2_000_000_000


def check_freshness(video: Path, not_before_ns: int) -> dict:
    """成片是不是这次写的。

    没有这一项之前：渲染中途失败、`.work` 里上一轮的 final.mp4 还在，
    体检会照样量那个旧文件、六项全过，用户拿到一条没改动的片子还以为改成了。
    判据取文件 mtime——它比本次出片开始的时刻还早，就说明这次渲染根本没写它。
    """
    try:
        st = video.stat()
    except OSError as e:
        return _item("freshness", "新鲜度", "fail", None, f"读不到成片的属性：{e}")
    lag = not_before_ns - st.st_mtime_ns
    if lag > FRESH_TOL_NS:
        return _item("freshness", "新鲜度", "fail", round(lag / 1e9, 1),
                     f"成片的修改时间比本次出片开始还早 {lag / 1e9:.0f}s，"
                     f"说明渲染没有真正写它——现在验的是上一次留下的文件")
    return _item("freshness", "新鲜度", "ok",
                 round(-lag / 1e9, 1), "本次写入")

def check_duration(cfg: dict, info: dict, edl: dict, head: float) -> dict:
    segs = edl.get("segments") or []
    if not segs:
        return _item("duration", "时长", "warn", round(info["duration"], 2),
                     "没有 edl.json 或没有切片，无法核对计划时长")
    plan = sum(s["end"] - s["start"] for s in segs) + head
    diff = info["duration"] - plan
    tol = float(cfg["audit"]["duration_tolerance"])
    detail = (f"计划 {plan:.2f}s（含封面片头 {head:.1f}s），"
              f"实际 {info['duration']:.2f}s，差 {diff:+.2f}s")
    if abs(diff) <= tol:
        return _item("duration", "时长", "ok", round(info["duration"], 2), detail)
    return _item("duration", "时长", "warn", round(info["duration"], 2),
                 detail + f"（超过容差 {tol:.1f}s，片子可能被截尾或多出黑尾）")


def check_pace(cfg: dict, edl: dict) -> dict:
    segs = [s["end"] - s["start"] for s in edl.get("segments") or []]
    if not segs:
        return _item("pace", "节奏", "warn", None, "没有 EDL，量不出镜头长短")
    longest, avg = max(segs), sum(segs) / len(segs)
    if (edl.get("mute") or {}).get("mode") == "keep":
        # 「不剪片」是用户点名的选择：整条一段到底本来就该是这样，
        # 判成「不合格」等于每条不剪片的片子都交不出去（182 秒的演示片、
        # 直播回放都走这条路）。这里只提醒一句，不给结论扣分。
        return _item("pace", "节奏", "warn", round(longest, 2),
                     f"不剪片：整条 {longest:.1f}s 一段到底，这是你选的结果，不是缺陷"
                     "（想让画面有变化，就取消「不剪片」再跑一遍）")
    warn_th = float(cfg["audit"]["longest_segment_warn"])
    fail_th = float(cfg["audit"]["longest_segment_fail"])
    status = "fail" if longest > fail_th else "warn" if longest > warn_th else "ok"
    detail = f"{len(segs)} 段，最长 {longest:.1f}s，平均 {avg:.1f}s"
    if status != "ok":
        detail += f"（单段超过 {warn_th:.0f}s 就是一段到底，画面停着不动）"
    return _item("pace", "节奏", status, round(longest, 2), detail)


def check_audio(cfg: dict, info: dict, stats: dict | None) -> dict:
    if not info["has_audio"]:
        return _item("audio", "响度", "fail", None, "成片没有音轨")
    if not stats:
        return _item("audio", "响度", "warn", None, "响度测不出来，无法确认是否达到目标")
    try:
        lufs = float(stats["input_i"])
        tp = float(stats["input_tp"])
    except (KeyError, ValueError):
        return _item("audio", "响度", "warn", None, "响度统计缺字段，无法判定")
    if lufs < render.SILENT_DB:
        # 用户自己取消了「保留原片声音」，成片静音是选择的结果，不是缺陷。
        # 值给 None：-inf 写进 json 会变成非法的 -Infinity，页面解析就崩了。
        return _item("audio", "响度", "warn", None,
                     "整条音轨是静音——去掉原片声音后既没有旁白也没有配乐？")
    target = float(cfg["render"]["lufs"])
    tol = float(cfg["audit"]["lufs_tolerance"])
    tp_warn = float(cfg["audit"]["tp_warn_db"])
    diff = lufs - target
    tone = ("fail" if abs(diff) > tol * 2 else
            "warn" if abs(diff) > tol else "ok")
    peak = ("fail" if tp > 0 else "warn" if tp > tp_warn else "ok")
    detail = f"{lufs:.1f} LUFS / TP {tp:.2f} dB（目标 {target:+.1f} / ≤ -1.0）"
    if peak == "warn":
        detail += "。峰值贴近 0dB，AAC 编码过冲，部分平台会二次回压"
    elif peak == "fail":
        detail += "。峰值已经过 0dB，会削波"
    return _item("audio", "响度", worst(tone, peak), round(lufs, 1), detail)


def check_subs(cfg: dict, edit: Path, info: dict, burn: bool, words: int) -> dict:
    srt = edit / "final.srt"
    cues = subtitle.read_srt(srt) if srt.exists() else []
    if not burn:
        # 关掉烧字幕是用户选的，不算缺陷；但「有人声却没字幕」正好是这个选择的后果，
        # 得说出来——页面自动关掉烧字幕时，用户往往没意识到自己点了什么。
        odd = not cues and words > 0
        detail = f"{len(cues)} 条字幕文件，按设置没有烧进画面"
        if odd:
            detail += f"。素材里有 {words} 个词的人声，本该有字幕就把「烧字幕」勾回来"
        return _item("subs", "字幕", "warn" if odd else "ok", len(cues), detail)
    if not cues:
        if words > 0:
            return _item("subs", "字幕", "fail", 0,
                         f"成片里有 {words} 个词的人声，却一条字幕都没有")
        return _item("subs", "字幕", "ok", 0, "素材里没有人声，本来就不需要字幕")
    cps = 0.0
    for c in cues:
        body = c["text"].replace(r"\N", "")
        span = max(0.2, c["end"] - c["start"])
        cps = max(cps, len(body) / span)
    reach = cues[-1]["end"] / info["duration"] if info["duration"] else 0.0
    warn_th = float(cfg["audit"]["cps_warn"])
    fail_th = float(cfg["audit"]["cps_fail"])
    status = "fail" if cps > fail_th else "warn" if cps > warn_th else "ok"
    detail = f"{len(cues)} 条，最快 {cps:.1f} 字/秒，字幕到 {reach:.0%} 处"
    if status != "ok":
        detail += f"（超过 {warn_th:.0f} 字/秒会来不及读）"
    elif reach < 0.6 and words > 0:
        status = "warn"
        detail += "。字幕只覆盖到前段，后半段没人声或字幕丢了"
    return _item("subs", "字幕", status, round(cps, 1), detail)


def check_canvas(cfg: dict, info: dict, edl: dict) -> dict:
    w, h = info["width"], info["height"]
    problems = []
    if w % 2 or h % 2:
        problems.append(f"边长不是偶数（{w}x{h}），部分播放器会花屏")
    if info["sar"] not in ("1:1", "0:1", "N/A"):
        problems.append(f"像素比是 {info['sar']}，画面会被拉变形")
    want = edl.get("canvas") or {}
    if want.get("width") and want.get("height"):
        if (int(want["width"]), int(want["height"])) != (w, h):
            problems.append(f"与 EDL 画布 {want['width']}x{want['height']} 不一致")
    detail = f"{w}x{h} {info['fps']:.0f}fps SAR {info['sar']}"
    if problems:
        return _item("canvas", "画幅", "fail", f"{w}x{h}", detail + "。" + "；".join(problems))
    return _item("canvas", "画幅", "ok", f"{w}x{h}", detail)


def check_artifacts(edit: Path, burn: bool, cover: bool, info: dict) -> dict:
    missing: list[str] = []
    if info["size_mb"] <= 0.01:
        missing.append("final.mp4 是空文件")
    if burn and not (edit / "final.srt").exists():
        missing.append("final.srt 缺失（勾了烧字幕）")
    if cover and not (edit / "cover.jpg").exists():
        missing.append("cover.jpg 缺失（勾了做封面）")
    vo_json, vo_mp3 = (edit / "voiceover.json"), (edit / "voiceover.mp3")
    if vo_json.exists() != vo_mp3.exists():
        missing.append("voiceover.json 与 voiceover.mp3 不成对，旁白可能没混进去")
    if missing:
        hard = any("final.mp4" in m for m in missing)
        return _item("artifacts", "产物", "fail" if hard else "warn", None, "；".join(missing))
    return _item("artifacts", "产物", "ok", None, f"成片 {info['size_mb']:.1f}MB，该有的都在")


# ---------- 汇总 ----------

def audit(cfg: dict, video: Path, edit: Path, burn: bool = True,
          cover: bool = False, degradations: list[dict] | None = None,
          not_before: int | None = None) -> dict:
    info = probe_video(cfg, video)
    edl = read_edl(edit)
    head = head_seconds(edit)
    words = count_words(edit)
    checks = []
    if not_before is not None:
        # 排在最前：如果这条不过，后面六项量的都是上一次留下的文件，先说这件事
        checks.append(check_freshness(video, not_before))
    checks += [
        check_duration(cfg, info, edl, head),
        check_pace(cfg, edl),
        check_audio(cfg, info, measure_tone(cfg, video) if info["has_audio"] else None),
        check_subs(cfg, edit, info, burn, words),
        check_canvas(cfg, info, edl),
        check_artifacts(edit, burn, cover, info),
    ]
    verdict = "fail" if any(c["status"] == "fail" for c in checks) else \
              "warn" if any(c["status"] == "warn" for c in checks) else "ok"
    return {
        "version": 1,
        "video": video.name,
        "duration": round(info["duration"], 2),
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "verdict": verdict,
        "checks": checks,
        "degradations": degradations or [],
    }


def load_degradations(edit: Path) -> list[dict]:
    """作业把降级清单落在 edit 目录里，体检单里一并带上，看一份文件就够。"""
    p = edit / "degradations.json"
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def print_report(rep: dict) -> None:
    print(f"\n成片体检：{rep['video']}  {rep['duration']:.2f}s  → {LABEL[rep['verdict']]}")
    for c in rep["checks"]:
        print(f"  [{LABEL[c['status']]:>4}] {c['label']}  {c['detail']}")
    if rep["degradations"]:
        print(f"  降级 {len(rep['degradations'])} 处：")
        for d in rep["degradations"]:
            print(f"    - {d.get('detail', d)}")


def main() -> None:
    ap = argparse.ArgumentParser(description="成片体检，出 final.report.json")
    ap.add_argument("video", type=Path)
    ap.add_argument("--edit-dir", type=Path, default=None)
    ap.add_argument("--out", default=None)
    ap.add_argument("--no-subs", action="store_true", help="没烧字幕（srt 只是副产品）")
    ap.add_argument("--cover", action="store_true", help="这次也要求了封面")
    ap.add_argument("--not-before", type=int, default=None, metavar="EPOCH_NS",
                    help="本次出片开始的时刻（纳秒）。给了就多验一项「成片是这个时刻之后写的」")
    ap.add_argument("--strict", action="store_true", help="verdict=fail 时退出码 2")
    args = ap.parse_args()

    cfg = config.load()
    config.require_binaries(cfg)
    video = args.video.resolve()
    edit = (args.edit_dir or video.parent).resolve()
    rep = audit(cfg, video, edit, not args.no_subs, args.cover,
                load_degradations(edit), args.not_before)
    out = Path(args.out).resolve() if args.out else video.with_suffix(".report.json")
    out.write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    print_report(rep)
    print(f"→ {out.name}")
    if args.strict and rep["verdict"] == "fail":
        raise SystemExit(2)


if __name__ == "__main__":
    main()
