"""Web 一键剪辑的作业执行器。

这一层只做三件事：把多条素材拼成一条、按顺序调 helpers、把日志和进度回传。
剪辑判断本身仍然在 transcribe/plan/render 里，不在这里复制一份，
否则同一条规则会有两个实现，改一处忘一处。

多素材走「先拼再剪」：ffmpeg 统一画幅/帧率/采样率后拼成 _merged.mp4，
再整条走现有流程。代价是只能按选择顺序拼接，不能打散重组。
"""

from __future__ import annotations

import json
import os
import re
import statistics
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

SKILL_DIR = Path(__file__).resolve().parent.parent
HELPERS = SKILL_DIR / "helpers"
if str(HELPERS) not in sys.path:
    sys.path.insert(0, str(HELPERS))

import brief    # noqa: E402  主题框里的「保留前面10秒」拆成主题 + 剪法（P23）
import canvas  # noqa: E402  画幅换算（比例 → 宽高、三种填充）
import config  # noqa: E402  复用同一份 ffmpeg 路径与参数
import convert  # noqa: E402  格式转换（换壳 / 重编，P11）
import keying   # noqa: E402  绿幕抠图（色键 + 合成，P11）
import llm      # noqa: E402  模型可用性探测（P24：不可用就改按音频剪）
import pick     # noqa: E402  长素材挑高光（P12）
import project  # noqa: E402  时间线（配音说完收画面，P22）
import segment  # noqa: E402  逐句合并成话题段（P12）
import slices   # noqa: E402  候选区间修正与多条出片（P12，不叫 slice：那是内置名）
import tts      # noqa: E402  配音可用性探测（P24：不可用就不配旁白）
import version  # noqa: E402  这一版是哪天的代码（P28：旧机器/旧拷贝一眼可见）

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".avi", ".flv", ".webm", ".m4v", ".ts", ".wmv"}
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".wma"}

# helper 里「走了保底做法」时打的一行，见 helpers/degrade.py
DEGRADE_RE = re.compile(r"^\[degrade\]\s*([\w.-]+)\s*\|\s*(.*)$")

# helper 自己报的百分比，形如 `[progress] transcribe 42.3`。
# 转写没法用 ffmpeg 的 out_time 算进度（它是模型在慢慢吐段），只能由 helper 自己报。
STEP_PROGRESS_RE = re.compile(r"^\[progress\]\s*(\w+)\s+([\d.]+)\s*$")

# ffmpeg `-progress pipe:1` 的键值行（含各流的 q 值）。它们是给机器看的，
# 混进日志会把「换了壳 / 转了几秒」这种真有用的行淹掉。
PROGRESS_RE = re.compile(
    r"^(?:progress|bitrate|speed|fps|frame|total_size|out_time|out_time_us|out_time_ms"
    r"|dup_frames|drop_frames|stream_\d+_\d+_q)=")


class Cancelled(Exception):
    pass


def child_env() -> dict[str, str]:
    """helper 是 Python 子进程，往管道写日志时默认用系统 locale（中文 Windows 是 GBK），
    而这边按 UTF-8 解码，页面日志就会变成一串 `�`。显式定一次，两边口径才一致。
    ffmpeg 不认这个变量，一起传没有副作用。"""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}GB"


def _cover_title(title: str) -> str:
    """候选标题压成一行封面标题。

    候选标题是给人念的一整句话，封面只放得下一行：有感叹号/问号/逗号就停在那一句
    （「贴膜前必须拆后视镜！否则塑料件会刮花」→「贴膜前必须拆后视镜」，
    「中控台缝隙贴隔音条，中门换带指振板隔音棉」→「中控台缝隙贴隔音条」），
    否则 cover.py 会从 16 字处硬切，「中门换带指振」这种半截话上封面很难看。
    """
    t = title.strip()
    m = re.search(r"[！!？?，,、；;：:]", t)
    if m and m.start() >= 6:
        return t[:m.start()]
    return t


