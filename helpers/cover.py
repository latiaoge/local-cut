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

# 提示词里**不许出现任何具体素材词**（产品名、物体名、「自动剪辑」这类示范短语）。
# P21 的旁白示范让模型在静物素材上抄出「鸽子」，这里同一个病：第一版规则写了
# 「主题写 LOCAL CUT 就不要写成本地部署」，结果主题换成「拖延症的危害」时，
# 模型照样从提示词里捡走 LOCAL CUT / 本地部署 / 自动剪辑，拼出
# 「拖延症让你错过自动剪辑」——连短提示词做对照才看出来。
# 所以规则只描述「该怎么做」，一个例子都不给；跑题由 off_topic() 兜。
TITLE_PROMPT = """主题：{topic}
给这条短视频起一个封面标题，用来当封面大字。
要求：
1. 6~9 个字，超过 10 个字作废（封面只有一行，字多了就小到看不清）
2. 直接说人话，具体、有信息，不要「震惊」「必看」「YYDS」这类标题党套话
3. 标题用中文写。主题里的英文名、型号原样夹在标题里可以，但不能整条标题只有它；
   主题说的那件事（在做什么、有什么用、有什么后果）必须写出来
4. 标题里的每个词都得是主题里有的，不许从别处拿词
5. 不加书名号、不加引号、不加标点
输出 JSON：{"title": "标题", "alternatives": ["备选1", "备选2"]}
只输出 JSON。"""


def off_topic(topic: str, title: str) -> str:
    """标题跟主题对不上就返回原因，对得上返回空串。

    只比字面、不比语义，所以换任何素材都成立。主题有中文时判三条：

      · 标题一个汉字都没有 → 它只抄了产品名。实测这一单模型给过
        「LOCAL CUT AI」，封面压上这一行，等于没说这条片子讲什么；
      · 标题里的英文词在主题里没有 → 那个词是从别处来的。这一条抓的是
        主题外的专有名词（别的片子的产品名、型号）混进标题；
      · 标题的汉字跟主题的汉字没有一个相邻两字相同 → 换了套说法，跑了。
        实测「本地部署 AI」对「LOCAL CUT AI自动剪辑演示」就是零片：
        LOCAL 被意译成「本地」，而这条片子的信息量在「自动剪辑演示」上。

    不加「比例要到多少」这类阈值：同义改写天然命中少，「拖延症导致工作延误」
    对「拖延症的危害」只有两片（20%），那是个好标题，不该被换掉。
    真正的防线在提示词——示范词会让模型直接抄进正文（见 TITLE_PROMPT 注释）。

    主题没有中文时一条都不判：纯英文主题的标题本来就该是英文。
    """
    cn_topic = "".join(re.findall(r"[\u4e00-\u9fff]+", topic or ""))
    if len(cn_topic) < 2:
        return ""
    if not re.search(r"[\u4e00-\u9fff]", title or ""):
        return "标题里没有一个汉字，只抄了产品名"

    known = {w.lower() for w in re.findall(r"[A-Za-z]{2,}", topic or "")}
    for w in re.findall(r"[A-Za-z]{2,}", title or ""):
        if w.lower() not in known:
            return f"标题里的「{w}」主题里没有"

    cn_title = "".join(re.findall(r"[\u4e00-\u9fff]+", title or ""))
    if len(cn_title) < 2:
        return ""
    grams = {cn_title[i:i + 2] for i in range(len(cn_title) - 1)}
    hit = grams & {cn_topic[i:i + 2] for i in range(len(cn_topic) - 1)}
    return "" if hit else "跟主题没有一个共同的字"


