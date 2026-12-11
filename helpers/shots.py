"""给素材建视觉索引：镜头切分 → 抽帧 → 视觉打标签 → 写 clip.json。

索引是编排器的输入（P2），所以只产「这条素材有什么、哪段能用」，
不做删除判断、不动视频本身。一份素材一个 json，和素材同目录同名。

    python shots.py D:/素材/clip_07.mp4            # 写 clip_07.json
    python shots.py D:/素材/clip_07.mp4 --force     # 忽略缓存重建

缓存：json 里记了源文件的大小与修改时间，没变就直接跳过（重跑不重新请求模型）。
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import config  # noqa: E402
import degrade  # noqa: E402
import llm     # noqa: E402
import probe   # noqa: E402

SCENE_THRESHOLD = 0.3     # ffmpeg scene 分数，0.3 对硬切够用，淡入淡出会漏（先接受）
MIN_SHOT = 0.4            # 比这更短的段基本是淡入帧/闪白，并进邻段，否则会切出 0.1s 的碎片
BATCH = 6                 # 一次喂给视觉模型的帧数（实测 6 帧 4.4s，8 帧收益不大）
FRAME_W = 480             # 抽帧宽度。索引只判内容，不需要原分辨率


def scene_cuts(cfg: dict, video: Path, threshold: float = SCENE_THRESHOLD) -> list[float]:
    """硬切点时间列表。解析 showinfo 的 pts_time，零新依赖。"""
    r = subprocess.run(
        [cfg["ffmpeg"], "-hide_banner", "-nostats", "-i", str(video),
         "-vf", f"select='gt(scene,{threshold})',showinfo", "-an", "-f", "null", "-"],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise SystemExit(f"镜头切分失败：{r.stderr[-600:]}")
    return [float(x) for x in re.findall(r"pts_time:([\d.]+)", r.stderr)]


def shots_from_cuts(cuts: list[float], duration: float, min_len: float = MIN_SHOT) -> list[dict]:
    """切点 → 镜头区间。太短的段并进邻段：0.1s 的淡入帧单独成一镜没有意义。"""
    bounds = [0.0] + [c for c in cuts if 0.0 < c < duration] + [duration]
    shots: list[dict] = []
    for a, b in zip(bounds, bounds[1:]):
        if b - a < 1e-3:
            continue
        if shots and (b - a) < min_len:
            shots[-1]["end"] = round(b, 3)
        else:
            shots.append({"start": round(a, 3), "end": round(b, 3)})
    # 首段太短时没有「上一段」可并，改成并进下一段
    if len(shots) > 1 and shots[0]["end"] - shots[0]["start"] < min_len:
        shots[1]["start"] = shots[0]["start"]
        shots.pop(0)
    return shots


def grab_frame(cfg: dict, video: Path, at: float, dest: Path, width: int = FRAME_W) -> bool:
    r = subprocess.run(
        [cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
         "-ss", f"{at:.3f}", "-i", str(video), "-frames:v", "1",
         "-vf", f"scale={width}:-2", "-q:v", "4", str(dest)],
        capture_output=True)
    return r.returncode == 0 and dest.exists() and dest.stat().st_size > 0


TAG_PROMPT = """这是同一条短视频里的 {n} 帧，按顺序编号 0~{last}。逐帧回答：
- tags: 3~5 个短标签（场景/景别/主体/动作/光线），每个 2~6 字
- usable: 这帧能不能直接用（人脸糊了、纯转场、大面积空白、手指挡镜头 → false）
- reason: 一句话说明；usable=false 时必须写清原因
- ocr: 画面里能读到的文字，没有就给空字符串
只输出 JSON，不要解释：
{{"shots":[{{"idx":0,"tags":["室内","人物特写"],"usable":true,"reason":"","ocr":""}}]}}"""

SUMMARY_PROMPT = """下面是一条短视频按镜头切出来的清单（序号 | 起止秒 | 标签）。判断这条素材整体是什么、适合放在成片的哪个位置。
- topic: 一句话说清这段在讲什么（不超过 20 字）
- role: 从 hook / body / broll / transition / ending 里选一个
- notable: 值得记住的画面特征（不超过 20 字，没有就空字符串）
只输出 JSON：{{"topic":"","role":"body","notable":""}}
{shots}"""


def tag_batch(cfg: dict, frames: list[Path]) -> list[dict]:
    """一批帧 → 每帧的标签。失败返回空列表，由调用方标成「未知」。"""
    images = [base64.b64encode(p.read_bytes()).decode() for p in frames]
    n = len(images)
    msgs = [{"role": "user", "content": TAG_PROMPT.format(n=n, last=n - 1), "images": images}]
    try:
        data = llm.chat_json(cfg, msgs)
    except Exception as e:  # noqa: BLE001 - 视觉失败不该让整条索引作废
        print(f"  [warn] 视觉打标签失败：{type(e).__name__}: {str(e)[:120]}")
        degrade.note("shots.tag_unavailable",
                     f"这段镜头没打上标签（{type(e).__name__}），编排器只能按时长挑")
        return []
    got = data.get("shots") or []
    # 按位置回填：模型的 idx 偶尔从 1 开始或跳号，位置才是稳的
    out: list[dict] = []
    for i in range(n):
        item = next((s for s in got if s.get("idx") == i), None) or (got[i] if i < len(got) else None)
        out.append(item or {})
    return out


def summarize(cfg: dict, shots: list[dict]) -> dict:
    table = "\n".join(
        f"{i} | {s['start']:.1f}-{s['end']:.1f} | {'/'.join(s.get('tags') or [])}"
        for i, s in enumerate(shots))
    try:
        data = llm.chat_json(cfg, [{"role": "user", "content": SUMMARY_PROMPT.format(shots=table)}])
    except Exception as e:  # noqa: BLE001
        print(f"  [warn] 汇总失败，留空：{type(e).__name__}: {str(e)[:120]}")
        return {"topic": "", "role": "body", "notable": ""}
    role = str(data.get("role") or "body").strip()
    if role not in ("hook", "body", "broll", "transition", "ending"):
        role = "body"
    return {"topic": str(data.get("topic") or "").strip(),
            "role": role,
            "notable": str(data.get("notable") or "").strip()}


def is_fresh(out: Path, video: Path) -> bool:
    """源文件没动过就直接用旧索引。改内容/换文件后会自动重建。"""
    if not out.exists():
        return False
    try:
        old = json.loads(out.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    st = video.stat()
    return old.get("source_size") == st.st_size and abs(
        float(old.get("source_mtime") or 0) - st.st_mtime) < 1.0


def build(cfg: dict, video: Path, out: Path, force: bool = False) -> dict:
    info = probe.probe(cfg, video, light=True)
    if is_fresh(out, video) and not force:
        print(f"{out.name} 已是最新，跳过（要重建加 --force）")
        return json.loads(out.read_text(encoding="utf-8"))

    duration = info["duration"]
    cuts = scene_cuts(cfg, video)
    shots = shots_from_cuts(cuts, duration)
    print(f"{video.name}  {duration:.2f}s  {info['width']}x{info['height']}  "
          f"切点 {len(cuts)} 个 → {len(shots)} 个镜头")

    work = out.parent / ".shots"
    work.mkdir(parents=True, exist_ok=True)
    for i, s in enumerate(shots):
        mid = (s["start"] + s["end"]) / 2
        f = work / f"{out.stem}_{i:03d}.jpg"
        if grab_frame(cfg, video, mid, f):
            s["_frame"] = f
        else:
            print(f"  [warn] 第 {i} 个镜头抽帧失败（{mid:.2f}s）")

    for k in range(0, len(shots), BATCH):
        chunk = shots[k:k + BATCH]
        frames = [s["_frame"] for s in chunk if s.get("_frame")]
        if not frames:
            continue
        got = tag_batch(cfg, frames)
        print(f"  标签 {k + 1}-{k + len(chunk)} / {len(shots)}  "
              f"{'失败' if not got else 'ok'}", flush=True)
        j = 0
        for s in chunk:
            if not s.get("_frame"):
                s.update(tags=[], usable=None, reason="抽帧失败", ocr="")
                continue
            item = got[j] if j < len(got) else {}
            j += 1
            tags = item.get("tags") or []
            s.update(tags=[str(t).strip() for t in tags if str(t).strip()][:6],
                     usable=item.get("usable") if isinstance(item.get("usable"), bool) else None,
                     reason=str(item.get("reason") or "").strip(),
                     ocr=str(item.get("ocr") or "").strip())

    for s in shots:
        s.pop("_frame", None)
    # 帧只在打标签时有用，留着就是往素材目录堆垃圾
    shutil.rmtree(work, ignore_errors=True)

    data = {
        "source": str(video),
        "duration": round(duration, 3),
        "width": info["width"], "height": info["height"], "fps": info["fps"],
        # 有人声/有效人声占比要等转写，P1 只量电平
        "audio": {"rms_dbfs": probe.mean_volume(cfg, video)},
        "shots": shots,
        "phrases": [],
        "summary": summarize(cfg, shots),
        # 缓存判据，不是内容
        "source_size": video.stat().st_size,
        "source_mtime": round(video.stat().st_mtime, 3),
    }
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"→ {out}  usable {sum(1 for s in shots if s['usable'])}/{len(shots)}"
          f"  ocr {sum(1 for s in shots if s['ocr'])} 条")
    return data


def main() -> None:
    ap = argparse.ArgumentParser(description="给素材建视觉索引")
    ap.add_argument("videos", nargs="+", type=Path)
    ap.add_argument("--out", type=Path, default=None, help="只给一条素材时可用；默认同名 .json")
    ap.add_argument("--force", action="store_true", help="忽略缓存重建")
    args = ap.parse_args()

    cfg = config.load()
    config.require_binaries(cfg)
    for v in args.videos:
        v = v.resolve()
        if not v.exists():
            raise SystemExit(f"素材不存在：{v}")
        out = args.out.resolve() if (args.out and len(args.videos) == 1) else v.with_suffix(".json")
        build(cfg, v, out, args.force)


if __name__ == "__main__":
    main()
