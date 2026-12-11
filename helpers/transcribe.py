"""本地转录：faster-whisper（CPU / int8）→ 逐词时间戳 JSON。

输出结构与 ElevenLabs Scribe 对齐，下游字幕与剪辑只认 words[]：
    {"text": "...", "language": "zh", "words": [{"text","start","end","type"}], "phrases": [...]}

缓存：<edit>/transcripts/<stem>.json 已存在则直接复用，除非加 --force。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import config

CJK = ("zh", "ja", "ko")


def extract_audio(cfg: dict, video: Path, dest: Path) -> None:
    cmd = [cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
           "-i", str(video), "-map", "0:a:0", "-vn",
           "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(dest)]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise SystemExit(f"抽音轨失败：{r.stderr[:400]}")


def _join(words: list[str], lang: str) -> str:
    return "".join(words) if lang in CJK else " ".join(w for w in words if w.strip())


def _merge(spans: list[tuple[float, float]], tol: float = 0.2) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for a, b in sorted(spans):
        if out and a - out[-1][1] <= tol:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def subtract(spans: list[tuple[float, float]],
             holes: list[tuple[float, float]]) -> list[tuple[float, float]]:
    out = []
    for a, b in spans:
        cur = [(a, b)]
        for ha, hb in holes:
            nxt = []
            for x, y in cur:
                if hb <= x or ha >= y:
                    nxt.append((x, y))
                else:
                    if ha > x:
                        nxt.append((x, ha))
                    if hb < y:
                        nxt.append((hb, y))
            cur = nxt
        out.extend(cur)
    return sorted(out)


def find_gaps(cfg: dict, wav: Path, words: list[dict], duration: float,
              noise_db: float = -32.0, min_gap: float = 1.0) -> list[dict]:
    """找出「明明有声音，却没转出字」的区间。

    faster-whisper 碰上重叠人声、画外人插话、笑声时会整段丢弃，只留几个残字
    （实测一条 44s 素材里 21.4-30.8 连续有人说话，词表里只有「投」「哎」）。
    剪辑侧必须知道这些黑洞存在，否则会把它们当正常正片留下。
    """
    r = subprocess.run([cfg["ffmpeg"], "-hide_banner", "-nostats", "-i", str(wav),
                        "-af", f"silencedetect=noise={noise_db}dB:d=0.35", "-f", "null", "-"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    silence: list[tuple[float, float]] = []
    start = None
    for line in r.stderr.splitlines():
        m = re.search(r"silence_start:\s*(-?\d+(?:\.\d+)?)", line)
        if m:
            start = max(0.0, float(m.group(1)))
        m = re.search(r"silence_end:\s*(-?\d+(?:\.\d+)?)", line)
        if m and start is not None:
            silence.append((start, float(m.group(1))))
            start = None
    if start is not None:
        silence.append((start, duration))
    if not silence:
        return []

    speech = subtract([(0.0, duration)], _merge(silence, 0.0))
    covered = _merge([(w["start"], w["end"]) for w in words])
    return [{"start": round(a, 3), "end": round(b, 3), "dur": round(b - a, 2)}
            for a, b in subtract(speech, covered) if b - a >= min_gap]


def run(cfg: dict, video: Path, edit_dir: Path, force: bool = False,
        language: str | None = None, model_size: str | None = None) -> Path:
    tdir = edit_dir / "transcripts"
    tdir.mkdir(parents=True, exist_ok=True)
    out = tdir / f"{video.stem}.json"
    if out.exists() and not force:
        cached = json.loads(out.read_text(encoding="utf-8"))
        if "gaps" in cached:
            print(f"cached: {out.name}")
            return out
        # 老缓存没有黑洞信息，直接复用会让剪辑侧的检测悄悄失效，重跑一遍
        print(f"缓存缺少 gaps 字段，重新转录：{out.name}")

    asr = cfg["asr"]
    language = language or asr["language"]
    model_size = model_size or asr["model"]

    # model 可以是本地目录（离线，推荐），也可以是 small/medium 这类名字（首次会下载）
    model_ref = str(Path(model_size)) if Path(model_size).exists() else model_size
    if not Path(model_size).exists():
        os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    from faster_whisper import WhisperModel

    t0 = time.time()
    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / "a.wav"
        print(f"  extracting audio: {video.name}", flush=True)
        extract_audio(cfg, video, wav)

        print(f"  loading model: {model_ref} ({asr['device']}/{asr['compute_type']})", flush=True)
        model = WhisperModel(model_ref, device=asr["device"], compute_type=asr["compute_type"])
        # 中文引导语：不加的话同一段音频会随机吐繁体（实测同一素材一次简体、
        # 一次「其實/意見」）。加一句简体口语引导后稳定出简体，且不改变内容。
        # auto 语言时不加，免得把英文素材往中文带。
        prompt = asr.get("initial_prompt") or ""
        if language == "auto":
            prompt = ""
        segments, info = model.transcribe(
            str(wav),
            language=None if language == "auto" else language,
            beam_size=asr["beam_size"],
            word_timestamps=True,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 300},
            condition_on_previous_text=False,
            initial_prompt=prompt or None,
        )

        lang = info.language
        words: list[dict] = []
        phrases: list[dict] = []
        # 进度按「已处理到第几秒音频」算。segments 是生成器，一小时的素材要跑十几分钟，
        # 不给这个前缀外面只能干等（实测进度条卡在 20% 整整 21 分钟）。
        total_dur = info.duration or 0.0
        next_report = 0.0
        for seg in segments:
            if total_dur > 0 and seg.end >= next_report:
                print(f"[progress] transcribe {seg.end / total_dur * 100:.1f}", flush=True)
                next_report = seg.end + 15.0      # 每 15 秒音频报一次，别刷屏
            seg_words = []
            for w in (seg.words or []):
                txt = w.word.strip()
                if not txt:
                    continue
                words.append({"text": txt, "start": round(w.start, 3),
                              "end": round(w.end, 3), "type": "word"})
                seg_words.append(txt)
            if seg_words:
                phrases.append({"start": round(seg.start, 3), "end": round(seg.end, 3),
                                "text": _join(seg_words, lang)})

        gaps = find_gaps(cfg, wav, words, round(info.duration, 2),
                         noise_db=asr.get("hole_db", -32.0),
                         min_gap=asr.get("hole_min", 1.0))
        if gaps:
            total = sum(g["dur"] for g in gaps)
            print(f"  有声无字 {len(gaps)} 段 / 共 {total:.1f}s: "
                  + ", ".join(f"{g['start']:.1f}-{g['end']:.1f}" for g in gaps), flush=True)

    payload = {
        "engine": f"faster-whisper:{model_size}",
        "language": lang,
        "duration": round(info.duration, 2),
        "text": _join([w["text"] for w in words], lang),
        "words": words,
        "phrases": phrases,
        "gaps": gaps,
    }
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"  saved: {out.name} ({len(words)} words, {len(phrases)} phrases) "
          f"in {time.time() - t0:.1f}s")
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="本地转录（faster-whisper）")
    ap.add_argument("video", type=Path)
    ap.add_argument("--edit-dir", type=Path, default=None)
    ap.add_argument("--language", default=None, help="zh / en / auto")
    ap.add_argument("--model", default=None, help="tiny / base / small / medium")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    cfg = config.load()
    config.require_binaries(cfg)
    video = args.video.resolve()
    if not video.exists():
        sys.exit(f"找不到视频：{video}")
    edit_dir = (args.edit_dir or (video.parent / "edit")).resolve()
    run(cfg, video, edit_dir, args.force, args.language, args.model)


if __name__ == "__main__":
    main()