def _from_topic(topic: str) -> str:
    """模型两轮都跑题时，直接用主题当标题（放不下才截一段）。

    主题往往本来就是一句能当标题的话（「孩子要不要上补习班」），丢掉半句反而
    要走样。整行放不下（超过 13 个字宽）才退一步，取最长的一段连续汉字——
    「LOCAL CUT AI自动剪辑演示」放得下就原样用，放不下的长句才只剩「自动剪辑演示」。
    """
    s = re.sub(r"[（(][^）)]*[）)]", "", topic or "")
    s = re.sub(r"[，,、；;]+", " ", s).strip()
    # 英文和汉字之间补一个空格：「AI自动剪辑」挤在一起看不清边界
    s = re.sub(r"(?<=[A-Za-z0-9])(?=[\u4e00-\u9fff])", " ", s)
    s = re.sub(r"(?<=[\u4e00-\u9fff])(?=[A-Za-z0-9])", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if _fits_title(s):
        return s
    runs = re.findall(r"[\u4e00-\u9fff]{2,}", s)
    if runs:
        t = max(runs, key=len)
        # 还是放不下就从头上砍字、留结尾：一句话的重点通常在后面
        # （「一场关于…的长谈」砍成「孩子到底该不该上补习班」，而不是「一场关于…」）
        while t and _width(t) > 13.0:
            t = t[1:]
        return t[:TITLE_MAX].strip()
    words = re.findall(r"[A-Za-z][A-Za-z0-9]*", s)
    return words[0][:TITLE_MAX] if words else ""


def _width(text: str) -> float:
    """封面一行的视觉宽度，以汉字为单位：一个汉字 1，一个拉丁字母 0.55，空格 0.3。

    按字符数算会把「LOCAL CUT AI 自动剪辑演示」当成 15 个字而丢掉——它其实是
    12.6 个汉字宽（其中一半是窄的字母），1280 宽的封面放得下，字号还有 91px。
    """
    w = 0.0
    for c in text:
        if "\u4e00" <= c <= "\u9fff":
            w += 1.0
        elif c == " ":
            w += 0.3
        else:
            w += 0.55
    return w


def _fits_title(text: str) -> bool:
    """这一行上封面会不会小到看不清：中文最多 10 个字，整行不超过 13 个字宽。

    英文名可以额外带上（它不是「字数」，是产品名），但整行宽度仍要收住。
    纯中文 11 个字（「电火灶真实使用效果展示」）照样拒——那是真写长了。
    """
    if len(re.findall(r"[\u4e00-\u9fff]", text)) > 10:
        return False
    return 4 <= _width(text) <= 13.0


def _pick_short(title: str, alternatives: list[str], topic: str = "") -> str:
    """从主标题和备选里挑一条：先得贴主题，再看这一行上封面放不放得下。

    以前只按字符数挑：这次那单 3 个候选里「本地部署 AI」正好 8 个字符宽，
    被当成最合适的那条选中——它跟主题没有一个共同的字。
    """
    cands = [c for c in [title, *alternatives] if _fits_title(c) and not off_topic(topic, c)]
    return min(cands, key=lambda c: abs(_width(c) - 8)) if cands else ""


def auto_title(cfg: dict, topic: str, want: str = "") -> dict:
    """起封面标题。want 是用户写在主题框里的要求（「标题要短」），只影响这一版怎么起。

    两轮：第一轮按主题起，第二轮带上第一版的具体毛病（太长 / 跑题分开说，
    只说「太长了」，跑题的那版照样跑题）。两轮都不合格就不用模型那句，
    改从主题里取一段现成的字——封面是这张片子的门面，不许跑题。
    """
    base = TITLE_PROMPT.replace("{topic}", topic or "通用短视频")
    if want.strip():
        # 放在要求清单后面：模型看的是「6~9 个字」，用户的话不能把它顶掉，
        # 所以明写「仍然要满足上面那条」，字数超了照样作废。
        base += f"\n6. 用户另外交代：{want.strip()}（照做，但仍然是 6~9 个字）"

    prompt = base
    prev = ""
    for _ in (0, 1):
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
        short = _pick_short(title, alts, topic)
        if short:
            return {"title": short, "alternatives": alts}

        why = []
        if len(title) > TITLE_MAX:
            why.append(f"{len(title)} 个字，太长")
        bad = off_topic(topic, title)
        if bad:
            why.append(bad)
        prev = title or prev
        prompt = (base + f"\n\n上一版是「{title}」，"
                  + "；".join(why or ["长度或内容不合格"])
                  + "。按主题重写，标题和备选都不超过 10 个字。")

    fallback = _from_topic(topic)
    if not fallback:
        raise SystemExit("模型没给出可用标题，请用 --title 指定")
    degrade.note("cover.title_off_topic",
                 f"模型两轮给的封面标题（「{prev}」）都跟主题「{topic.strip()}」对不上，"
                 f"这一版封面直接用主题里的「{fallback}」")
    return {"title": fallback, "alternatives": [], "from_topic": True}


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
    # ffprobe 的 csv 输出带尾逗号（`1/90000,`）。早先直接 partition("/") 拿到的是
    # `90000,`，int() 抛 ValueError → 这里一直返回 0 → 片头按 mp4 默认的 1/15360 编码，
    # 和正片的 1/90000 对不上：`-c copy` 拼完时间戳被按错的基解释，83.5s 的片子
    # 出成 251.6s、5fps（1.2~7.05s 一个帧都没有）、关键帧隔 49s。
    raw = (r.stdout or "").strip().split(",")[0].strip()
    _, _, den = raw.partition("/")
    try:
        return int(den)
    except ValueError:
        return 0


def _duration(cfg: dict, video: Path) -> float:
    """容器时长（秒）。读不出来算 0，让调用方自己决定要不要当真。"""
    r = subprocess.run([cfg["ffprobe"], "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=nw=1:nk=1", str(video)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        return float((r.stdout or "").strip())
    except ValueError:
        return 0.0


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
        "want": (getattr(args, "want", "") or "").strip(),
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

    # 拼完核一遍时长。两段视频轨的 time_base 不一致时 `-c copy` 不会报错，
    # 只是把时间戳按错的基解释，整条片子被拉长几倍还掉到个位数帧率。
    # 这种片子能播、能上传、体检也只看得出「时长差 +208s」，最容易当成成品交出去——
    # 宁可在这一步失败，也不写进 final.mp4。
    want = seconds + _duration(cfg, src)
    got = _duration(cfg, tmp)
    if got and want and abs(got - want) > 0.5:
        raise SystemExit(f"拼封面后时长不对：期望 {want:.2f}s，实际 {got:.2f}s"
                         f"（片头 time_base 1/{ts or 15360} 跟正片没对上）")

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
    ap.add_argument("--want", default="",
                    help="主题框里写的要求原话（「标题要短」），起标题时照做")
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
        stale = ""
        if cached.get("key") == ckey and not args.title.strip():
            # 缓存里的标题也要过一遍跑题判据：上一版就是错的（「本地部署 AI」），
            # 重跑时不能因为画面没变就把那行字抄回来
            stale = off_topic(args.topic, cached.get("title") or "")
        if cached.get("key") == ckey and not stale:
            print(f"封面沿用上次的（{args.out}）：画面构成没变，不重抽帧、不重起标题", flush=True)
            if head > 0:
                prepend_cover(cfg, video, edit / args.out, head)
            return
        if stale:
            print(f"封面缓存作废：上次的标题「{cached.get('title')}」{stale}，这一版重新起", flush=True)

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
        info = auto_title(cfg, args.topic, args.want)

    print(f"取帧 {at:.2f}s（{chosen.name}）", flush=True)
    if ranked:
        print("候选：" + ", ".join(f"{r['at']}s={r['score']}" for r in ranked[:4]), flush=True)
    print(f"标题：{info['title']}"
          + ("（模型那两版跑题了，按主题取的）" if info.get("from_topic") else ""), flush=True)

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
