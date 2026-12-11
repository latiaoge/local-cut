"""配乐预处理：测响度 → 按人声电平摆位置 → 统一 48k 立体声 → 不够长就带交叉淡化循环。

设计要点（对应改造计划 P0.6）：

1. 不再用固定 `-20dB`。固定增益是「换首歌就听不见」的根因——不同音乐本身
   差 10~15 LU 很常见。改为：以人声电平为基准，把音乐摆到「人声下方
   `bgm_offset_db`」的位置，任何音乐进来都落在同一个听感高度。
2. 循环不靠 `-stream_loop -1` 硬接。接缝处做 `loop_xfade` 秒等功率交叉淡化，
   避免每条循环边界上的「咔」。
3. 统一转 48k / 立体声 / fltp，避免采样率不匹配和不同解码器的差异。
"""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
from pathlib import Path

import config

# 人声低于这个电平就认为「这份素材没有说话」，改用成片目标响度当基准。
# 低于 -40 LUFS 基本只剩底噪，拿它当基准会把音乐摆到听不见的地方。
SILENT_LUFS = -40.0

# sidechaincompress 的 threshold 只认 [0.000976563, 1]，给 0 或 1e-5 会直接报
# 「parameter out of range」把整条渲染停掉。这个下限听感上等于「不避让」。
DUCK_FLOOR = 0.001


def _run(cmd: list[str]) -> str:
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise SystemExit(f"ffmpeg 失败：\n{' '.join(cmd[:8])} ...\n{r.stderr[-1500:]}")
    return r.stderr


def measure_lufs(cfg: dict, path: Path) -> float | None:
    """整条文件的积分响度（LUFS）。测不到返回 None，交给调用方兜底。"""
    err = _run([cfg["ffmpeg"], "-hide_banner", "-nostats", "-i", str(path.resolve()),
                "-af", "loudnorm=print_format=json", "-f", "null", "-"])
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", err, re.S)
    if not m:
        return None
    try:
        val = float(json.loads(m.group(0))["input_i"])
    except (json.JSONDecodeError, KeyError, ValueError):
        return None
    return None if val < -120 else val


def reference_lufs(voice_lufs: float | None, cfg: dict) -> float:
    """拿什么当基准摆音乐。没人声就用成片目标响度，否则音乐会被摆到 -70。"""
    if voice_lufs is None or voice_lufs < SILENT_LUFS:
        return float(cfg["render"]["lufs"])
    return voice_lufs


def music_gain(music_lufs: float | None, ref_lufs: float, cfg: dict) -> float:
    """音乐要补多少 dB。测不到响度就退回 0（原样），不要瞎猜一个固定值。"""
    if music_lufs is None:
        return 0.0
    target = ref_lufs + float(cfg["music"]["bgm_offset_db"])
    gain = target - music_lufs
    cap = float(cfg["music"]["max_gain_db"])
    if gain > cap:
        print(f"  [warn] 音乐比目标低 {gain:.1f}dB，超过 {cap:.0f}dB 上限，"
              f"只补 {cap:.0f}dB（再往上就是把底噪放大）")
        return cap
    if gain < -cap:
        print(f"  [warn] 音乐比目标高 {-gain:.1f}dB，超过 {cap:.0f}dB 上限，只压 {cap:.0f}dB")
        return -cap
    return gain


def loop_copies(src_dur: float, duration: float, xfade: float) -> int:
    """循环补齐要几份。每接一次损失 xfade 秒，所以份数按 (src-xfade) 算。"""
    if src_dur >= duration:
        return 1
    step = src_dur - xfade
    if step <= 0.1:
        raise SystemExit(f"音乐只有 {src_dur:.1f}s，太短，没法做 {xfade}s 交叉淡化循环")
    return 1 + math.ceil((duration - src_dur) / step)


