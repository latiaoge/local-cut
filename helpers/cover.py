"""从成片抽帧做封面：选一帧能看清的画面，压标题。

不做「找干净位置」那一套：实测抖音成品素材上下 1/4 区全被水印/字幕占着。
标题放画面正中（水平居中），配一个以中心最深的对称渐变遮罩——上中下都有内容，
底部再压字就会和人物/台面挤在一起。

选帧判据只用图像本身（亮度合理 + 边缘细节多），不接视觉模型——
P0.5 的定位就是零新增依赖，能不能当封面最后由人看一眼决定。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import config
import degrade
import fonts
import llm
import subtitle

try:
    from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageStat
except ImportError:
    raise SystemExit("没装 Pillow：py -3.11 -m pip install pillow")

FONT_BOLD = Path(r"C:\Windows\Fonts\msyhbd.ttc")

TITLE_PROMPT = """主题：{topic}
给这条短视频起一个封面标题，用来当封面大字。
要求：
1. 6~9 个字，超过 10 个字作废（封面只有一行，字多了就小到看不清）
2. 直接说人话，具体、有信息，不要「震惊」「必看」「YYDS」这类标题党套话
3. 不加书名号、不加引号、不加标点
输出 JSON：{"title": "标题", "alternatives": ["备选1", "备选2"]}
只输出 JSON。"""


def _pick_short(title: str, alternatives: list[str]) -> str:
    """模型经常写到 11~12 字。三个候选里挑最接近 8 字的那个，都比 10 字长才算失败。"""
    cands = [c for c in [title, *alternatives] if 4 <= len(c) <= 10]
    return min(cands, key=lambda c: abs(len(c) - 8)) if cands else ""


def auto_title(cfg: dict, topic: str) -> dict:
    prompt = TITLE_PROMPT.replace("{topic}", topic or "通用短视频")
    info: dict = {}
    for attempt in (0, 1):
        raw = llm.chat(cfg, [{"role": "user", "content": prompt}])
        try:
            data = llm.parse_json(raw)
        except (ValueError, json.JSONDecodeError):
            data = {"title": _clean_title(raw.splitlines()[0] if raw.strip() else ""),
                    "alternatives": []}
            degrade.note("cover.title_unparsed",
                         "模型没按 JSON 给封面标题，按第一行原样取，长度可能不合适")
        title = _clean_title(str(data.get("title") or ""))
        alts = [_clean_title(str(a)) for a in (data.get("alternatives") or [])][:3]
        info = {"title": title, "alternatives": alts}
        if attempt == 0:
            short = _pick_short(title, alts)
            if short:
                info["title"] = short
                return info
            prompt += f"\n\n上一版是「{title}」，太长了。重写，标题和备选都不超过 10 个字。"
    if not info.get("title"):
        raise SystemExit("模型没给出可用标题，请用 --title 指定")
    return info


def _run(cmd: list[str]) -> None:
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise SystemExit(f"ffmpeg 抽帧失败：\n{r.stderr[-800:]}")


def sample_frames(cfg: dict, video: Path, work: Path, count: int = 8) -> list[tuple[float, Path]]:
    """均匀抽帧，避开首尾 5%，那里常是转场或黑场。"""
    r = subprocess.run([cfg["ffprobe"], "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=nw=1:nk=1", str(video)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        duration = float(r.stdout.strip())
    except ValueError:
        raise SystemExit(f"读不出时长：{video}")
    work.mkdir(parents=True, exist_ok=True)
    out: list[tuple[float, Path]] = []
    for i in range(count):
        t = duration * (0.05 + 0.9 * i / max(1, count - 1))
        p = work / f"frame_{i:02d}.jpg"
        _run([cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
              "-ss", f"{t:.3f}", "-i", str(video), "-frames:v", "1",
              "-q:v", "2", str(p)])
        if p.exists():
            out.append((t, p))
    if not out:
        raise SystemExit("没有抽到任何帧")
    return out


def score_frame(img: Image.Image) -> float:
    """亮度过暗/过曝先排除，再比边缘细节（越糊分越低）。"""
    g = img.convert("L")
    small = g.resize((240, max(1, round(240 * g.height / g.width))))
    mean = ImageStat.Stat(small).mean[0]
    if mean < 40 or mean > 225:
        return -1.0
    detail = ImageStat.Stat(small.filter(ImageFilter.FIND_EDGES)).mean[0]
    # 偏暗的画面细节分天然低，用亮度补偿，避免一律选最亮那帧
    return detail * (0.6 + 0.4 * min(1.0, mean / 110))


def pick_frame(frames: list[tuple[float, Path]]) -> tuple[float, Path, list[dict]]:
    ranked: list[dict] = []
    best = (-1e9, frames[0][0], frames[0][1])
    for t, p in frames:
        with Image.open(p) as img:
            s = score_frame(img)
        ranked.append({"at": round(t, 2), "file": p.name, "score": round(s, 2)})
        if s > best[0]:
            best = (s, t, p)
    ranked.sort(key=lambda x: -x["score"])
    return best[1], best[2], ranked


TITLE_MAX = 16          # 单行封面的字数上限：1280 宽还剩约 69px 字，720p 够大看得清


def _clean_title(text: str) -> str:
    text = re.sub(r"[《》\"“”'‘’\[\]【】]", "", text).strip()
    text = re.sub(r"[，。！？、,.!?；;：:]+$", "", text)
    if len(text) <= TITLE_MAX:
        return text
    cut = text[:TITLE_MAX]
    # 别切在拉丁词中间：原来硬切 12 字，「AI 数字员工看 YouTube」被切成
    # 「AI 数字员工看 You」，封面上就是一个断掉半截的英文单词
    if " " in cut and not cut.endswith(" "):
        head = cut[:cut.rfind(" ")].strip()
        if len(head) >= 4:
            return head
    return cut.strip()


def _layout(draw: ImageDraw.ImageDraw, text: str, box_w: int,
            base: int, face: tuple[Path, int] | None = None) -> tuple[ImageFont.FreeTypeFont, list[str]]:
    """单行排版，字号按最长一行反推。

    不做两行：中文标题没有空格可依，均分折行会把「使用」切成「使 / 用」，
    实测比字号小一点更难看。所以标题字数由提示词压住，排版只管放大。
    """
    path, idx = face or (FONT_BOLD, 0)
    size = min(base, int(box_w / (max(1, len(text)) * 1.02)))
    while size > 24:
        font = ImageFont.truetype(str(path), size, index=idx)
        if draw.textlength(text, font=font) <= box_w:
            return font, [text]
        size -= 2
    return ImageFont.truetype(str(path), 24, index=idx), [text]


def compose(frame: Path, title: str, out: Path, font_name: str = "") -> Path:
    base = Image.open(frame).convert("RGB")
    w, h = base.size
    # 封面字体默认跟字幕不同（标题要更重），所以这里单独一个字段
    face = None
    if font_name:
        p = fonts.resolve(font_name)
        if p:
            face = (p, fonts.index_of(font_name))
        else:
            print(f"  [warn] 未找到封面字体 {font_name}，用默认字体")

    # 中间渐变遮罩：标题落在画面正中，遮罩以中心最深、往上下两端渐淡，
    # 亮台面/白墙上的白字也压得住
    alpha = [int(150 * (1 - abs(y - h / 2) / (h / 2)) ** 1.4) for y in range(h)]
    mask = Image.new("L", (1, h))
    mask.putdata(alpha)
    shade = Image.new("RGB", (w, h), (0, 0, 0))
    base = Image.composite(shade, base, mask.resize((w, h)))

    draw = ImageDraw.Draw(base)
    box_w = int(w * 0.88)
    # 竖屏字号按短边算，横屏按高度算，保证两种画幅都够大
    base_size = int(min(w, h) * 0.105) if h > w else int(h * 0.14)
    font, rows = _layout(draw, title, box_w, base_size, face)

    line_h = int(font.size * 1.32)
    total = line_h * len(rows)
    top = (h - total) / 2
    pad = max(3, font.size // 12)

    for i, row in enumerate(rows):
        tw = draw.textlength(row, font=font)
        x = (w - tw) / 2
        y = top + i * line_h
        # 先描边再填白：白色标题在亮背景上也能读清
        draw.text((x, y), row, font=font, fill=(255, 255, 255),
                  stroke_width=pad, stroke_fill=(0, 0, 0))
    out.parent.mkdir(parents=True, exist_ok=True)
    base.save(out, "JPEG", quality=92, subsampling=1)
    return out


def _probe_video(cfg: dict, video: Path) -> dict:
    r = subprocess.run([cfg["ffprobe"], "-v", "error", "-show_streams", "-of", "json",
                        str(video)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        streams = json.loads(r.stdout or "{}").get("streams") or []
    except json.JSONDecodeError:
        streams = []
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    num, _, den = str(v.get("avg_frame_rate") or "0/1").partition("/")
    try:
        fps = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        fps = 0.0
    return {"width": int(v.get("width") or 0), "height": int(v.get("height") or 0),
            "fps": round(fps) or 30, "has_audio": a is not None}


def _timescale(cfg: dict, video: Path) -> int:
    """成片视频轨的 timescale（`time_base` 的分母）。片头按它编码，拼接才不留时间戳毛刺。"""
    r = subprocess.run([cfg["ffprobe"], "-v", "error", "-select_streams", "v:0",
                        "-show_entries", "stream=time_base", "-of", "csv=p=0", str(video)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    _, _, den = (r.stdout or "").strip().partition("/")
    try:
        return int(den)
    except ValueError:
        return 0


def _cover_key(cfg: dict, edit: Path, args, head: float) -> str:
    """封面缓存键：`edl.json` 逐字节相同 + 封面参数相同 → 封面照抄上次的。

    为什么用 `edl.json` 当「画面构成」的指纹：**改字幕不会动 edl.json**（字幕在
    `subs.json`），改片段/转场才会。所以改一条字幕再出片，封面不必重抽 8 帧、
    不必再让模型起一次标题（182s 片子这两件事占 3s 以上）。
    """
    if os.environ.get("VU_COVER_CACHE", "1").strip().lower() in ("0", "false", "off", "no"):
        return ""
    try:
        seg = hashlib.sha1((edit / "edl.json").read_bytes()).hexdigest()[:16]
    except OSError:
        return ""
    joined = edit / ".work" / "joined.mp4"
    raw = json.dumps({
        "edl": seg,
        "joined_size": joined.stat().st_size if joined.exists() else 0,
        "topic": args.topic.strip(), "title": args.title.strip(),
        "out": args.out, "frame_at": args.frame_at,
        "source": str(args.source or ""), "head": round(head, 3),
        "crf": cfg["render"]["crf_final"], "preset": cfg["render"]["preset"],
    }, sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def prepend_cover(cfg: dict, video: Path, still: Path, seconds: float) -> Path:
    """把封面图贴到成片第一帧，字幕整体后移同样的时间。

    顺序有要求：必须先调用 compose() 出封面（那时抽的还是原成片），再贴，
    否则下次抽帧抽到的是封面自己。
    贴之前的成片备份在 .work/<片子名>.body.mp4：重复调用时从备份重建，不会叠两层；
    重新渲染过成片（mtime 更新）则自动重新备份。
    备份按片子名分：切片目录里几十条片子共用一个 .work，用同一个 body.mp4
    会互相顶掉——一条贴完另一条再来，就会把已经贴过封面的片子当原片再贴一次。
    """
    work = video.parent / ".work"
    work.mkdir(parents=True, exist_ok=True)
    tag = video.stem
    body = work / f"{tag}.body.mp4"
    body_srt = work / f"{tag}.body.srt"
    mark = work / f"{tag}.body.json"
    srt = video.with_suffix(".srt")

    # 记的是「贴完之后 final 的指纹」：跟当前成片对上就说明已经贴过，
    # 从 body（贴之前的原片）重建；对不上则是重新渲染过的新成片，重新备份。
    # 不能用 mtime 比较 body 和 final —— 贴完 final 的 mtime 必然比 body 新。
    try:
        rec = json.loads(mark.read_text(encoding="utf-8")) if mark.exists() else {}
    except (json.JSONDecodeError, OSError):
        rec = {}
    st = video.stat()
    if (body.exists() and rec.get("final_mtime_ns") == st.st_mtime_ns
            and rec.get("final_size") == st.st_size):
        src, src_srt = body, body_srt
    else:
        shutil.copyfile(video, body)
        src, src_srt = video, srt
        if srt.exists():
            shutil.copyfile(srt, body_srt)
        elif body_srt.exists():
            body_srt.unlink()

    shape = _probe_video(cfg, src)
    if not shape["width"] or not shape["height"]:
        raise SystemExit(f"读不出画面尺寸：{src}")
    w = shape["width"] - shape["width"] % 2
    h = shape["height"] - shape["height"] % 2
    # 封面是 JPEG（full range），不显式转成 tv range 的话整条片子会被标成 pc，
    # 播放器按 full range 解释 tv 数据，画面会发白。
    still_vf = (f"scale={w}:{h}:force_original_aspect_ratio=decrease:in_range=full:out_range=tv,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
                f"fps={shape['fps']},format=yuv420p")

    # 片头单独编成一个小文件，再和正片「只拼不编」。
    # 早先是把封面和整片一起过一遍 concat 滤镜重编码：182s 的片子要 7.7s，
    # 而且每次出片都多一次有损编码（画面越改越糊）。片头只有 1.2s，编它不到 1 秒。
    ts = _timescale(cfg, src)
    head = work / "head.mp4"
    head_cmd = [cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
                "-loop", "1", "-framerate", str(shape["fps"]), "-t", f"{seconds:.3f}",
                "-i", str(still)]
    if shape["has_audio"]:
        head_cmd += ["-f", "lavfi", "-t", f"{seconds:.3f}", "-i",
                     "anullsrc=r=48000:cl=stereo",
                     "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]
    head_cmd += ["-vf", still_vf, "-c:v", "libx264",
                 "-crf", str(cfg["render"]["crf_final"]),
                 "-preset", cfg["render"]["preset"], "-pix_fmt", "yuv420p"]
    if ts:
        head_cmd += ["-video_track_timescale", str(ts)]
    _run(head_cmd + [str(head)])

    lst = work / "head_concat.txt"
    lst.write_text("".join(f"file '{p}'\n" for p in
                           (head.resolve().as_posix(), Path(src).resolve().as_posix())),
                   encoding="utf-8")
    tmp = work / "with_head.mp4"
    # 画面和声音都只拼不编：片头 1.2s 是静音，AAC 帧边界最多多出 ~21ms 静音，
    # 落在静音里听不出来；换成重编整条音轨要 2.4s（182s 片子），不值。
    _run([cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
          "-f", "concat", "-safe", "0", "-i", str(lst),
          "-c", "copy", "-movflags", "+faststart", str(tmp)])

    # 字幕跟着画面一起后移，否则封面这两秒会把整条字幕顶到画面外面去。
    # 先写临时文件、两边都成了才落盘：贴帧失败时字幕不能自己先移过去。
    tmp_srt = work / "with_head.srt"
    if src_srt.exists():
        cue_list = subtitle.shift(subtitle.read_srt(src_srt), seconds)
        subtitle.write_srt(cue_list, tmp_srt)

    tmp.replace(video)
    if tmp_srt.exists():
        tmp_srt.replace(srt)
    try:
        new = video.stat()
        mark.write_text(json.dumps({"final_mtime_ns": new.st_mtime_ns,
                                    "final_size": new.st_size,
                                    "head_seconds": seconds}), encoding="utf-8")
    except OSError:
        pass
    return video


def resolve_head(cfg: dict, head_seconds: float | None, no_head: bool) -> float:
    """封面贴到第一帧的时长：命令行 > config.cover.head_seconds；--no-head 一律关掉。"""
    if no_head:
        return 0.0
    if head_seconds is None:
        head_seconds = (cfg.get("cover") or {}).get("head_seconds") or 0
    return max(0.0, float(head_seconds))


def main() -> None:
    ap = argparse.ArgumentParser(description="从成片抽帧做封面")
    ap.add_argument("video", type=Path)
    ap.add_argument("--edit-dir", type=Path, default=None)
    ap.add_argument("--topic", default="")
    ap.add_argument("--title", default="")
    ap.add_argument("--frame-at", type=float, default=None, help="指定取帧时间（秒）")
    ap.add_argument("--source", default=None,
                    help="抽帧来源，默认用传入的成片；给了未烧字幕的画面就抽那个")
    ap.add_argument("--out", default="cover.jpg")
    ap.add_argument("--font", default="", help="封面标题字体名，留空用默认粗黑")
    ap.add_argument("--head-seconds", type=float, default=None,
                    help="把封面贴到成片第一帧的时长，0 = 只出 cover.jpg 不动片子；"
                         "默认取 config.cover.head_seconds")
    ap.add_argument("--no-head", action="store_true", help="只出 cover.jpg，不改成片")
    args = ap.parse_args()

    cfg = config.load()
    config.require_binaries(cfg)
    video = args.video.resolve()
    frame_src = Path(args.source).resolve() if args.source else video
    edit = (args.edit_dir or video.parent).resolve()
    work = edit / ".work" / "frames"
    head = resolve_head(cfg, args.head_seconds, args.no_head)

    # 画面构成没变（edl.json 逐字节相同）就直接用上次那张封面和标题：
    # 改一条字幕再出片，不该重抽 8 帧、也不该让模型再起一个新标题
    # （每次重新起标题，同一份片子两回出片会得到不同的封面，那不是缓存问题，是缺陷）。
    ckey = _cover_key(cfg, edit, args, head)
    cmark = edit / ".work" / "cover_cache.json"
    if ckey and (edit / args.out).exists():
        try:
            cached = json.loads(cmark.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            cached = {}
        if cached.get("key") == ckey:
            print(f"封面沿用上次的（{args.out}）：画面构成没变，不重抽帧、不重起标题", flush=True)
            if head > 0:
                prepend_cover(cfg, video, edit / args.out, head)
            return

    if args.frame_at is not None:
        p = work / "frame_fixed.jpg"
        work.mkdir(parents=True, exist_ok=True)
        _run([cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
              "-ss", f"{args.frame_at:.3f}", "-i", str(frame_src), "-frames:v", "1",
              "-q:v", "2", str(p)])
        frames = [(args.frame_at, p)]
        ranked: list[dict] = []
        at, chosen = args.frame_at, p
    else:
        frames = sample_frames(cfg, frame_src, work)
        at, chosen, ranked = pick_frame(frames)

    if args.title.strip():
        info = {"title": _clean_title(args.title), "alternatives": []}
    else:
        info = auto_title(cfg, args.topic)

    print(f"取帧 {at:.2f}s（{chosen.name}）", flush=True)
    if ranked:
        print("候选：" + ", ".join(f"{r['at']}s={r['score']}" for r in ranked[:4]), flush=True)
    print(f"标题：{info['title']}", flush=True)

    out = compose(chosen, info["title"], edit / args.out, args.font)

    print(f"→ {out.name}", flush=True)
    if head > 0:
        prepend_cover(cfg, video, out, head)
        print(f"封面已贴到第一帧：+{head:.1f}s，字幕同步后移（原片备份在 .work/{video.stem}.body.mp4）",
              flush=True)

    (edit / "cover.json").write_text(json.dumps(
        {"title": info["title"], "alternatives": info.get("alternatives", []),
         "frame_at": round(at, 3), "frame": chosen.name, "candidates": ranked,
         "head_seconds": head},
        ensure_ascii=False, indent=1), encoding="utf-8")
    if ckey:
        try:
            cmark.parent.mkdir(parents=True, exist_ok=True)
            cmark.write_text(json.dumps({"key": ckey, "title": info["title"]},
                                        ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main())
