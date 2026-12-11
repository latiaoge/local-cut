"""部署后自检：确认这条流水线在新机器上真的能跑。

不依赖任何测试素材——自己合成 2 秒画面 + 两条中文字幕，走一遍
ASS 生成 → libass 烧录 → ffprobe 校验。最容易在新机器上翻车的三处
（ctranslate2 的 DLL、中文字体、subtitles 滤镜）全部覆盖。

用法：
    python selftest.py            # 全部检查
    python selftest.py --quiet    # 只打印失败项
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL_DIR / "helpers"))

import config          # noqa: E402
import subtitle        # noqa: E402
from render import _prepare_font   # noqa: E402  复用生产代码的字体准备逻辑


def sh(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", cwd=cwd)


class Report:
    def __init__(self, quiet: bool) -> None:
        self.quiet = quiet
        self.failed: list[str] = []
        self.passed = 0

    def item(self, name: str, ok: bool, detail: str = "", fatal: bool = True) -> bool:
        if ok:
            self.passed += 1
            if not self.quiet:
                print(f"  [OK]   {name}" + (f"  ({detail})" if detail else ""))
        elif fatal:
            self.failed.append(name)
            print(f"  [FAIL] {name}" + (f"  ({detail})" if detail else ""))
        else:
            print(f"  [WARN] {name}" + (f"  ({detail})" if detail else ""))
        return ok


def check_python(rep: Report) -> None:
    v = sys.version_info
    tag = f"{v.major}.{v.minor}.{v.micro}"
    rep.item("Python 版本 3.10-3.12", (3, 10) <= v[:2] < (3, 13),
             f"{tag} @ {sys.executable}")


def check_binaries(rep: Report, cfg: dict) -> None:
    for key in ("ffmpeg", "ffprobe"):
        path = Path(cfg[key])
        if not rep.item(f"{key} 存在", path.exists(), str(path)):
            continue
        r = sh([str(path), "-version"])
        first = r.stdout.splitlines()[0] if r.stdout else ""
        rep.item(f"{key} 可执行", r.returncode == 0, first[:60])


def check_asr(rep: Report, cfg: dict) -> None:
    try:
        import ctranslate2
        import faster_whisper
        rep.item("ctranslate2 / faster-whisper 可导入", True,
                 f"ct2 {ctranslate2.__version__}, fw {faster_whisper.__version__}")
    except Exception as exc:                      # DLL 缺失会在这里炸
        rep.item("ctranslate2 / faster-whisper 可导入", False, str(exc)[:160])
        return

    model_dir = Path(cfg["asr"]["model"])
    required = ["model.bin", "config.json", "tokenizer.json", "vocabulary.txt"]
    if not model_dir.is_dir():
        rep.item("ASR 模型目录存在", False, str(model_dir))
        return
    missing = [f for f in required if not (model_dir / f).exists()]
    if not rep.item("ASR 模型文件齐全", not missing, f"{model_dir} 缺 {missing}"):
        return

    try:
        from faster_whisper import WhisperModel
        WhisperModel(str(model_dir), device="cpu", compute_type="int8")
        rep.item("ASR 模型可加载", True, "CPU int8")
    except Exception as exc:
        rep.item("ASR 模型可加载", False, str(exc)[:160])


def check_subtitle_chain(rep: Report, cfg: dict) -> None:
    """合成 2 秒画面 → 写 ASS → 烧字幕 → 校验产物。"""
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        src = work / "src.mp4"
        r = sh([cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=0x1e293b:s=640x360:r=25",
                "-t", "2", "-c:v", "libx264", "-crf", "28",
                "-pix_fmt", "yuv420p", str(src)])
        if not rep.item("合成测试画面", r.returncode == 0 and src.exists(),
                        r.stderr[:120]):
            return

        cues = [{"start": 0.1, "end": 1.0, "text": "自检字幕第一行"},
                {"start": 1.0, "end": 1.9, "text": "第二行中文测试"}]
        try:
            subtitle.write_ass(cues, work / "subs.ass", 640, 360,
                               cfg["subtitle"]["font"])
        except Exception as exc:
            rep.item("生成 ASS 字幕", False, str(exc)[:160])
            return

        opt = ":fontsdir=." if _prepare_font(work, cfg["subtitle"]["font"]) else ""
        out = work / "out.mp4"
        r = sh([cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(src), "-vf", f"subtitles=subs.ass{opt}",
                "-c:a", "none", str(out)], cwd=work)
        if not rep.item("字幕烧录（libass）", r.returncode == 0 and out.exists(),
                        r.stderr[:160]):
            return

        p = sh([cfg["ffprobe"], "-v", "error", "-show_entries", "format=duration",
                "-of", "csv=p=0", str(out)])
        try:
            dur = float(p.stdout.strip())
        except ValueError:
            dur = 0.0

        # 画面底色是暗的，字幕是白的：抽一帧看有没有亮像素，比看文件大小可靠
        raw = work / "frame.gray"
        sh([cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
            "-ss", "0.4", "-i", str(out), "-frames:v", "1",
            "-f", "rawvideo", "-pix_fmt", "gray", str(raw)])
        data = raw.read_bytes() if raw.exists() else b""
        bright = sum(1 for b in data if b > 180)
        rep.item("成片时长与字幕像素", dur >= 1.8 and bright > 50,
                 f"{dur:.2f}s / 亮像素 {bright}")


def check_llm(rep: Report, cfg: dict) -> None:
    """LLM 只报告不阻断：部署时连不上不代表剪辑能力有问题。"""
    mode = cfg["llm"]["mode"]
    conf = cfg["llm"][mode]
    label = f"LLM（{mode}: {conf['model']}）"
    if mode == "online":
        rep.item(label + " 已配 API Key", bool(conf.get("api_key")),
                 conf.get("api_base", ""), fatal=False)
        return
    base = conf.get("api_base", "")
    tags = base.replace("/api/chat", "/api/tags")
    try:
        import requests
        r = requests.get(tags, timeout=5)
        ok = r.status_code == 200
        detail = f"{tags} → HTTP {r.status_code}"
        if ok:
            names = [m.get("name", "") for m in r.json().get("models", [])]
            if conf["model"] not in names:
                detail += f"；服务在，但没有 {conf['model']}（现有 {names[:4]}）"
                ok = False
    except Exception as exc:
        ok, detail = False, f"{tags} 连不上：{str(exc)[:100]}"
    rep.item(label + " 可达", ok, detail, fatal=False)


def check_modules(rep: Report) -> None:
    """部署包完整性：所有 helper 能不能导入。

    缺文件、复制不完整、被半截覆盖，都会在这里立刻暴露——比等到点「开始剪辑」
    才弹 ImportError 好得多。可选依赖（edge-tts / Pillow）都是函数内导入，
    缺了不影响这一项。
    """
    mods = ["config", "probe", "transcribe", "llm", "plan", "subtitle", "render",
            "tts", "cover", "bgm", "assemble", "shots", "orchestrate",
            "degrade", "audit"]
    bad = []
    for m in mods:
        try:
            __import__(m)
        except Exception as exc:                  # noqa: BLE001 - 缺哪个都要报出来
            bad.append(f"{m}（{type(exc).__name__}）")
    rep.item("全部 helper 可导入", not bad,
             f"{len(mods)} 个" if not bad else "失败：" + "、".join(bad))


def check_audit(rep: Report, cfg: dict) -> None:
    """成片体检能不能跑：合成 1 秒带音轨的片子，让它出一份报告。

    不判结论好不好（合成片本来就不达标），只确认它跑得完、写得出 JSON——
    体检是每单都跑的最后一步，装错了会让每单都多一条「体检没跑出来」。
    """
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        src = work / "final.mp4"
        r = sh([cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=0x334455:s=320x240:r=25",
                "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "1",
                "-c:v", "libx264", "-crf", "30", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest", str(src)])
        if not rep.item("体检素材可合成", r.returncode == 0 and src.exists(), r.stderr[:120]):
            return
        r = sh([sys.executable, "-u", str(SKILL_DIR / "helpers" / "audit.py"),
                str(src), "--edit-dir", str(work)], cwd=work)
        rep_dir = work / "final.report.json"
        try:
            size = len(json.loads(rep_dir.read_text(encoding="utf-8"))["checks"])
        except Exception:                             # noqa: BLE001
            size = 0
        rep.item("成片体检可运行", r.returncode == 0 and size == 6,
                 f"6 项检查 / {r.stderr[-120:] if r.returncode else 'ok'}")


def check_config_file(rep: Report) -> None:
    """配置文件本身的形状。

    `config.load()` 会用内置默认值补齐缺失字段，所以「缺字段」永远不报错——
    必须直接读文件，才抓得到「照抄旧模板 / 旧版部署脚本生成」的老配置。
    过时字段最坑：写着但在代码里没人读，用户以为自己调过了。
    """
    path = config.CONFIG_PATH
    if not path.exists():
        rep.item("config.json 存在", False, f"{path} 不存在，先跑 deploy.ps1", fatal=False)
        return
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:                      # noqa: BLE001
        rep.item("config.json 可解析", False, str(exc)[:120])
        return
    rep.item("config.json 可解析", True)

    music = raw.get("music") or {}
    stale = [k for k in ("gain_db",) if k in music]
    rep.item("config.json 无过时字段", not stale,
             "music.gain_db 已废弃（改用 bgm_offset_db），删掉它并按 "
             "config.example.json 的 music 段补齐，否则 duck_db 可能还是旧的 -13"
             if stale else "")


def check_optional(rep: Report) -> None:
    """旁白和封面是可选项：缺了只提示，不算自检失败（剪片本身不受影响）。"""
    for mod, name, pkg in (("edge_tts", "edge-tts（自动配音）", "edge-tts"),
                           ("PIL", "Pillow（封面）", "pillow")):
        try:
            __import__(mod)
            rep.item(name + " 可导入", True)
        except ImportError:
            rep.item(name + " 可导入", False,
                     f"缺，补装：python -m pip install {pkg}", fatal=False)


def main() -> None:
    ap = argparse.ArgumentParser(description="LOCAL CUT 部署自检")
    ap.add_argument("--quiet", action="store_true", help="只打印失败项")
    args = ap.parse_args()

    cfg = config.load()
    rep = Report(args.quiet)
    print(f"技能目录：{SKILL_DIR}")
    print(f"ffmpeg  ：{cfg['ffmpeg']}")
    print(f"ASR 模型：{cfg['asr']['model']}\n")

    check_python(rep)
    check_binaries(rep, cfg)
    check_config_file(rep)
    check_modules(rep)
    check_asr(rep, cfg)
    check_subtitle_chain(rep, cfg)
    check_audit(rep, cfg)
    check_optional(rep)
    check_llm(rep, cfg)

    print()
    if rep.failed:
        print(f"自检未通过：{len(rep.failed)} 项失败 / {rep.passed} 项通过")
        for f in rep.failed:
            print(f"  - {f}")
        raise SystemExit(1)
    print(f"自检通过：{rep.passed} 项全部正常")


if __name__ == "__main__":
    main()
