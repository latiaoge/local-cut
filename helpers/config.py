"""全局配置：ffmpeg 路径、ASR、LLM（本地/线上可切换）、字幕与配乐。

优先级：命令行参数 > 环境变量 > config.json > 内置默认值。
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = SKILL_DIR / "config.json"

DEFAULTS: dict = {
    # 机器专属路径一律留在 config.json 里（deploy 生成），这里只放空值兜底。
    "ffmpeg": "",
    "ffprobe": "",
    "asr": {
        "model": "",
        "device": "cpu",
        "compute_type": "int8",
        "language": "zh",
        "beam_size": 5,
        # 黑洞检测：低于 hole_db 视为静音；有声但没转出字且超过 hole_min 秒记为黑洞
        "hole_db": -32.0,
        "hole_min": 1.0,
        # 黑洞总长超过 hole_cut 秒时，直接从保留段里剔除（画外音/笑场通常是这种）
        "hole_cut": 2.0,
        # 中文引导语，抑制 faster-whisper 随机输出繁体。语言设 auto 时不生效
        "initial_prompt": "以下是普通话的简体中文口语内容。",
    },
    "llm": {
        "mode": "local",
        "fallback_to_online": True,
        "local": {
            "api_base": "http://192.168.101.222:11434/api/chat",
            "api_key": "sk-local",
            "model": "qwen3.5:9b",
            "timeout": 300,
        },
        "online": {
            "api_base": "https://api.deepseek.com/v1/chat/completions",
            "api_key": "",
            "model": "deepseek-chat",
            "timeout": 180,
        },
    },
    "subtitle": {
        "font": "Microsoft YaHei",
        "max_chars": 14,
        "max_lines": 2,
        "max_cue_seconds": 5.0,
        "gap_break": 0.35,
        # 字幕距画面底边的比例。原片自带烧录字幕时自动压到 0.03 让开位置。
        "margin_ratio": 0.06,
    },
    "music": {
        "path": "",
        # 没人说话时，配乐比人声低多少 dB。换歌不用手调，任何音乐都摆到这条线上。
        # 实测口径：-10 时「人声段」约低 18dB、「停顿段」约低 10dB。
        "bgm_offset_db": -10.0,
        # 有人说话时在 offset 之上再压多少 dB（真正的避让深度，不再是死配置）
        "duck_db": -8.0,
        # 音乐短于成片时的循环接缝交叉淡化长度
        "loop_xfade": 0.05,
        # 响度补偿上限，防止把底噪放大成噪音
        "max_gain_db": 24.0,
    },
    # 素材没有人声时用旁白补。voice 是 edge-tts 的名字，换引擎只改 tts.py 的 synth()
    "tts": {"voice": "zh-TW-HsiaoChenNeural", "delay": 0.4},
    "render": {"crf_segment": 16, "crf_final": 20, "preset": "veryfast", "lufs": -14.0},
    # 封面贴到成片第一帧的时长（秒）；0 表示只出 cover.jpg，不改片子
    "cover": {"head_seconds": 1.2},
    # 成片体检（audit.py）的判据。默认值按 5 条真实成片校准：
    # 实测 LUFS 全在 -14.00~-14.09、CPS 最大 8.2、出现过单段 20.3s 的一段到底。
    "audit": {
        "duration_tolerance": 0.5,      # 成片与计划时长允许差多少秒
        "longest_segment_warn": 15.0,   # 单段超过这么长 = 一段到底
        "longest_segment_fail": 30.0,
        "lufs_tolerance": 1.0,          # 与 render.lufs 的允许偏差，超 2 倍判 fail
        "tp_warn_db": -0.5,             # 峰值高于这条线就提示平台会二次回压
        "cps_warn": 9.0,                # 字幕每秒字数，超了来不及读
        "cps_fail": 13.0,
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _abs_if_exists(path: str, kind: str = "file") -> str:
    """相对路径按**项目根**解析——前提是解析出来的目标真的是个文件（或目录）。

    为什么需要这一层：Windows 的 subprocess 用**父进程的 cwd** 解析 exe 路径
    （`cwd=` 参数只管子进程的工作目录，管不到 exe 本身）。config 里写
    `./ffmpeg/ffmpeg.exe` 本意是「项目里那份」，从别的目录启动服务就找不到，
    doctor 会报「12 个组件探不出来」（其实是 ffmpeg 根本没跑起来）。

    为什么不无条件转：
      - 写 `"ffmpeg"` 表示用 PATH 里的那份。项目里正好有个 `ffmpeg` **目录**，
        只判 exists 就会把 PATH 查询改成那个目录，所以必须判 is_file；
      - asr.model 写 `small` 是 faster-whisper 的模型名（首次自动下载），
        所以那边按目录判（本地模型是含 model.bin 的目录）。
    只在这条相对路径**确实指向项目里的那个东西**时才改写成绝对路径。
    """
    if not path or not isinstance(path, str):
        return path
    p = Path(path).expanduser()
    if p.is_absolute():
        return str(p)
    q = (SKILL_DIR / p).resolve()
    if not q.exists():
        return path
    if kind == "file" and not q.is_file():
        return path
    if kind == "dir" and not q.is_dir():
        return path
    return str(q)


def load() -> dict:
    # 必须深拷贝：否则没有 config.json 时 cfg 就是 DEFAULTS 本体，
    # 下面的环境变量覆盖会把机器路径写进全局默认值，污染后续所有调用。
    cfg = copy.deepcopy(DEFAULTS)
    if CONFIG_PATH.exists():
        cfg = _deep_merge(cfg, json.loads(CONFIG_PATH.read_text(encoding="utf-8")))

    if os.environ.get("VU_FFMPEG"):
        cfg["ffmpeg"] = os.environ["VU_FFMPEG"]
    if os.environ.get("VU_FFPROBE"):
        cfg["ffprobe"] = os.environ["VU_FFPROBE"]
    if os.environ.get("VU_LLM_MODE"):
        cfg["llm"]["mode"] = os.environ["VU_LLM_MODE"]
    # 离线开关（页面勾「只用本机离线能力」→ pipeline 给每个子进程带 VU_OFFLINE=1）：
    # 模型只连本地、永不回落到线上。放在 VU_LLM_MODE 之后，因为「不联网」是硬承诺，
    # 不能被别的开关改回 online。配音由 LOCAL_CUT_TTS=local 一起钉住（tts.py 里读）；
    # 转写本来就是本地 faster-whisper，不联网。
    if os.environ.get("VU_OFFLINE", "").strip() not in ("", "0", "false", "False"):
        cfg["llm"]["mode"] = "local"
        cfg["llm"]["fallback_to_online"] = False
    if os.environ.get("VU_LLM_MODEL"):
        cfg["llm"][cfg["llm"]["mode"]]["model"] = os.environ["VU_LLM_MODEL"]
    if os.environ.get("VU_LLM_API_BASE"):
        cfg["llm"][cfg["llm"]["mode"]]["api_base"] = os.environ["VU_LLM_API_BASE"]
    if os.environ.get("VU_LLM_API_KEY"):
        cfg["llm"][cfg["llm"]["mode"]]["api_key"] = os.environ["VU_LLM_API_KEY"]

    # 机器路径统一归一（在环境变量覆盖之后，环境变量里的相对路径同样兜住）
    cfg["ffmpeg"] = _abs_if_exists(cfg["ffmpeg"], kind="file")
    cfg["ffprobe"] = _abs_if_exists(cfg["ffprobe"], kind="file")
    cfg["asr"]["model"] = _abs_if_exists(cfg["asr"]["model"], kind="dir")
    if cfg["music"].get("path"):
        cfg["music"]["path"] = _abs_if_exists(cfg["music"]["path"], kind="file")
    return cfg


def llm_conf(cfg: dict, mode: str | None = None) -> dict:
    """取当前生效的 LLM 配置，附带 mode 字段供调用方判断协议。"""
    mode = mode or cfg["llm"]["mode"]
    conf = dict(cfg["llm"][mode])
    conf["mode"] = mode
    return conf


def require_binaries(cfg: dict) -> None:
    for key in ("ffmpeg", "ffprobe"):
        path = Path(cfg[key])
        if not path.exists():
            raise SystemExit(f"找不到 {key}: {path}（改 config.json 或设 VU_{key.upper()}）")