def probe_json(cfg: dict, video: Path) -> dict:
    r = subprocess.run([cfg["ffprobe"], "-v", "error", "-print_format", "json",
                        "-show_streams", "-show_format", str(video)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe 读不了 {video.name}：{r.stderr[-300:]}")
    return json.loads(r.stdout)


def probe_json_packets(cfg: dict, video: Path) -> dict:
    """逐包数一遍（不解码），拿 `nb_read_packets` 判断文件是不是被截断。"""
    r = subprocess.run([cfg["ffprobe"], "-v", "error", "-print_format", "json",
                        "-select_streams", "v:0", "-count_packets",
                        "-show_entries", "stream=avg_frame_rate,nb_read_packets",
                        str(video)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        return {}
    try:
        return json.loads(r.stdout or "{}")
    except json.JSONDecodeError:
        return {}


def _fraction(s: str) -> float:
    try:
        a, b = s.split("/")
        return float(a) / float(b) if float(b) else 0.0
    except Exception:
        return 0.0


def stream_info(cfg: dict, video: Path) -> dict:
    data = probe_json(cfg, video)
    vs = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    aud = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)
    if vs is None:
        raise RuntimeError(f"{video.name} 里没有视频轨道")
    dur = float(data.get("format", {}).get("duration") or vs.get("duration") or 0)
    return {
        "width": int(vs.get("width") or 0),
        "height": int(vs.get("height") or 0),
        "fps": round(_fraction(vs.get("avg_frame_rate") or "0/1") or 30.0, 2),
        "duration": dur,
        "has_audio": aud is not None,
        "vcodec": vs.get("codec_name"),
        "acodec": (aud or {}).get("codec_name"),
        "rotation": abs(int(float((vs.get("tags") or {}).get("rotate", 0) or 0))),
    }


def mean_volume(cfg: dict, video: Path) -> float | None:
    r = subprocess.run([cfg["ffmpeg"], "-hide_banner", "-nostats", "-i", str(video),
                        "-vn", "-af", "volumedetect", "-f", "null", "-"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    m = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?) dB", r.stderr or "")
    return float(m.group(1)) if m else None


def check_burned_subs(cfg: dict, video: Path) -> bool | None:
    """原片是否已经烧了字幕。判不出来就返回 None（调用方别当真）。"""
    try:
        import probe
        info = stream_info(cfg, video)
        return probe.has_burned_subtitles(cfg, video, info["duration"])
    except Exception:  # noqa: BLE001
        return None


def real_duration(cfg: dict, video: Path) -> float:
    """这份文件**真的**有多长（按解出来的包算），不是文件头写的那个数。

    文件头不可信：一个只拷了一半的 mp4（moov 在前）照样报 42.0s，
    实际只有 1.3s 的画面。拼接时 ffmpeg 只拼得进能解出来的那 1.3 秒，
    于是「两段一共 227.8s」变成成片 187.0s——日志上却还写着 227.8s。
    用户看到的现像是「选了不剪片，最后只有第一段」，而没有任何一行说是文件坏了。

    只读包不解码（`-c copy` 语义），1080p60 的 4 分钟片子约 1 秒。
    """
    data = probe_json_packets(cfg, video)
    # 只问了两个字段（codec_type 不在其中），所以取第一个流而不是按类型挑
    streams = data.get("streams") or []
    if not streams:
        return 0.0
    vs = streams[0]
    try:
        frames = float(vs.get("nb_read_packets") or 0)
        fps = _fraction(vs.get("avg_frame_rate") or "0/1") or 0.0
    except (TypeError, ValueError):
        return 0.0
    return round(frames / fps, 3) if frames and fps else 0.0


def _tri(v) -> bool | None:
    """三态开关：True 留、False 不留、None 跟随全局。字符串/0/1 一律不当真。"""
    return v if isinstance(v, bool) else None


def clip_key(p: str | os.PathLike) -> str:
    """按路径认素材。大小写和斜杠在 Windows 上不敏感，不归一就会对不上。"""
    return os.path.normcase(os.path.abspath(str(p)))


@dataclass
class Job:
    id: str
    videos: list[str]
    music: str | None
    topic: str
    out_dir: str
    burn_subs: bool = True
    voiceover: bool = True      # 素材没人声、或用户关掉原片声音时，自动配旁白
    cover: bool = True          # 出片后抽一帧做封面
    mute_source: bool = False   # 去掉原片声音（人声+环境音），只留旁白和配乐
    # P27：不剪片，多段素材只拼接。用户可在主题框写「不用剪片直接成片」，
    # 也可以勾页面上的开关；两个入口都在 brief/pipeline 这一层归一，不另写一条流水线。
    no_cut: bool = False
    # P27：只用本机离线能力。模型只连本地、配音用 Windows 本机语音、转写本来就在本机。
    offline: bool = False
    # P28：每条素材单独设「保留原声 / 保留原字幕 / 一句话备注」。
    # [{path, keep_audio, keep_subs, note}]，两项开关是三态：True/False/None（None=跟全局走）。
    # 空列表 = 全部跟全局，行为与 P27 及以前完全一致。
    clips: list[dict] = field(default_factory=list)
    cover_title: str = ""       # 留空由模型按主题写
    script: str = ""            # 留空由模型按主题写稿
    # 只重渲：编辑器里点了「出成片」走的这条路。转写/删减/配音全部跳过，
    # 直接拿现成的 edl.json + subs.json 重渲染，所以 edit_dir 必须是已有作业目录。
    rerender: bool = False

    # P11：出片画幅。ratio 为空 = 原样出片（不写 edl.canvas，与改造前逐字节相同）。
    ratio: str = ""
    fit: str = "pad"            # pad | crop | blur
    res: int = 1080             # 短边像素
    # P11：字体。留空 = 用 config 里的默认（字幕雅黑、封面雅黑粗）
    sub_font: str = ""
    cover_font: str = ""
    # P11：工具任务（不走出片流程）。空 = 正常出片。
    tool: str = ""              # "" | convert | key
    tool_opts: dict = field(default_factory=dict)

    # P12：长片切高光。空 = 正常出片，与改造前一模一样。
    # 这条路一遍跑到底（转写→切段→挑→渲），渲完候选留在快照里让用户改选重渲。
    mode: str = ""              # "" | slice
    slice_opts: dict = field(default_factory=dict)   # want/min_s/max_s（字幕/封面/比例走 Job 上的公共字段）
    candidates: list[dict] = field(default_factory=list)   # 挑出来的候选，前端展示
    chosen: list[int] = field(default_factory=list)        # 这一轮渲了哪几条（= 勾选态）

    # P24：机器上到底有没有模型、有没有配音。走两条不同的路：
    #   有模型 → 转写 + 模型判删（看得懂内容，剪得准）
    #   没模型 → 按人声位置剪（只认「哪里有人在说话」，剪不了内容）
    llm_ok: bool = True
    llm_why: str = ""
    tts_ok: bool = True
    tts_why: str = ""
    # 配音走哪条路：edge-tts（联网）还是本机 SAPI 语音（断网兜底，音色差一截）
    tts_backend: str = "edge"
    audio_only: bool = False    # 没模型、但有音轨：这一轮按音频剪
    silent_only: bool = False   # 素材没有音轨：转写必然失败，改成按镜头挑
    src_audio: bool = False     # 这次素材里有没有音轨（不剪片时要据此说清旁白会不会叠人声）

    status: str = "queued"          # queued | running | done | failed | cancelled
    steps: list[dict] = field(default_factory=list)
    logs: deque = field(default_factory=lambda: deque(maxlen=4000))
    # 日志总行数（只增不减）。前端拿它当增量水位：带上 since 就只回新行，
    # 200ms 一次的轮询才不用每次重传 400 行历史。deque 会滚动，所以必须单独计数。
    log_seq: int = 0
    error: str = ""
    outputs: list[dict] = field(default_factory=list)
    degradations: list[dict] = field(default_factory=list)
    edit_dir: Path | None = None
    started: float = field(default_factory=time.time)
    # 本次出片开始的时刻（ns）。体检拿它确认成片确实是这次写的：渲染中途失败、
    # 上一轮的 final.mp4 还在时，六项检查会照样全过。0 表示这次没走到出片。
    render_started_ns: int = 0
    finished: float = 0.0

    _proc: subprocess.Popen | None = None
    _cancelled: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _thread: threading.Thread | None = None

    # ---------- 日志与进度 ----------
    def log(self, msg: str) -> None:
        line = msg.rstrip("\n")
        with self._lock:
            self.logs.append(line)
            self.log_seq += 1

    def mark(self, key: str, status: str, pct: float | None = None) -> None:
        with self._lock:
            for s in self.steps:
                if s["key"] == key:
                    s["status"] = status
                    if pct is not None:
                        s["pct"] = max(0.0, min(100.0, pct))
                    break

    def bump(self, key: str, pct: float) -> None:
        self.mark(key, "running", pct)

    def set_label(self, key: str, label: str) -> None:
        """改步骤名。静音路事先不知道是「整条保留」还是「挑剪」——那要探完时长才知道。"""
        with self._lock:
            for s in self.steps:
                if s["key"] == key:
                    s["label"] = label
                    break

    def degrade(self, kind: str, detail: str) -> None:
        """记一条「这条片子没按原计划做，改用了保底」。同一 kind + 同一句只记一次。"""
        with self._lock:
            if any(d["kind"] == kind and d["detail"] == detail for d in self.degradations):
                return
            self.degradations.append({"kind": kind, "detail": detail})
        self.log(f"[降级] {detail}")

    def fail_running_step(self) -> None:
        """作业挂了，正在跑的那一步也要标失败。

        不标的话进度条上它一直转圈：状态已经是 failed，页面却像还在跑，
        让人以为等一会儿就好。
        """
        with self._lock:
            for s in self.steps:
                if s["status"] == "running":
                    s["status"] = "failed"

    def insert_step(self, before: str, step: dict) -> None:
        """旁白、封面是条件步骤，只有真的要做时才出现在进度条上。"""
        with self._lock:
            idx = next((i for i, s in enumerate(self.steps) if s["key"] == before),
                       len(self.steps))
            self.steps.insert(idx, step)

    def snapshot(self, since: int | None = None) -> dict:
        """作业快照。since 给了日志总行数水位时只回之后的新行（最多 400 行）。

        不带 since 的返回体与旧版完全一致，只多一个 log_seq 键，所以老调用方不受影响。
        """
        with self._lock:
            steps = [dict(s) for s in self.steps]
            total_seq = self.log_seq
            all_logs = list(self.logs)
            if since is None:
                logs = all_logs[-400:]
            else:
                # 水位之后的条数；水位早于留存窗口时服务端只顾得上尾部（前端会发觉跳号重画）
                back = min(max(total_seq - int(since), 0), len(all_logs))
                logs = all_logs[len(all_logs) - back:][-400:] if back else []
            degr = [dict(d) for d in self.degradations]
            total = len(steps)
            done = sum(1 for s in steps if s["status"] in ("done", "skipped"))
            part = sum((s["pct"] or 0) / 100 for s in steps if s["status"] == "running")
            pct = round((done + part) / total * 100, 1) if total else 0.0
        return {
            "id": self.id, "status": self.status, "steps": steps, "pct": pct,
            "logs": logs, "log_seq": total_seq, "error": self.error, "outputs": self.outputs,
            "degradations": degr,
            # P12：切片作业前端靠这两个字段画候选卡；老作业这两个键恒为空，不影响
            "mode": self.mode, "candidates": [dict(c) for c in self.candidates],
            "chosen": list(self.chosen),
            # 作业自己认的素材路径。前端刷新 / 换标签页接回作业时，本地素材列表可能是空的，
            # 没有这份就拼不出监视框要播的时间轴（整段黑屏）。
            "videos": list(self.videos),
            "edit_dir": str(self.edit_dir) if self.edit_dir else "",
            "elapsed": round((self.finished or time.time()) - self.started, 1),
        }

    # ---------- 取消 ----------
    def cancel(self) -> None:
        self._cancelled = True
        p = self._proc
        if p and p.poll() is None:
            try:
                p.terminate()
            except OSError:
                pass
        self.status = "cancelled"

    def _check(self) -> None:
        if self._cancelled:
            raise Cancelled()

    def _env(self) -> dict[str, str]:
        """helper 子进程的环境。

        离线开关在这里落地：每个 helper 都 `config.load()` 一次，环境变量是唯一
        不用给每个命令行加参数就能传过去的通道（plan/tts/cover/probe 都会读到）。
        `LOCAL_CUT_TTS=local` 把配音一起钉住——「离线」不能只关模型却还去连微软 TTS。
        """
        env = child_env()
        if self.offline:
            env["VU_OFFLINE"] = "1"
            env["LOCAL_CUT_TTS"] = "local"
        return env

    # ---------- 子进程 ----------
    def run_cmd(self, cmd: list[str], key: str | None = None,
                total: float | None = None, quiet: bool = False) -> int:
        """跑一个子进程，逐行回传输出。total 给了就按 out_time 算百分比。"""
        self._check()
        if not quiet:
            self.log("$ " + " ".join(str(c) for c in cmd[:6]) + (" …" if len(cmd) > 6 else ""))
        self._proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            env=self._env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert self._proc.stdout is not None
        for raw in self._proc.stdout:
            line = raw.rstrip()
            if not line:
                continue
            m = DEGRADE_RE.match(line)
            if m:
                # 不原样进日志，换成一句人话；页面另外单独列一条
                self.degrade(m.group(1), m.group(2).strip())
                continue
            m = STEP_PROGRESS_RE.match(line)
            if m:
                # helper 自报进度：只用来推进度条，不进日志（15 秒一条，会淹掉日志）
                if key:
                    self.bump(m.group(1), float(m.group(2)))
                continue
            if PROGRESS_RE.match(line):
                # ffmpeg 的机器可读进度行，不进日志（否则日志里全是 out_time_us=…）
                if total and key:
                    m = re.search(r"^out_time_ms=(\d+)", line)
                    if m:
                        self.bump(key, float(m.group(1)) / 1e6 / total * 100)
                continue
            if key and "segment " in line:
                m = re.search(r"segment (\d+)/(\d+)", line)
                if m:
                    self.bump(key, float(m.group(1)) / max(1, int(m.group(2))) * 88)
            self.log(line)
        code = self._proc.wait()
        self._proc = None
        if self._cancelled:
            raise Cancelled()
        return code

    def run_helper(self, script: str, args: list[str], key: str) -> None:
        cmd = [sys.executable, "-u", str(HELPERS / script), *args]
        code = self.run_cmd(cmd, key)
        if code != 0:
            raise RuntimeError(f"{script} 退出码 {code}，见上方日志")

    # ---------- 主流程 ----------
    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _plan_steps(self) -> None:
        if self.tool == "convert":
            self.steps = [{"key": "convert", "label": "转换格式", "status": "pending", "pct": 0}]
            return
        if self.tool == "key":
            self.steps = [{"key": "key", "label": "绿幕抠图", "status": "pending", "pct": 0}]
            return
        if self.mode == "slice":
            # 一次列全：这条路一遍跑到底（挑完直接渲），中途不停。
            # 改选重渲时步骤表不重建，进度条从 0 重走比跳回「4/4 → 0/2」好懂。
            self.steps = [
                {"key": "prepare", "label": "检查素材", "status": "pending", "pct": 0},
                {"key": "transcribe", "label": "语音转写", "status": "pending", "pct": None},
                {"key": "segment", "label": "切分话题段", "status": "pending", "pct": None},
                {"key": "pick", "label": "挑高光", "status": "pending", "pct": None},
                {"key": "render", "label": "渲染切片", "status": "pending", "pct": 0},
                {"key": "cover", "label": "每条出封面", "status": "pending", "pct": None},
                {"key": "audit", "label": "逐条体检", "status": "pending", "pct": None},
            ]
            return
        if self.rerender:
            # 只重渲：转写/删减/配音三步本来就不跑，放进进度条只会让人等不存在的东西
            steps = [{"key": "render", "label": "渲染成片", "status": "pending", "pct": 0}]
            if self.cover:
                steps.append({"key": "cover", "label": "重贴封面", "status": "pending", "pct": None})
            steps.append({"key": "audit", "label": "成片体检", "status": "pending", "pct": None})
            self.steps = steps
            return
        if self.no_cut:
            # 不剪片：只有拼接 + 保留 + 配音，没有转写和删减——这两步本来就不该跑，
            # 列出来会让人以为还要等模型判哪句该删。
            steps = [{"key": "prepare", "label": "检查素材", "status": "pending", "pct": 0}]
            if len(self.videos) > 1:
                steps.append({"key": "merge", "label": "统一画幅并拼接", "status": "pending", "pct": 0})
            steps.append({"key": "keep", "label": "不剪片：整条保留", "status": "pending", "pct": None})
            if self.voiceover:
                steps.append({"key": "voice", "label": "生成旁白", "status": "pending", "pct": None})
            steps.append({"key": "render", "label": "渲染成片", "status": "pending", "pct": 0})
            if self.cover:
                steps.append({"key": "cover", "label": "做封面并贴到片头", "status": "pending", "pct": None})
            steps.append({"key": "audit", "label": "成片体检", "status": "pending", "pct": None})
            self.steps = steps
            return
        steps = [{"key": "prepare", "label": "检查素材", "status": "pending", "pct": 0}]
        if len(self.videos) > 1:
            steps.append({"key": "merge", "label": "统一画幅并拼接", "status": "pending", "pct": 0})
        if self._mute_all():
            # 关掉原片声音 = 不要这段原声，不是不要剪辑。转写只服务于「按人声剪」，
            # 而按人声剪会把环境声当画外音挖掉（实测 6.8s 素材剪掉 52%），所以这条路不转写；
            # 短片整条留、长片按镜头挑，由 plan.py --mute 决定（它要先探时长）。
            steps.append({"key": "keep", "label": "静音处理（不转写）",
                          "status": "pending", "pct": None})
        else:
            steps += [
                {"key": "transcribe", "label": "语音转写", "status": "pending", "pct": None},
                {"key": "plan", "label": "AI 判断删减", "status": "pending", "pct": None},
            ]
        if self.voiceover:
            steps.append({"key": "voice", "label": "生成旁白", "status": "pending", "pct": None})
        steps.append({"key": "render", "label": "渲染成片", "status": "pending", "pct": 0})
        if self.cover:
            steps.append({"key": "cover", "label": "做封面并贴到片头", "status": "pending", "pct": None})
        steps.append({"key": "audit", "label": "成片体检", "status": "pending", "pct": None})
        self.steps = steps

    def _word_count(self) -> int:
        assert self.edit_dir
        files = sorted((self.edit_dir / "transcripts").glob("*.json"))
        if not files:
            return 0
        data = json.loads(files[0].read_text(encoding="utf-8"))
        return len(data.get("words") or [])

    def _edl_duration(self) -> float:
        assert self.edit_dir
        edl = json.loads((self.edit_dir / "edl.json").read_text(encoding="utf-8"))
        return sum(s["end"] - s["start"] for s in edl["segments"])

    def _mute_info(self) -> dict:
        """静音路这次到底是「整条保留」还是「按镜头挑」，由 plan.py 写在 edl.mute 里。"""
        assert self.edit_dir
        try:
            edl = json.loads((self.edit_dir / "edl.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        info = edl.get("mute")
        if not isinstance(info, dict):
            # 老作业没有这个字段：按「整条保留」处理（那是当时的语义）
            return {"mode": "keep", "kept": sum(s["end"] - s["start"] for s in edl["segments"]),
                    "total": edl.get("duration")}
        info["total"] = edl.get("duration")
        info["segs"] = len(edl.get("segments") or [])
        return info

    def _voice_line(self) -> str:
        """配音这一行怎么写。走本机语音时要把「为什么换」说出来，
        别让人以为还是 edge 那个音色——换过之后声音差一截，得先有个交代。
        """
        name = {"local": "本机语音", "edge": "edge-tts"}.get(self.tts_backend, "配音")
        return name + "可用" + (f"（{self.tts_why}）" if self.tts_why else "")

    def _should_voice(self) -> tuple[bool, str]:
        """要不要跑 tts.py，顺带一句说给日志听的理由。

        素材本身有人说话就不配音，否则两个人在讲同一件事。但用户勾了「去掉原片声音」
        时这个理由不成立：原声整条不进成片，不补旁白就是一条静音片。只看「素材有没有
        人声」会漏掉这一层——实测过一条 6.8s 的喂鸽子素材：原片有人声，用户关掉原声
        想要新旁白，voice 照样被跳过，成片一点声音没有，字幕还是原片那句「他上大学了」。
        """
        if not self.voiceover:
            return False, ""
        # P24：配音服务用不了就别跑——tts 会在合成那一步抛，前面的剪和写全白做。
        # 用户自己粘了稿也一样：念不出来就是念不出来。
        if not self.tts_ok:
            return False, f"配音服务用不了（{self.tts_why}），这条不配旁白：画面照常剪"
        if not self.llm_ok and not self.script.strip():
            # 没模型写不了稿；写成空稿等于把原声去掉又没人说话
            return False, f"模型不可用（{self.llm_why}），写不了旁白：这条不配音"
        if self.no_cut:
            # 不剪片这条路不转写，稿子只能按主题写。主题是空的就不写：
            # tts 会在「需要旁白但没主题」那一步抛，整条已经拼好的片子白跑。
            if not self._topic_for_ai() and not self.script.strip():
                return False, ("不剪片：主题是空的，写不了旁白，这条只拼接画面。"
                               "写一句主题（或把稿子填进文案框）就会配")
            if self._mute_all():
                return True, "不剪片 + 关掉原片声音：按主题写一段旁白，整条画面原样保留。"
            if self.src_audio:
                return True, ("不剪片：不转写，按主题写一段旁白；原片声音还在，"
                              "旁白会和人声叠在一起（只想留旁白就取消勾选「保留原片声音」）。")
            return True, "不剪片：素材没有声音，按主题写一段旁白配上去。"
        words = self._word_count()
        if words == 0:
            # 静音这条路不转写，词数必然为 0：把理由说出来，别让它看起来像「素材没人声」
            if self._mute_all():
                return True, "关掉了原片声音，这一版不转写：按主题和画面写一段旁白。"
            return True, ""
        if self._mute_all():
            return True, f"素材里有 {words} 个词的人声，已关掉原片声音，改按主题写旁白。"
        return False, "素材里有人声，跳过自动配音。"

    def _note_muted(self) -> None:
        """去掉原片声音是用户明确勾的选择，但有两种后果用户不一定想到，说出来。"""
        assert self.edit_dir
        words = self._word_count()
        has_voice = (self.edit_dir / "voiceover.json").exists()
        info = self._mute_info()
        if info.get("mode") == "pick":
            kept = float(info.get("kept") or 0)
            total = float(info.get("total") or 0)
            segs = info.get("segs") or 0
            self.degrade("audio.muted_pick",
                         f"关掉了原片声音，这一版不转写：按镜头挑出 {segs} 段共 {kept:.1f}s"
                         f"（原片 {total:.1f}s），挑掉的是画面不动、也没环境声的空镜；"
                         "想改哪一段，出片后在编辑器里调")
        elif self.no_cut:
            # 「这条不长」是静音路短片分支的说法；不剪片可能是很长的素材，
            # 不能借那句，否则日志在骗人。
            self.degrade("audio.no_cut_keep",
                         "不剪片 + 关掉了原片声音：整条画面保留，声音由旁白来；"
                         "要剪哪里，出片后在编辑器里剪")
        else:
            self.degrade("audio.keep_all",
                         "关掉了原片声音：这条不长，不转写也不切，整条画面都留着，"
                         "声音由旁白来；要剪哪里，出片后在编辑器里剪")
        if words > 0:
            # 有旁白时字幕会跟着旁白重做，原片那几句连字幕都不在了——说「字幕还在」是错的
            self.degrade("audio.muted_speech",
                         f"原片里有 {words} 个词的人声，已去掉；音轨换成新写的旁白，原话不再出现"
                         if has_voice else
                         f"原片里有 {words} 个词的人声，去掉原片声音后这些话听不到（字幕还在）")
        if not has_voice and not self.music:
            self.degrade("audio.silent",
                         "去掉了原片声音，又没有旁白和配乐，这条成片是静音的")

    def _fit_picture_to_voice(self) -> None:
        """旁白说完就收画面。

        手写稿常常比画面短：这次 136 字念下来 23.4s，画面 40.8s，最后 16.4s 一句声音
        都没有、画面也不动，看着像卡住。配音是主线、画面是配的，所以让画面跟着声音收，
        比把语速压到 -12% 硬拖 16 秒好听。

        三种不裁的情况：
        - **有配乐**：留白是有声音的，不是死寂；剪短反而丢了画面；
        - **不剪片**（P27）：用户点名整条保留，砍尾巴就违背了这条路的定义；
        - **时间线被编辑过**（有 project.json）：那是人剪的，见 `project.fit_edl`。
        """
        assert self.edit_dir
        if self.music:
            return
        try:
            vo = json.loads((self.edit_dir / "voiceover.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        voice = float(vo.get("duration") or 0.0)
        total = self._edl_duration()
        if voice <= 0 or total <= 0:
            return
        if self.no_cut:
            # 用户点名「不剪片」：旁白比画面短也不许砍画面，这是这条路的定义。
            self.log(f"不剪片：画面 {total:.1f}s 原样留着，旁白 {voice:.1f}s"
                     + (f"；最后 {total - voice:.1f}s 只有画面" if total > voice else ""))
            return
        # 只补半秒呼吸：最后一句说完立刻黑场会显得被切了
        want = round(voice + 0.6, 3)
        # 缺口不到 2 秒不值得动时间线——那是正常的收尾留白
        if want >= total - 2.0:
            return
        got = project.fit_edl(self.edit_dir, want)
        if not got:
            self.log(f"旁白 {voice:.1f}s，画面 {total:.1f}s；这条时间线动过（或你说了要保留某几秒），"
                     "不自动收短")
            return
        self.log(f"旁白 {voice:.1f}s 说完，画面从 {got['was']:.1f}s 收到 {got['now']:.1f}s"
                 f"（砍掉 {got['cut']:.1f}s 没人声的尾巴）")
        self.degrade("voice.fit_picture",
                     f"旁白只有 {voice:.1f}s，画面按它收到 {got['now']:.1f}s："
                     f"原画面前 {got['was']:.1f}s 里后 {got['cut']:.1f}s 没人声。"
                     "想保留整段画面，就在文案里多写几句")

    def _topic_for_ai(self) -> str:
        """给模型和文件名用的主题。

        主题框里可能还写着剪法和要求（「LOCAL CUT 演示 保留前面10秒 旁白要符合主题」），
        整句喂给模型，稿子会去写「保留」「十秒」这件事；整句当文件名，下载下来是
        「LOCAL CUT 演示 保留前面10秒 旁白要…」这种被硬切一半的一串。
        剥掉之后的才给 plan/tts/封面/作业目录名/下载名。
        """
        return brief.parse(self.topic).topic.strip()

    # ---------- 逐条素材的设置（P28） ----------
    def _clip_opts(self) -> list[dict]:
        """把 `self.clips` 对齐到 `self.videos` 的顺序。

        认路径不认顺序：前端可以删、可以上下移，按数组下标对会把 B 段的设置
        套到 A 段上——声音和字幕都是「听得出来」的东西，套错了很难查。
        """
        raw = {}
        for c in self.clips or []:
            if isinstance(c, dict) and c.get("path"):
                raw[clip_key(c["path"])] = c
        out = []
        for v in self.videos:
            c = raw.get(clip_key(v)) or {}
            out.append({
                "path": v,
                "name": Path(v).name,
                "keep_audio": _tri(c.get("keep_audio")),
                "keep_subs": _tri(c.get("keep_subs")),
                "note": str(c.get("note") or "").strip(),
            })
        return out

    def _audio_keeps(self) -> list[bool]:
        """这一段到底留不留原声。没单独设过就跟全局「保留原片声音」走。"""
        return [o["keep_audio"] if o["keep_audio"] is not None else (not self.mute_source)
                for o in self._clip_opts()]

    def _audio_mixed(self) -> bool:
        """有的段要原声、有的段不要。这种单子不能整条 `--mute-source`。"""
        keeps = self._audio_keeps()
        return bool(keeps) and any(keeps) and not all(keeps)

    def _clip_notes(self) -> str:
        """备注拼成一句交给写稿：第几段 + 文件名 + 用户写的话。

        只进写稿，不进标题：备注是「这段要讲什么」，不是封面文案。
        """
        parts = [f"第{i+1}段（{o['name']}）：{o['note']}"
                 for i, o in enumerate(self._clip_opts()) if o["note"]]
        return "；".join(parts)

    def _mute_all(self) -> bool:
        """整条素材都不留原声。跟 `mute_source` 的区别是它认「逐条设置」。

        一条素材都没登记（工具任务、单元测试里手搭的 Job）时退回看总开关：
        逐条设置是附加信息，不能因为「没填」就把用户勾的「去掉原片声音」丢了。
        """
        keeps = self._audio_keeps()
        if not keeps:
            return self.mute_source
        return not any(keeps)

    def _clip_marks(self) -> list[dict]:
        """每段在成片时间线上的区间（「不盖字幕」按它避让）。

        多段拼接时用拼接时算好的那份；单条素材就是 0–总长一整段。
        重渲返回空：那时时间线是用户手改过的，逐段区间对不上，
        硬套会把字幕避让挪到错的地方。
        """
        if self.rerender:
            return []
        spans = getattr(self, "_clip_spans", None)
        if spans:
            return spans
        opts = self._clip_opts()
        if not opts or not self.edit_dir:
            return []
        total = 0.0
        try:
            edl = json.loads((self.edit_dir / "edl.json").read_text(encoding="utf-8"))
            total = float(edl.get("duration") or 0)
        except (OSError, json.JSONDecodeError, ValueError):
            return []
        if total <= 0:
            return []
        return [{"name": opts[0]["name"], "start": 0.0, "end": round(total, 3),
                 "keep_audio": opts[0]["keep_audio"], "keep_subs": opts[0]["keep_subs"],
                 "note": opts[0]["note"]}]

    def _write_clip_marks(self, cfg: dict) -> None:
        """把逐段设置钉进 edl.json：render 不读 Job，只读 edl。"""
        assert self.edit_dir
        marks = self._clip_marks()
        if not marks:
            return
        p = self.edit_dir / "edl.json"
        try:
            edl = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        edl["clips"] = marks
        try:
            p.write_text(json.dumps(edl, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError as e:
            self.log(f"  [注意] 逐段设置没能写进剪辑清单（{type(e).__name__}）："
                     "成片照出，只是字幕不会按段避让")
            return
        off = [m for m in marks if m.get("keep_subs") is False]
        if off:
            self.log("不盖字幕的段：" + "、".join(
                f"第{i+1}段 {m['name']}（{m['start']:.1f}–{m['end']:.1f}s）"
                for i, m in enumerate(marks) if m.get("keep_subs") is False)
                + " → 这些时间段原片自带字幕，我们的字幕避开")

    def _analyse_and_voice(self, source: Path) -> None:
        """转写 → 删减 → 配音。只有新建工程走这三步；「出成片」重渲时全部跳过。"""
        b = brief.parse(self.topic)
        topic = b.topic.strip()
        if b.said:
            self.log("主题里读出剪法：" + "、".join(b.said) + " → "
                     + (f"开头 {b.head:g}s" if b.head else "")
                     + ("、" if b.head and b.tail else "")
                     + (f"结尾 {b.tail:g}s" if b.tail else "")
                     + " 不剪（其余照常挑）；主题按「" + (topic or "没写") + "」走")
        if b.wants:
            self.log("主题里读出要求：" + "；".join(
                f"{brief.KIND_CN[k]}「{t}」" for k, t in b.wants)
                + " → 交给写稿/封面照做，不进标题和文件名")
        if b.no_cut:
            self.log("主题里读出：不剪片，整条直接出片（多段素材只拼接、不删减）")
        keep_args: list[str] = []
        if b.head > 0:
            keep_args += ["--keep-head", f"{b.head:g}"]
        if b.tail > 0:
            keep_args += ["--keep-tail", f"{b.tail:g}"]

        if self.no_cut:
            # 不剪片：整条保留，不转写也不挑剪——就是用户说的「直接拼接成一个视频」。
            # 头尾秒数在这条路上没有意义（没有「剪」这回事），说出来别让人以为被忽略。
            if b.head or b.tail:
                self.log("不剪片优先：头尾秒数不用了，整条画面都留着")
            self.mark("keep", "running")
            plan_args = [str(source), "--edit-dir", str(self.edit_dir), "--keep-all"]
            if topic:
                plan_args += ["--topic", topic]
            self.run_helper("plan.py", plan_args, "keep")
            self.mark("keep", "done", 100)
        elif self._mute_all() or self.silent_only:
            # 静音：不转写。短片整条保留，长片按镜头挑（见 plan.write_mute_plan）——
            # ASR 在这条路上只剩副作用：它标出的「有声无字」会被 plan 当画外音黑洞挖掉。
            # silent_only 是同一条路：素材本来就没有音轨，转写必然失败，只剩画面可看。
            self.mark("keep", "running")
            self.run_helper("plan.py", [str(source), "--edit-dir", str(self.edit_dir),
                                        "--topic", topic, "--mute", *keep_args], "keep")
            info = self._mute_info()
            self.set_label("keep", ("按镜头挑剪" if info.get("mode") == "pick"
                                    else "整条保留")
                           + ("（没有音轨）" if self.silent_only else "（不转写）"))
            self.mark("keep", "done", 100)
        elif self.audio_only:
            # 模型用不了：读不懂内容，只能认「哪几秒有人在说话」，按它剪
            self.mark("plan", "running")
            self.run_helper("plan.py", [str(source), "--edit-dir", str(self.edit_dir),
                                        "--topic", topic, "--audio", *keep_args], "plan")
            self.mark("plan", "done", 100)
        else:
            self.mark("transcribe", "running")
            self.run_helper("transcribe.py", [str(source), "--edit-dir", str(self.edit_dir)],
                            "transcribe")
            self.mark("transcribe", "done", 100)

            self.mark("plan", "running")
            plan_args = [str(source), "--edit-dir", str(self.edit_dir)]
            if topic:
                plan_args += ["--topic", topic]
            # 素材本身碎（重说+画外音占多数）时安全阀会误伤，Web 端一次性放宽到 0.85，
            # 由「实际剪掉比例」那条告警负责提示用户片子会很短。
            plan_args += ["--max-cut-ratio", "0.85", *keep_args]
            self.run_helper("plan.py", plan_args, "plan")
            self.mark("plan", "done", 100)

        if self.voiceover:
            need, why = self._should_voice()
            if not need:
                self.mark("voice", "skipped")
                if why:
                    self.log(why)
                if not self.tts_ok or (not self.llm_ok and not self.script.strip()):
                    # 「素材里本来有人声」是正常判断，不用报降级；能力缺失才要报
                    self.degrade("voice.unavailable", why)
            else:
                if why:
                    self.log(why)
                self.mark("voice", "running")
                args = ["--edit-dir", str(self.edit_dir),
                        "--duration", f"{self._edl_duration():.3f}",
                        "--topic", topic,
                        # 让 tts 抽帧看画面：不给这个，稿子只能照主题编
                        "--source", str(source)]
                voice_want = b.want("voice")
                # P28：逐条备注也交给写稿——「第2段讲产品演示」这种话只有在写稿时有用。
                # 放进 want 而不是另开一个参数：写稿只有一条「要求」通道，多开一条要两处维护。
                notes = self._clip_notes()
                if notes:
                    voice_want = "；".join(x for x in (voice_want, notes) if x)
                    self.log(f"逐条备注交给写稿：{notes}")
                if voice_want:
                    args += ["--want", voice_want]
                if self.script.strip():
                    args += ["--text", self.script.strip()]
                self.run_helper("tts.py", args, "voice")
                self.mark("voice", "done", 100)
                # 配音出来后才知道真实时长：稿子比画面短、又没有配乐，就把画面收到声音结束
                self._fit_picture_to_voice()
                if self.no_cut and not self._mute_all() and self.src_audio:
                    # 不剪片 + 保留原声 + 配旁白：两条人声会同时在。用户在页面上能听出来，
                    # 但日志里先说一句，免得以为是配错了。
                    self.degrade("voice.over_source",
                                 "不剪片：原片声音保留着，旁白会和人声叠在一起；"
                                 "只想留旁白就取消勾选「保留原片声音」再跑一遍")

        if self._mute_all():
            self._note_muted()
        if self.silent_only:
            self.degrade("source.no_audio_plan",
                         "这条素材没有音轨：不转写，按镜头挑着剪，画面照常出片"
                         "（转写在没音轨的素材上跑不通）")

    def _rerender_source(self) -> Path:
        """重渲的素材从 edl.json 里取。取不到就直说，别让 render 报一句看不懂的错。"""
        assert self.edit_dir
        try:
            edl = json.loads((self.edit_dir / "edl.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            raise RuntimeError(f"读不了 edl.json：{e}") from e
        raw = (edl.get("source") or "").strip()
        if not raw:
            raise RuntimeError("edl.json 里没有 source，不知道拿哪条素材重渲")
        src = Path(raw)
        if not src.exists():
            raise RuntimeError(f"素材不在了：{src}")
        self.log(f"只重渲：不重跑转写/删减/配音，直接用现成的 edl.json（{src.name}）")
        return src.resolve()

    # ---------- 工具任务（P11） ----------
    def _run_tool(self, cfg: dict) -> None:
        if self.tool == "convert":
            return self._run_convert(cfg)
        if self.tool == "key":
            return self._run_key(cfg)
        raise RuntimeError(f"未知工具：{self.tool}")

    def _run_key(self, cfg: dict) -> None:
        src = Path(self.videos[0])
        info = convert.probe_streams(cfg, src)
        if not info["has_video"]:
            raise RuntimeError("这条没有画面，抠不了")
        opts = keying.normalize(self.tool_opts)
        self.log(keying.describe(opts))
        out_dir = Path(self.out_dir)
        spec = keying.OUT_FORMATS[opts["format"]]
        out = convert.unique_out(out_dir, src, "key", spec["ext"])
        cmd = keying.build_cmd(cfg, src, out, opts, (info["width"], info["height"]))
        self.mark("key", "running")
        if self.run_cmd(cmd, "key", total=info["duration"]) != 0:
            raise RuntimeError("抠图失败，见上方日志")
        self.mark("key", "done", 100)
        size = out.stat().st_size if out.exists() else 0
        self.outputs.append({
            "name": out.name,
            "label": "已抠图",
            "size": _human(size),
            "url": f"/api/tools/file?d={quote(str(out_dir))}&n={quote(out.name)}",
            "mime": "application/octet-stream",
        })
        self.log(f"→ {out}")

    def _run_convert(self, cfg: dict) -> None:
        files = [Path(v) for v in self.videos]
        target = str(self.tool_opts.get("target") or "mp4")
        audio_only = bool(self.tool_opts.get("audio_only"))
        out_dir = Path(self.out_dir)
        self.mark("convert", "running")
        done, failed = 0, []
        for i, src in enumerate(files):
            self._check()
            plan = convert.plan_convert(cfg, src, target, audio_only)
            if not plan["ok"]:
                self.log(f"{src.name}：{plan['error']}")
                failed.append(src.name)
                continue
            self.log(f"{src.name} — {plan['reason']}")
            out = convert.unique_out(out_dir, src, target, plan["ext"])
            # 单个文件才给 total：多个文件时进度条会每个重走一遍，看着像卡住
            total = plan["info"]["duration"] if len(files) == 1 else None
            if self.run_cmd(convert.build_cmd(cfg, src, out, plan), "convert", total=total) != 0:
                self.log(f"{src.name}：转换失败，见上方 ffmpeg 输出")
                failed.append(src.name)
                continue
            done += 1
            size = out.stat().st_size if out.exists() else 0
            self.outputs.append({
                "name": out.name,
                "label": "换壳（无损）" if plan["mode"] == "copy" else "已重编",
                "size": _human(size),
                "url": f"/api/tools/file?d={quote(str(out_dir))}&n={quote(out.name)}",
                "mime": "application/octet-stream",
            })
            self.log(f"→ {out}")
            self.bump("convert", (i + 1) / max(1, len(files)) * 100)
        self.mark("convert", "done" if not failed else "failed", 100)
        if not done:
            raise RuntimeError("一个都没转成，见上方日志")
        if failed:
            self.log(f"有 {len(failed)} 个没转成：" + "、".join(failed))

    def _apply_brief(self) -> None:
        """把主题框里读出来的「不剪片」并进作业设置。

        必须在排进度条之前跑：否则页面会列出「语音转写 / AI 判断删减」，
        而这条路上它们根本不会跑。
        """
        if brief.parse(self.topic).no_cut and not self.no_cut:
            self.no_cut = True
            self.log("主题里读出「不剪片」：这条只拼接、不删减，整条画面保留")

    def _run(self) -> None:
        self.status = "running"
        # 先报版本：两台电脑跑同一个技能时，日志一对比就知道哪台上的代码旧了
        self.log(f"代码版本 {version.line()}")
        self._apply_brief()
        self._plan_steps()
        try:
            cfg = config.load()
            if self.offline:
                # 与子进程的 VU_OFFLINE 同一个意思：这一轮绝不走线上。
                # 只改内存里这份，不写回 config.json——离线是这一单的选择，不是全局设置。
                cfg["llm"]["mode"] = "local"
                cfg["llm"]["fallback_to_online"] = False
                self.log("离线模式：模型只连本地服务，配音用本机语音，转写用本机模型（不联网）")
            config.require_binaries(cfg)
            if self.tool:
                self._run_tool(cfg)
                self.status = "done"
                self.log("完成。")
                return
            if self.mode == "slice":
                self._prepare(cfg)
                self._run_slice_stage1(cfg)
                # 挑完直接渲，不再等人勾选：转写已经等过一次，让人再点一次没有意义。
                # 出来的片子留在原地，不满意可以改选重渲（resume_slice）。
                self._run_slice_stage2(cfg)
                self.status = "done"
                self.log("完成。")
                return
            if self.rerender:
                source = self._rerender_source()
            else:
                self._prepare(cfg)
                source = self._merge_if_needed(cfg)
                self._analyse_and_voice(source)
                # plan 会重写 edl.json，画幅必须在这之后落盘
                self._write_canvas(cfg)
                # P28：每段在时间线上的位置 + 「不盖字幕」的区间，也写在 plan 之后
                self._write_clip_marks(cfg)

            self.mark("render", "running")
            # 取在 render 之前：cover.py 会整段重写 final.mp4，取在它后面等于自己 stat 自己
            self.render_started_ns = time.time_ns()
            render_args = [str(source), "--edit-dir", str(self.edit_dir)]
            if self.music:
                render_args += ["--music", self.music]
            if not self.burn_subs:
                render_args += ["--no-subs"]
            # 整条都不留原声才走 `--mute-source`。有一段要留原声时不能整条静音——
            # 那一段的原声已经在拼接时按段保下来了（见 _merge_if_needed）。
            if self._mute_all():
                render_args += ["--mute-source"]
            elif self._audio_mixed():
                self.log("原声按段来：留的那几段照留，其余段在拼接时已换成静音")
            if self.sub_font.strip():
                render_args += ["--font", self.sub_font.strip()]
            self.run_helper("render.py", render_args, "render")
            self.mark("render", "done", 100)

            if self.cover:
                self._make_cover()

            self._persist_degradations()
            self._audit()

            self._collect_outputs()
            self.status = "done"
            self.log("完成。")
        except Cancelled:
            self.status = "cancelled"
            self.log("已取消。")
        except Exception as e:  # noqa: BLE001 - 任何异常都要变成页面上的原话
            self.status = "failed"
            self.error = str(e)
            self.fail_running_step()
            self.log(f"[失败] {e}")
        finally:
            self.finished = time.time()

    # ---------- 长片切片（P12） ----------
    def _run_slice_stage1(self, cfg: dict) -> None:
        """转写 → 段落化 → 挑高光。跑完就停，等用户勾选。

        不走 `_analyse_and_voice`：那条路会跑 plan（判删哪些句），而切片要的是
        相反的判断（哪几段值得留），两件事不能串在一起。
        """
        if len(self.videos) > 1:
            raise RuntimeError("切片只处理一条素材；多条素材请先拼成一条再切")
        assert self.edit_dir
        source = Path(self.videos[0])

        self.mark("transcribe", "running")
        self.run_helper("transcribe.py", [str(source), "--edit-dir", str(self.edit_dir)],
                        "transcribe")
        self.mark("transcribe", "done", 100)

        tr_path = self.edit_dir / "transcripts" / f"{source.stem}.json"
        if not tr_path.exists():
            raise RuntimeError(f"转写没出结果：{tr_path.name}")
        tr = json.loads(tr_path.read_text(encoding="utf-8"))

        self.mark("segment", "running")
        segs = segment.build(tr["phrases"])
        self.mark("segment", "done", 100)
        if not segs:
            raise RuntimeError("没识别到成段的内容，这条素材可能没有说话")
        st = segment.stats(segs)
        self.log(f"切分话题段：{len(tr['phrases'])} 句 → {st['count']} 段"
                 f"（每段 {st['chars_min']}~{st['chars_max']} 字）")

        opts = self.slice_opts
        want = int(opts.get("want") or 8)
        min_s = int(opts.get("min_s") or 15)
        max_s = int(opts.get("max_s") or 60)

        self.mark("pick", "running")
        raw, notes = pick.ask(cfg, segs, tr["phrases"], want=want,
                              min_s=min_s, max_s=max_s, topic=self._topic_for_ai())
        self.mark("pick", "done", 100)
        for n in notes:
            self.log(f"  模型说明：{n}")

        cands = slices.normalize(raw, tr["phrases"], min_s=min_s, max_s=max_s)
        self.candidates = cands
        if not cands:
            raise RuntimeError("没挑出符合时长的片段：把时长区间放宽，或换一条素材")
        self.log(f"挑了 {len(cands)} 条候选：")
        for c in cands:
            self.log(f"  {c['id']}. {c['dur']}s  {c['title']}")
        (self.edit_dir / "candidates.json").write_text(
            json.dumps(cands, ensure_ascii=False, indent=1), encoding="utf-8")

    def resume_slice(self, ids: list[int]) -> None:
        """改选之后重渲。只覆盖被选中的那几条，没勾的旧文件留在原地不动。

        状态**必须同步置位**：线程起来之前前端还会轮询一次，那时若仍读到旧状态，
        页面就会以为这一轮还没开始——上一版的「点了渲染页面卡住」就是这么来的。
        """
        self.chosen = [int(i) for i in ids]
        self.status = "running"
        self.finished = 0.0
        self._thread = threading.Thread(target=self._rerun_slice, daemon=True)
        self._thread.start()

    def _rerun_slice(self) -> None:
        try:
            cfg = config.load()
            config.require_binaries(cfg)
            self._run_slice_stage2(cfg)
            self.status = "done"
            self.log("完成。")
        except Cancelled:
            self.status = "cancelled"
            self.log("已取消。")
        except Exception as e:  # noqa: BLE001
            self.status = "failed"
            self.error = str(e)
            self.fail_running_step()
            self.log(f"[失败] {e}")
        finally:
            self.finished = time.time()

    def _slice_canvas(self, cfg: dict) -> dict | None:
        """切片的画幅：比例选了「原样」就返回 None（按原片出），与主流程同一套规则。"""
        cv = self._canvas(cfg)
        if not cv:
            return None
        w, h, fps, fit = cv
        return {"width": w, "height": h, "fps": fps, "fit": fit}

    def _run_slice_stage2(self, cfg: dict) -> None:
        """渲染切片 + 每条出封面 + 校验 + 收集产物。

        第一次跑用全部候选（自动出片），改选后重跑时用 self.chosen。
        文件名是「01-主题.mp4」，重渲自然覆盖同一条，不选的不受影响。
        """
        assert self.edit_dir
        source = Path(self.videos[0])
        tr = json.loads((self.edit_dir / "transcripts" / f"{source.stem}.json")
                        .read_text(encoding="utf-8"))

        ids = self.chosen or [int(c["id"]) for c in self.candidates]
        picked = [c for c in self.candidates if int(c["id"]) in ids]
        if not picked:
            raise RuntimeError("没有勾选任何切片")
        self.chosen = [int(c["id"]) for c in picked]
        self.log(f"渲染 {len(picked)} 条切片…")

        self.mark("render", "running", 0)
        if self.sub_font.strip():
            # 与 render.py 的 --font 同义：不写死，跟着「字幕字体」走
            cfg["subtitle"]["font"] = self.sub_font.strip()
        done, failed = slices.render_all(
            cfg, source, tr, picked, self.edit_dir,
            # 烧不烧字幕跟着主表单那个勾走（切片并回自动剪辑之后只有一处开关）
            with_subs=self.burn_subs,
            canvas=self._slice_canvas(cfg))
        self.mark("render", "done", 100)
        if not done:
            raise RuntimeError("一条都没渲出来，见上方日志")

        if self.cover:
            self._make_slice_covers(done, cfg)
        else:
            self.mark("cover", "skipped")

        self.mark("audit", "running")
        bad = self._verify_slices(cfg, done)
        self.mark("audit", "done", 100)

        self._collect_slice_outputs()
        for f in failed:
            self.log(f"  [失败] {f.get('title') or f.get('id')}：{f['error'][:120]}")
        if failed:
            self.degrade("slice.render_failed",
                         f"{len(failed)} 条切片没渲出来，其余 {len(done)} 条可用")
        if bad:
            self.degrade("slice.verify", f"{len(bad)} 条切片校验没过：{'、'.join(bad)}")

    def _make_slice_covers(self, done: list[dict], cfg: dict) -> None:
        """每条切片一张封面，标题直接用候选标题——不再让模型另起一个，
        否则同一个片段两次出片会得到两个不同的封面标题，对不上号。

        封面**贴到第一帧**，跟整条成片一个规矩：平台上传时首帧就是封面卡，
        不用再单独传一张图。字幕由 cover.py 自己整体后移，不会和画面错位。
        """
        self.mark("cover", "running")
        miss = 0
        for d in done:
            p = Path(d["path"])
            args = [str(p), "--edit-dir", str(p.parent),
                    "--title", _cover_title(d.get("title") or p.stem),
                    "--out", f"{p.stem}.cover.jpg"]
            # 抽帧优先用「没烧字幕的那一版」：带字幕的封面图底部会多一句台词，
            # 整条成片的封面没这个毛病，切片不该两样
            src = d.get("cover_src") or ""
            if not (src and Path(src).exists()):
                # 重渲过的切片第一帧已经是上一版的封面卡，抽帧要避开它
                body = p.parent / ".work" / f"{p.stem}.body.mp4"
                src = str(body) if body.exists() else ""
            if src:
                args += ["--source", src]
            if self.cover_font.strip():
                args += ["--font", self.cover_font.strip()]
            code = self.run_cmd([sys.executable, "-u", str(HELPERS / "cover.py"), *args],
                                "cover")
            if code != 0:
                miss += 1
                self.log(f"[警告] {p.name} 封面没做出来，切片本身仍然可用")
        if miss:
            self.degrade("slice.cover", f"{miss} 条切片没有封面（片子本身可用）")
            self.mark("cover", "failed")
        else:
            self.mark("cover", "done", 100)

    def _verify_slices(self, cfg: dict, done: list[dict]) -> list[str]:
        """切片不做完整 audit：那七项是给「整条成片」设计的（响度、节奏、封面位置），
        切片的对错标准不一样——时长对得上、有画面有声音，就够了。"""
        # 封面贴到第一帧之后，成片比候选区间长出这一段，时长要按 head 一起算
        head = float((cfg.get("cover") or {}).get("head_seconds") or 0)
        bad: list[str] = []
        for d in done:
            p = Path(d["path"])
            try:
                info = convert.probe_streams(cfg, p)
            except Exception:  # noqa: BLE001 - 单条读不出来不该带走整批
                bad.append(p.name)
                self.log(f"  [警告] {p.name} 读不出来")
                continue
            if not info["has_video"] or not info["has_audio"]:
                bad.append(p.name)
                self.log(f"  [警告] {p.name} 缺画面或音轨")
                continue
            drift = abs(float(info["duration"]) - (float(d["dur"]) + head))
            if drift > 0.6:
                bad.append(p.name)
                self.log(f"  [警告] {p.name} 实际 {info['duration']:.1f}s，"
                         f"候选 {d['dur']}s + 封面 {head:.1f}s，差 {drift:.1f}s")
        return bad

    def _collect_slice_outputs(self) -> None:
        """产物按目录扫，不按这一轮渲了哪几条——改选重渲只覆盖选中的，
        上一轮渲的其它条还在，它们同样是用户要的东西。

        文件名是「01-主题.mp4」：序号保证按片子顺序排，主题保证下载下来
        一眼能看出是哪条（以前叫 01.mp4，六个下载文件分不清谁是谁）。
        """
        assert self.edit_dir
        titles = {int(c["id"]): c.get("title") or "" for c in self.candidates}
        base = f"/api/jobs/{self.id}/file/slices/"
        out: list[dict] = []
        for p in sorted((self.edit_dir / "slices").glob("*.mp4")):
            m = re.match(r"(\d+)", p.stem)
            if not m:
                continue
            n = int(m.group(1))
            cover = p.with_name(f"{p.stem}.cover.jpg")
            srt = p.with_suffix(".srt")
            label = titles.get(n) or p.stem
            dl = slices.safe_stem(label, p.stem)
            out.append({
                "name": f"slices/{p.name}",
                "label": label,
                "dl": dl + ".mp4",
                "size": _human(p.stat().st_size),
                "url": base + quote(p.name),
                "cover": base + quote(cover.name) if cover.exists() else "",
                "cover_dl": dl + "-封面.jpg",
                "srt": base + quote(srt.name) if srt.exists() else "",
                "srt_dl": dl + ".srt",
                "mime": "video/mp4",
            })
        self.outputs = out
        for o in out:
            self.log(f"产物：{o['name']}  {o['size']}"
                     + ("" if o["cover"] else "（无封面）"))

    def _make_cover(self) -> None:
        assert self.edit_dir
        final = self.edit_dir / "final.mp4"
        if not final.exists():
            self.mark("cover", "skipped")
            return
        if not self.llm_ok and not self.cover_title.strip():
            # 封面标题是模型起的。没有模型就别跑：cover.py 会抛在起标题那一步，
            # 日志上写「封面生成失败」会让人以为片子出了问题，其实只是没标题可用。
            self.mark("cover", "skipped")
            self.log(f"封面跳过：模型不可用（{self.llm_why}），起不了标题")
            self.degrade("cover.no_llm",
                         "这次没做封面：模型不可用，起不了封面标题。"
                         "想封面，就在「封面标题」里自己填一个，或把模型配好再跑")
            return
        self.mark("cover", "running")
        args = [str(final), "--edit-dir", str(self.edit_dir), "--topic", self._topic_for_ai()]
        want = brief.parse(self.topic).want("title")
        if want:
            args += ["--want", want]
        # 抽帧优先用没烧字幕的画面：成片底部的字幕会被封面的标题压住，糊成一团
        plain = self.edit_dir / ".work" / "joined.mp4"
        if plain.exists():
            args += ["--source", str(plain)]
        if self.cover_title.strip():
            args += ["--title", self.cover_title.strip()]
        if self.cover_font.strip():
            args += ["--font", self.cover_font.strip()]
        cmd = [sys.executable, "-u", str(HELPERS / "cover.py"), *args]
        # 封面是附加产物：模型写标题失败也不该让已经渲染好的片子作废
        if self.run_cmd(cmd, "cover") != 0:
            self.mark("cover", "failed")
            self.log("[警告] 封面生成失败，成片仍然可用")
            self.degrade("cover.failed", "封面没做出来（成片仍然可用），这次只有成片和字幕")
            return
        self.mark("cover", "done", 100)

    def _persist_degradations(self) -> None:
        """体检单要带上降级清单，所以先落盘——体检本身在子进程里跑，看不到内存。"""
        assert self.edit_dir
        with self._lock:
            data = [dict(d) for d in self.degradations]
        try:
            (self.edit_dir / "degradations.json").write_text(
                json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass

    def _audit(self) -> None:
        """出片后体检。它不改片子，失败也只是少一份报告，不该把成片作废。"""
        assert self.edit_dir
        final = self.edit_dir / "final.mp4"
        if not final.exists():
            self.mark("audit", "skipped")
            return
        self.mark("audit", "running")
        args = [str(final), "--edit-dir", str(self.edit_dir)]
        if not self.burn_subs:
            args.append("--no-subs")
        if self.cover:
            args.append("--cover")
        if self.render_started_ns:
            # 让体检顺手确认「这个成片是本次出片写的」，而不是上一轮残留
            args += ["--not-before", str(self.render_started_ns)]
        if self.run_cmd([sys.executable, "-u", str(HELPERS / "audit.py"), *args], "audit") != 0:
            self.mark("audit", "failed")
            self.log("[警告] 体检没跑出来，成片仍然可用")
            self.degrade("audit.failed", "成片体检没跑出来，这次没有体检单")
            return
        self.mark("audit", "done", 100)
        try:
            rep = json.loads((self.edit_dir / "final.report.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        bad = [c for c in rep.get("checks") or [] if c.get("status") == "fail"]
        warn = [c for c in rep.get("checks") or [] if c.get("status") == "warn"]
        if bad:
            self.degrade("audit.fail",
                         "体检不合格：" + "；".join(f"{c['label']} {c['detail']}" for c in bad))
        elif warn:
            self.degrade("audit.warn",
                         "体检有 " + f"{len(warn)} 项要留意："
                         + "；".join(c["label"] for c in warn))

    def _probe_services(self, cfg: dict, has_audio: bool) -> None:
        """先探模型和配音，再决定这一轮走哪条路。

        为什么要提前探：模型不可用时，plan 会等到转写完（几十秒、长片几分钟）才抛，
        整条作业作废——而这条片子其实还有另一条路：按人声剪。配音同理，tts 跑到
        合成那一步才失败，前面剪的、写的、算的全白做。

        探出「不能按文稿剪」时的三条去处：
          · 没音轨、有模型 → 按镜头挑（画面还看得懂，转写这条路根本跑不通）；
          · 有音轨、没模型 → 按人声剪（plan --audio），旁白看配音能不能用；
          · 没音轨、也没模型 → 没有画面理解也没有人声可认，直接说清剪不了；
          · 勾了「去掉原片声音」→ 走静音路（按镜头挑），那条路本来就不需要模型。
        """
        self.llm_ok, self.llm_why = llm.ready(cfg)
        if self.offline:
            # 子进程带的是 LOCAL_CUT_TTS=local（见 _env），本进程也得按同一条路探：
            # 否则日志写「edge-tts 可用」，实际念的却是本机音色，解释不了声音为什么变了。
            ok, why = tts.local_ready()
            self.tts_ok, self.tts_backend = ok, ("local" if ok else "")
            self.tts_why = why
        else:
            self.tts_ok, self.tts_why, self.tts_backend = tts.ready()
        self.log("模型：" + ("可用" if self.llm_ok else f"不可用（{self.llm_why}）")
                 + "；配音：" + (self._voice_line() if self.tts_ok
                                 else f"不可用（{self.tts_why}）"))

        # 切片/重渲/工具任务不走这条判断（切片要模型挑高光，重渲根本不用模型）；
        # 不剪片也不用：这条路不转写、不挑剪，模型只用来写稿和起标题，
        # 没有模型也不该在这里就判「剪不了」。
        if self.mode == "slice" or self.rerender or self.tool or self._mute_all() \
                or self.no_cut:
            return

        if not has_audio:
            if not self.llm_ok:
                raise RuntimeError(
                    f"这条素材没有音轨，模型也用不了（{self.llm_why}）："
                    "没有画面理解、也没有人声可认，没有任何依据决定剪哪里。"
                    "要么把模型配好再跑，要么换一条有声音的素材，要么勾「整条保留」出片")
            # 没有音轨时转写必然失败（实测 transcribe.py 直接退出码 1），
            # 而模型看得懂画面——走静音路按镜头挑，画面照样能剪。
            self.silent_only = True
            with self._lock:
                self.steps = [s for s in self.steps if s["key"] not in ("transcribe", "plan")]
                idx = next((i for i, s in enumerate(self.steps) if s["key"] == "render"),
                           len(self.steps))
                self.steps.insert(idx, {"key": "keep", "label": "按镜头挑剪（没有音轨）",
                                        "status": "pending", "pct": None})
            return

        if self.llm_ok:
            return

        self.audio_only = True
        with self._lock:
            self.steps = [s for s in self.steps if s["key"] != "transcribe"]
        self.set_label("plan", "按人声剪（模型不可用）")

    def _prepare(self, cfg: dict) -> None:
        self.mark("prepare", "running")
        vids = [Path(v) for v in self.videos]
        probed: list[tuple[Path, dict]] = []
        for v in vids:
            if not v.exists():
                raise RuntimeError(f"素材不存在：{v}")
            info = stream_info(cfg, v)
            probed.append((v, info))
            self.log(f"{v.name}  {info['width']}x{info['height']} "
                     f"{info['fps']:.0f}fps {info['duration']:.1f}s "
                     f"音频={'有' if info['has_audio'] else '无'}")
            if info["has_audio"]:
                self.src_audio = True
            if not info["has_audio"]:
                self.log("  [注意] 这条没有音轨，拼接时会补静音，转写也不会有内容")
                self.degrade("source.no_audio",
                             f"{v.name} 没有音轨，拼接时补了静音，这一段不会有声音")
        if len(vids) > 1:
            # 只在拼接时才查：单条素材少了时长，体检的「时长」一项会对不上；
            # 多条素材少一整段时，成片看起来「只有第一段」，却没有任何一行日志说为什么。
            self._check_truncated(cfg, probed)
        if self.music:
            m = Path(self.music)
            if not m.exists():
                raise RuntimeError(f"配乐不存在：{m}")
            mi = stream_info(cfg, m) if m.suffix.lower() in VIDEO_EXT else None
            self.log(f"配乐：{m.name}" + (f"（视频文件，取音轨）" if mi else ""))

        self._probe_services(cfg, any(info["has_audio"] for _, info in probed))

        name = time.strftime("%m%d_%H%M%S")
        # 主题剥完可能是空的（只写了「不用剪片直接成片」）：目录名退到素材名，
        # 别把一句指令当目录名。
        slug = re.sub(r"[^\w\u4e00-\u9fff]+", "_",
                      self._topic_for_ai() or vids[0].stem)[:24].strip("_") or vids[0].stem
        self.edit_dir = Path(self.out_dir) / f"{name}_{slug}"
        self.edit_dir.mkdir(parents=True, exist_ok=True)
        self.log(f"作业目录：{self.edit_dir}")
        self._remember(probed)
        self._save_render_opts()
        self.mark("prepare", "done", 100)

    def _check_truncated(self, cfg: dict, probed: list[tuple[Path, dict]]) -> None:
        """查「文件头写的长度」和「真的读得出来多少」差多少。

        只拷了一半的 mp4（moov 在前）头里照写 42.0s，实际只有 1.3s 画面。拼接时
        ffmpeg 只拼得进那 1.3 秒，成片就凭空少掉一整段——而日志一路都在报「各段
        元数据之和 227.8s」，用户看到的却是「选了不剪片，最后只有第一段」。

        这种事只能点名、不能猜：文件坏了谁都补不出来，继续剪只会白跑一遍。
        """
        bad = []
        self.log("素材体检：核对每条「文件头写的长度」和「真读得出来多少」（只读不解码）")
        for v, info in probed:
            real = real_duration(cfg, v)
            if real <= 0:
                continue          # 数不出包（读不了）就交给后面正式报错，别在这里瞎猜
            gap = info["duration"] - real
            # 5% 或 2 秒以内算正常抖动：VFR 素材按平均帧率折算本来就有零头
            if gap > max(2.0, info["duration"] * 0.05):
                bad.append((v, info["duration"], real, gap))
        if not bad:
            return
        for v, meta, real, gap in bad:
            self.log(f"  [坏文件] {v.name}：头里写 {meta:.1f}s，"
                     f"实际只读得到 {real:.1f}s（少 {gap:.1f}s 的画面）")
        names = "、".join(v.name for v, *_ in bad)
        total_gap = sum(g for *_, g in bad)
        self.degrade("source.truncated",
                     f"{names} 没拷完：文件头写着长度，实际内容只有一小段。"
                     "拼接会凭空少掉这些秒——多半是拷贝中断或导出没结束，"
                     "重新拷一份/重导一次再来跑")
        raise RuntimeError(
            f"素材没拷完：{names} 的文件头写着完整时长，实际只有一小段"
            f"（一共少 {total_gap:.1f}s）。拼接只能拼进读得出来的部分，"
            "成片里那一段会几乎不存在——先把这几条重新拷一份再跑")

    def _remember(self, probed: list[tuple[Path, dict]]) -> None:
        """把这次用的素材记进素材库（P5）。

        素材库是「下次少翻一次目录」的便利，不是出片的必要条件——
        库文件坏了、被占用、目录只读，都只提示一句，不许挡住出片。
        """
        assert self.edit_dir
        try:
            import library
            conn = library.connect()
            try:
                for path, info in probed:
                    library.record_use(conn, path, self.edit_dir, info)
                if self.music:
                    library.record_use(conn, self.music, self.edit_dir)
            finally:
                conn.close()
        except Exception as e:  # noqa: BLE001 - 见上面：坏了也不该影响出片
            self.log(f"  [注意] 素材没能记进素材库（{type(e).__name__}）：不影响出片")

    def _save_render_opts(self) -> None:
        """把这次出片用的是哪些选项记下来。

        编辑器里点「出成片」要按**原来的设置**重渲一遍：配乐、要不要原声、
        有没有封面。这些以前只活在内存里，作业一关就没了——重渲时只能猜，
        猜错就是「重出一次，配乐没了 / 原声回来了」。写进 .work/ 只是备忘，
        不参与出片，删了也能跑（老作业就没有这个文件）。
        """
        assert self.edit_dir
        opts = {"music": self.music, "burn_subs": self.burn_subs,
                "mute_source": self.mute_source, "cover": self.cover,
                "cover_title": self.cover_title, "topic": self.topic,
                # 重渲也要按原设置：离线决定封面起标题走不走线上，
                # 不剪片决定旁白说完收不收画面（重渲本来不收，记着是为了页面读得回来）。
                "no_cut": self.no_cut, "offline": self.offline,
                # 逐条设置也记着：重渲时页面要读得回来，虽然逐段避让不套用（时间线改过了）
                "clips": self._clip_opts(),
                "videos": self.videos}
        try:
            work = self.edit_dir / ".work"
            work.mkdir(parents=True, exist_ok=True)
            (work / "render_opts.json").write_text(
                json.dumps(opts, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass

    # ---------- 画幅（P11） ----------
    def _canvas(self, cfg: dict) -> tuple[int, int, int, str] | None:
        """目标画幅。`ratio` 为空返回 None —— 这时整条链与改造前一字不差。"""
        if not self.ratio:
            return None
        w, h = canvas.size_for(self.ratio, self.res)
        info = stream_info(cfg, Path(self.videos[0]))
        # 转比例不改帧率，沿用第一条素材的
        fps = min(60, max(24, round(info["fps"] or 30)))
        fit = self.fit if self.fit in canvas.FITS else canvas.DEFAULT_FIT
        return (w, h, fps, fit)

    def _write_canvas(self, cfg: dict) -> None:
        """把画幅写进 edl.json。render 只认这个字段，不认命令行参数。

        必须放在 plan 之后：plan 每次都会重写 edl.json，早写会被覆盖掉。
        """
        cv = self._canvas(cfg)
        if not cv or not self.edit_dir:
            return
        p = self.edit_dir / "edl.json"
        if not p.exists():
            return
        edl = json.loads(p.read_text(encoding="utf-8"))
        edl["canvas"] = {"width": cv[0], "height": cv[1],
                         "fps": cv[2], "fit": cv[3]}
        p.write_text(json.dumps(edl, ensure_ascii=False, indent=1), encoding="utf-8")
        self.log(f"画幅 {cv[0]}×{cv[1]}（{canvas.FIT_LABEL.get(cv[3], cv[3])}）")

    def _merge_if_needed(self, cfg: dict) -> Path:
        vids = [Path(v) for v in self.videos]
        if len(vids) == 1:
            return vids[0].resolve()

        self.mark("merge", "running")
        infos = [stream_info(cfg, v) for v in vids]
        base = infos[0]
        cv = self._canvas(cfg)
        if cv:
            # 指定了比例：合并阶段就用目标画幅，省得拼完再整体缩一次
            w, h, fps, fit = cv
            self.log(f"目标画幅 {w}×{h}（"
                     f"{canvas.FIT_LABEL.get(fit, fit)}）")
        else:
            w = base["width"] - base["width"] % 2
            h = base["height"] - base["height"] % 2
            fps = min(60, max(24, round(base["fps"] or 30)))
            fit = canvas.DEFAULT_FIT
            self.log(f"统一画布 {w}×{h} @ {fps}fps")

        # 逐条对齐音量：不同时间/设备录的素材差 6~10dB 很常见，
        # 不先拉平，成片会忽大忽小，而最终 loudnorm 只对整体生效救不回来。
        gains: list[float] = []
        if len(vids) > 1:
            means = [mean_volume(cfg, v) for v in vids]
            valid = [m for m in means if m is not None]
            target = statistics.median(valid) if valid else None
            clamped: list[str] = []
            for v, m in zip(vids, means):
                if m is None or target is None:
                    gains.append(0.0)
                    continue
                raw = target - m
                gains.append(max(-12.0, min(6.0, raw)))
                # 往上最多补 6dB：再拉就是把底噪放大成噪音
                if raw > 6.0:
                    clamped.append(v.name)
            self.log("音量对齐：" + ", ".join(f"{g:+.1f}dB" for g in gains))
            if clamped:
                self.degrade("source.gain_capped",
                             f"{'、'.join(clamped)} 需补 6dB 以上但上限只到 +6dB，"
                             "这几段听起来会偏小")

        out = self.edit_dir / "_merged.mp4"
        total = sum(i["duration"] for i in infos)

        # P28：每条素材自己的「保留原声」。没单独设过的跟全局走；
        # 设成「不要」的那几段在这里就换成等长静音——不然合并后再想单独静音，
        # 得对整条时间线做区间音量，反而容易切错位置。
        keeps = self._audio_keeps()
        if len(keeps) != len(vids):
            keeps = [not self.mute_source] * len(vids)
        for i, k in enumerate(keeps):
            if not k:
                why = ("这条设了「不要原声」" if self._clip_opts()[i]["keep_audio"] is False
                       else "整体关掉了原片声音")
                self.log(f"第{i+1}段 {vids[i].name}：原声不留（{why}），换成同样长的静音")

        inputs: list[str] = []
        for v in vids:
            inputs += ["-i", str(v.resolve())]
        parts: list[str] = []
        audio_labels: list[str] = []
        silent_inputs: list[str] = []
        next_idx = len(vids)
        for i, (info, v) in enumerate(zip(infos, vids)):
            parts.append(
                f"[{i}:v]{canvas.fit_chain(fit, w, h, str(i))},"
                f"setsar=1,fps={fps},format=yuv420p[v{i}]")
            if info["has_audio"] and keeps[i]:
                src = f"[{i}:a]"
            else:
                silent_inputs += ["-f", "lavfi", "-t", f"{max(0.1, info['duration']):.3f}",
                                  "-i", "anullsrc=r=48000:cl=stereo"]
                src = f"[{next_idx}:a]"
                next_idx += 1
            gain = gains[i] if i < len(gains) else 0.0
            parts.append(f"{src}aresample=48000,aformat=sample_fmts=fltp:"
                         f"channel_layouts=stereo,volume={gain:.2f}dB[a{i}]")
            audio_labels.append(f"[a{i}]")

        concat_in = "".join(f"[v{i}][a{i}]" for i in range(len(vids)))
        parts.append(f"{concat_in}concat=n={len(vids)}:v=1:a=1[vout][aout]")

        cmd = [cfg["ffmpeg"], "-y", "-hide_banner", "-nostats", "-loglevel", "error",
               "-progress", "pipe:1", *inputs, *silent_inputs,
               "-filter_complex", ";".join(parts),
               "-map", "[vout]", "-map", "[aout]",
               "-c:v", "libx264", "-crf", str(cfg["render"]["crf_segment"]),
               "-preset", cfg["render"]["preset"], "-pix_fmt", "yuv420p",
               "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
               "-movflags", "+faststart", str(out)]
        code = self.run_cmd(cmd, "merge", total=total)
        if code != 0 or not out.exists():
            raise RuntimeError("拼接失败，见上方 ffmpeg 输出")
        self.mark("merge", "done", 100)

        # 报**实测**而不是把各段元数据加起来：元数据会说谎（半拷的文件头照样写 42.0s），
        # 而「日志写 227.8s、成片只有 187.0s」正是用户上次遇到的那一幕。
        real = real_duration(cfg, out)
        if real and total - real > 2.0:
            short = [f"{v.name}（头写 {i['duration']:.1f}s）"
                     for v, i in zip(vids, infos)]
            raise RuntimeError(
                f"拼接只出来 {real:.1f}s，比各段之和 {total:.1f}s 少了 {total-real:.1f}s："
                f"有一段素材实际读不到头里写的长度（{'、'.join(short)}）。"
                "多半是文件没拷完/导出中断。把短的那段重新拷一份再跑——"
                "这种文件继续剪下去，成片里就只有前面那几段")
        self.log(f"拼接完成 → {out.name}（实测 {real:.1f}s）" if real
                 else f"拼接完成 → {out.name}（{total:.1f}s）")

        # 每段在成片时间线上的位置：字幕按段避让、体检按段说话，都要用它
        spans, at = [], 0.0
        for o, info in zip(self._clip_opts(), infos):
            end = at + float(info["duration"])
            spans.append({"name": o["name"], "start": round(at, 3), "end": round(end, 3),
                          "keep_audio": o["keep_audio"], "keep_subs": o["keep_subs"],
                          "note": o["note"]})
            at = end
        self._clip_spans = spans
        return out

    def _collect_outputs(self) -> None:
        assert self.edit_dir
        # 下载名按主题走：final.mp4 存进手机相册过两天就分不清是哪条片子了。
        # 盘上还是原来的文件名（体检、编辑器、重渲都按它找），只改下载时用的名字。
        # 主题是剥过的（见 _topic_for_ai）：整句原样拿来，文件名会是一串被切一半的话。
        base = slices.safe_stem(self._topic_for_ai(),
                                Path(self.videos[0]).stem if self.videos else "成片")
        out: list[dict] = []
        for name, label, mime, dl in (
                ("final.mp4", "成片", "video/mp4", f"{base}.mp4"),
                ("cover.jpg", "封面", "image/jpeg", f"{base}-封面.jpg"),
                ("final.report.json", "体检单", "application/json", f"{base}-体检单.json"),
                ("final.srt", "字幕", "text/plain", f"{base}.srt"),
                ("voiceover.txt", "旁白稿", "text/plain", f"{base}-旁白.txt"),
                ("edl.json", "剪辑清单", "application/json", f"{base}-剪辑清单.json")):
            p = self.edit_dir / name
            # 0 字节的附属产物不列：按音频剪（不转写）时 srt 会是空文件，
            # 列出来点下载只得到一个空文件，比没有更让人困惑。成片本身不在此列。
            if p.exists() and (p.stat().st_size > 0 or mime == "video/mp4"):
                out.append({"name": name, "label": label, "size": _human(p.stat().st_size),
                            "dl": dl,
                            "url": f"/api/jobs/{self.id}/file/{name}", "mime": mime})
        self.outputs = out
        for o in out:
            self.log(f"产物：{o['name']}  {o['size']}")


class Registry:
    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def add(self, job: Job) -> None:
        with self._lock:
            self._jobs[job.id] = job
        job.start()

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def running_for(self, edit_dir: Path) -> Job | None:
        """同一个作业目录正在出片吗？同一条片子被点两次会把 final.mp4 写花。"""
        with self._lock:
            for j in self._jobs.values():
                if j.status in ("queued", "running") and j.edit_dir == edit_dir:
                    return j
        return None

    def recent(self, n: int = 20) -> list[dict]:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: j.started, reverse=True)[:n]
        return [{"id": j.id, "status": j.status, "topic": j.topic,
                 "videos": [Path(v).name for v in j.videos], "started": j.started} for j in jobs]