def duck_threshold(voice_db: float | None, cfg: dict, ratio: float = 8.0) -> float:
    """把 `duck_db` 换算成 sidechaincompress 的 threshold（线性幅度）。

    压缩器的衰减量 ≈ (1 - 1/ratio) × (侧链电平 - 阈值)，所以反解：
    阈值 = 人声电平 - |duck_db| / (1 - 1/ratio)。

    **`voice_db` 必须是 RMS 电平，不能是积分 LUFS**：检测器跟的是短时 RMS，
    实测 LUFS 比它高约 4dB，用 LUFS 会让避让深度只剩目标的一半。
    电平未知时给个极低阈值，等于不躲避。
    """
    if voice_db is None:
        return DUCK_FLOOR
    duck = abs(float(cfg["music"]["duck_db"]))
    need = duck / (1.0 - 1.0 / ratio)
    thr_db = voice_db - need
    return max(DUCK_FLOOR, min(1.0, 10 ** (thr_db / 20.0)))


def prepare(cfg: dict, src: Path, work: Path, duration: float,
            ref_lufs: float | None = None) -> Path:
    """产出可直接混音的 bgm.wav：格式统一、音量摆好、长度够、接缝无爆音。"""
    src = Path(src).resolve()
    if not src.exists():
        raise SystemExit(f"找不到配乐文件：{src}")
    lufs = measure_lufs(cfg, src)
    # 没给人声电平（去掉原声、或素材只剩底噪）就按成片目标响度摆位置。
    # 这里必须传 None 给 reference_lufs——早先误传了音乐自己的响度，
    # 结果音乐永远比它自己低 10dB，去掉原声后整条几乎听不见。
    ref = float(ref_lufs) if ref_lufs is not None else reference_lufs(None, cfg)
    gain = music_gain(lufs, ref, cfg)

    src_dur = _duration(cfg, src)
    xfade = float(cfg["music"]["loop_xfade"])
    n = loop_copies(src_dur, duration, xfade)
    out = work / "bgm.wav"

    fmt = (f"[0:a]aresample=48000,"
           f"aformat=sample_fmts=fltp:channel_layouts=stereo,"
           f"atrim=0:{src_dur:.3f},asetpts=N/SR/TB")
    if n == 1:
        graph = f"{fmt},volume={gain:.2f}dB,atrim=0:{duration:.3f}[bgm]"
    else:
        labels = "".join(f"[c{i}]" for i in range(n))
        parts = [f"{fmt},asplit={n}{labels}"]
        prev = "[c0]"
        for i in range(1, n):
            tag = "[seam]" if i == n - 1 else f"[x{i}]"
            parts.append(f"{prev}[c{i}]acrossfade=d={xfade:.3f}:c1=tri:c2=tri{tag}")
            prev = tag
        # 音量和截断放在整条链末尾，避免每份循环各补一次
        parts.append(f"[seam]volume={gain:.2f}dB,atrim=0:{duration:.3f}[bgm]")
        graph = ";".join(parts)

    _run([cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
          "-filter_complex", graph, "-map", "[bgm]", "-c:a", "pcm_s16le", str(out.resolve())])
    loop_note = f"，循环 {n} 份（接缝 {xfade*1000:.0f}ms 交叉淡化）" if n > 1 else ""
    print(f"  配乐 {lufs if lufs is None else f'{lufs:.1f}'} LUFS → 目标 "
          f"{ref + float(cfg['music']['bgm_offset_db']):.1f}（人声 {ref:.1f} 下方 "
          f"{abs(float(cfg['music']['bgm_offset_db'])):.0f}dB），补 {gain:+.1f}dB{loop_note}")
    return out


def _duration(cfg: dict, path: Path) -> float:
    ffprobe = cfg.get("ffprobe") or "ffprobe"
    r = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration",
                        "-of", "csv=p=0", str(path.resolve())],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        return float(r.stdout.strip())
    except ValueError:
        raise SystemExit(f"读不出音频时长：{path}")


def main() -> None:
    ap = argparse.ArgumentParser(description="配乐预处理（测响度 → 定音量 → 循环补齐）")
    ap.add_argument("music", type=Path)
    ap.add_argument("--duration", type=float, required=True, help="成片时长（秒）")
    ap.add_argument("--edit-dir", type=Path, default=None)
    ap.add_argument("--voice-lufs", type=float, default=None,
                    help="人声实测响度；不给就当成片目标响度当基准")
    args = ap.parse_args()

    cfg = config.load()
    work = (args.edit_dir or Path.cwd()) / ".work"
    work.mkdir(parents=True, exist_ok=True)
    out = prepare(cfg, args.music, work, args.duration, args.voice_lufs)
    print(f"→ {out}")


if __name__ == "__main__":
    main()
