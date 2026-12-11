"""把已经剪好的片段拼成一条：统一画布 → 音量对齐 → 字幕平移 → 出片。

对应「每条素材都用单文件流程剪好，最后合并」这种用法。它**不做剪辑判断**，
只负责拼装：判断仍然在 plan.py 里，成片编码/字幕烧录/响度归一仍然在 render.py 里。
所以这里只多两件事：给每段算一个音量补偿，把每段自带字幕的时间码往后挪。

用法：
    python assemble.py assembly.json --out final.mp4
    python assemble.py assembly.json --music bgm.mp3

assembly.json（路径相对该 json 所在目录）：
    {
      "canvas": {"width": 720, "height": 1280, "fps": 30},   // 可省，默认取第一条
      "clips": ["a.mp4", {"path": "b.mp4", "srt": "b.srt"}],  // srt 可省，自动找
      "music": "bgm.mp3",       // 可省
      "burn_subs": true,        // 可省，默认 true
      "out": "final.mp4"        // 可省，默认在 json 同目录
    }
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import config  # noqa: E402
import degrade  # noqa: E402
import probe   # noqa: E402
import render  # noqa: E402
import subtitle  # noqa: E402

AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}


def plan_gains(means: list[float | None], lo: float = -12.0, hi: float = 12.0) -> list[float]:
    """以各片段 mean_volume 的中位数为目标，算每条的补偿量。

    用中位数不用平均值：一条特别响的素材不该把整条片子拉低。
    上下限防的是「拿一条接近静音的片段把底噪放大 20dB」。上限取 12 而不是 6：
    实测两条成片差 8dB 很常见，截在 6 的话接缝处还差 2dB，等于没对齐。
    """
    valid = [m for m in means if m is not None]
    if not valid:
        return [0.0] * len(means)
    target = statistics.median(valid)
    return [0.0 if m is None else max(lo, min(hi, target - m)) for m in means]


def find_srt(video: Path) -> Path | None:
    """片段自带的字幕。只认同名 srt——按目录里「随便哪个 srt」去猜会踩到一个坑：
    输出目录和片段同目录时，会读到上一次拼片刚写出的 final.srt，字幕被二次平移。
    字幕文件不同名就在 assembly.json 里显式写 `srt` 字段。
    """
    cand = video.with_suffix(".srt")
    return cand if cand.is_file() else None


def load_assembly(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    base = path.parent
    clips = []
    for item in data.get("clips") or []:
        if isinstance(item, str):
            item = {"path": item}
        v = Path(item["path"])
        v = v if v.is_absolute() else base / v
        srt = item.get("srt")
        srt_path = (base / srt) if srt and not Path(srt).is_absolute() else (Path(srt) if srt else None)
        clips.append({"path": v.resolve(), "srt": srt_path.resolve() if srt_path else None})
    if not clips:
        raise SystemExit(f"{path.name} 里没有 clips")
    music = data.get("music")
    out = Path(data.get("out") or "final.mp4")
    return {
        "canvas": data.get("canvas") or None,
        "clips": clips,
        "music": str((base / music) if music and not Path(music).is_absolute() else music) if music else None,
        "burn_subs": bool(data.get("burn_subs", True)),
        "out": (out if out.is_absolute() else base / out).resolve(),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="把已剪好的片段拼成一条")
    ap.add_argument("assembly", type=Path, help="assembly.json")
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--music", default=None, help="覆盖 assembly.json 里的 music")
    ap.add_argument("--no-subs", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="只打印分段和字幕，不出片")
    args = ap.parse_args()

    cfg = config.load()
    config.require_binaries(cfg)
    spec = load_assembly(args.assembly.resolve())
    out = (args.out or spec["out"]).resolve()

    infos = [probe.probe(cfg, c["path"], light=True) for c in spec["clips"]]
    for c, i in zip(spec["clips"], infos):
        print(f"{c['path'].name}  {i['width']}x{i['height']} {i['fps']:.0f}fps "
              f"{i['duration']:.2f}s 音轨={i['audio_tracks']}")
        if i["audio_tracks"] == 0:
            raise SystemExit(f"{c['path'].name} 没有音轨。拼片要求每条都有音轨"
                             "（没有就先用 render.py 出片，它会统一响度并保证有音轨）")

    canvas = spec["canvas"] or {"width": infos[0]["width"], "height": infos[0]["height"],
                                "fps": round(infos[0]["fps"] or 30)}
    w = int(canvas["width"]) - int(canvas["width"]) % 2
    h = int(canvas["height"]) - int(canvas["height"]) % 2
    print(f"画布 {w}x{h} @ {min(60, max(24, round(float(canvas.get('fps') or 30))))}fps")

    means = [probe.mean_volume(cfg, c["path"]) for c in spec["clips"]]
    gains = plan_gains(means)
    print("音量对齐：" + ", ".join(f"{c['path'].name} {g:+.1f}dB"
                                  for c, g in zip(spec["clips"], gains)))
    for c, g in zip(spec["clips"], gains):
        if abs(g) >= 12.0 - 1e-6:
            print(f"  [注意] {c['path'].name} 已补到 {g:+.0f}dB 上限，"
                  f"这条录音电平明显偏{'低' if g > 0 else '高'}")
            degrade.note("assemble.gain_capped",
                         f"{c['path'].name} 音量补偿已到 {g:+.0f}dB 上限，"
                         "与其它段的响度仍可能有差")

    segments: list[dict] = []
    cues: list[dict] = []
    offset = 0.0
    for c, info, gain in zip(spec["clips"], infos, gains):
        segments.append({"source": str(c["path"]), "start": 0.0,
                         "end": round(info["duration"], 3), "gain_db": gain})
        srt = c["srt"] or find_srt(c["path"])
        if srt:
            got = subtitle.shift(subtitle.read_srt(srt), offset)
            cues += got
            print(f"  字幕 {srt.name}  {len(got)} 条  起点 +{offset:.2f}s")
        else:
            print(f"  [注意] {c['path'].name} 没找到字幕，这一段不会烧字")
            degrade.note("assemble.missing_srt",
                         f"{c['path'].name} 没找到同名 .srt，这一段没有字幕")
        offset += info["duration"]

    edl = {"canvas": {"width": w, "height": h, "fps": canvas.get("fps") or 30},
           "segments": segments}
    music = args.music or spec["music"]
    with_subs = spec["burn_subs"] and not args.no_subs

    if not args.dry_run:
        out.parent.mkdir(parents=True, exist_ok=True)
        # 留一份实际用的清单，事后不用翻 json 反推「到底拼了哪几段」
        (out.parent / f"{out.stem}.edl.json").write_text(
            json.dumps(edl, ensure_ascii=False, indent=2), encoding="utf-8")

    render.render(cfg, edl, {"words": []}, out, music, with_subs, None,
                  args.dry_run, cues_override=cues)
    if not args.dry_run:
        print(f"完成：{out}")


if __name__ == "__main__":
    main()
