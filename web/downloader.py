"""把 short-video-downloader 技能接进剪辑台。

这一层只做三件事：定落盘目录、起子进程跑技能脚本、需要配乐时抽音轨。
下载逻辑本身一行都不复制——技能是独立可用的，这里只传参和读 RESULT_VIDEO。
两个技能目录默认同级（~/.workbuddy/skills/），也可用 SVD_SCRIPT 指定绝对路径。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
DOWNLOAD_SCRIPT = Path(os.environ.get("SVD_SCRIPT")
                        or SKILL_DIR.parent / "short-video-downloader" / "scripts" / "download.py")


def default_out_dir() -> Path:
    """下载落盘位置：有「下载」文件夹就放里面，否则放临时目录。"""
    downloads = Path.home() / "Downloads"
    base = downloads if downloads.is_dir() else Path(tempfile.gettempdir())
    return base / "video-use"


class DownloadTask:
    def __init__(self, id: str, url: str, kind: str, cfg: dict) -> None:
        self.id = id
        self.url = url
        self.kind = kind           # video | audio
        self.cfg = cfg
        self.status = "running"    # running | done | failed
        self.logs: deque = deque(maxlen=400)
        self.error = ""
        self.result: dict = {}
        self.started = time.time()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def log(self, msg: str) -> None:
        with self._lock:
            self.logs.append(msg.rstrip())

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def snapshot(self) -> dict:
        with self._lock:
            logs = list(self.logs)
        return {"id": self.id, "status": self.status, "logs": logs[-200:],
                "error": self.error, "result": self.result,
                "elapsed": round(time.time() - self.started, 1)}

    def _run(self) -> None:
        try:
            if not DOWNLOAD_SCRIPT.exists():
                raise RuntimeError(f"找不到下载技能脚本：{DOWNLOAD_SCRIPT}")
            out_dir = default_out_dir()
            out_dir.mkdir(parents=True, exist_ok=True)
            env = dict(os.environ)
            env["SVD_OUT_DIR"] = str(out_dir)
            env["SVD_FFPROBE"] = self.cfg["ffprobe"]
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUNBUFFERED"] = "1"

            self.log(f"$ download.py {self.url[:60]}")
            proc = subprocess.Popen(
                [sys.executable, "-u", str(DOWNLOAD_SCRIPT), self.url,
                 "--out-dir", str(out_dir)],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=str(DOWNLOAD_SCRIPT.parent),
                text=True, encoding="utf-8", errors="replace", bufsize=1, env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            video = cover = ""
            tail: list[str] = []
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.rstrip()
                if not line:
                    continue
                if line.startswith("RESULT_VIDEO="):
                    video = line.split("=", 1)[1].strip()
                    continue
                if line.startswith("RESULT_COVER="):
                    cover = line.split("=", 1)[1].strip()
                    continue
                tail.append(line)
                del tail[:-4]
                self.log(line)
            code = proc.wait()
            if code != 0:
                # 技能的失败原因写在它自己的输出里（如「解析失败：链接不可访问」），
                # 只报退出码等于把人挡在门外，把最后几行原话带上去。
                detail = next((x for x in reversed(tail) if "失败" in x or "ERR" in x),
                              tail[-1] if tail else "")
                raise RuntimeError(detail or f"下载脚本退出码 {code}")
            if not video or not Path(video).exists():
                raise RuntimeError("下载脚本没返回视频文件路径")

            path = Path(video)
            audio = None
            if self.kind == "audio":
                self.log("抽取音轨作为配乐 …")
                audio = self._extract_audio(path)
                self.log(f"配乐：{audio.name}")

            self.result = {
                "video": str(path),
                "cover": cover or "",
                "audio": str(audio) if audio else "",
                "path": str(audio) if audio else str(path),
                "name": (audio or path).name,
                "size": _human(Path(audio or path).stat().st_size),
            }
            self.status = "done"
            self.log("完成。")
        except Exception as e:  # noqa: BLE001 - 原话要显示到页面上
            self.status = "failed"
            self.error = str(e)
            self.log(f"[失败] {e}")

    def _extract_audio(self, video: Path) -> Path:
        out = video.with_suffix(".mp3")
        r = subprocess.run(
            [self.cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
             "-i", str(video), "-vn", "-c:a", "libmp3lame", "-q:a", "2", str(out)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode != 0 or not out.exists():
            raise RuntimeError(f"抽音轨失败：{(r.stderr or '')[-300:]}")
        return out


def _human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}GB"


class Downloads:
    def __init__(self) -> None:
        self._items: dict[str, DownloadTask] = {}
        self._lock = threading.Lock()

    def create(self, url: str, kind: str, cfg: dict) -> DownloadTask:
        task = DownloadTask(id=os.urandom(6).hex(), url=url, kind=kind, cfg=cfg)
        with self._lock:
            self._items[task.id] = task
            # 只留最近 20 个，防长时间开着页面把内存占满
            if len(self._items) > 20:
                for k in sorted(self._items, key=lambda k: self._items[k].started)[:-20]:
                    self._items.pop(k, None)
        task.start()
        return task

    def get(self, task_id: str) -> DownloadTask | None:
        return self._items.get(task_id)


# 链接只取到第一个非 URL 字符为止：中文、全角标点、引号、尖括号都不可能是 URL 的一部分。
# 用 \S+ 会把「https://x.cn/a），快去看」整串吞掉（实测）。
URL_HINT = re.compile(r"https?://[^\s\u3000-\u303f\uff00-\uffef\u4e00-\u9fff\"'<>]+", re.I)
URL_TAIL = ",.;:!?)]}'\""


def clean_input(text: str) -> str:
    """用户可能整段粘贴口令，只取其中的链接。"""
    t = (text or "").strip()
    m = URL_HINT.search(t)
    return m.group(0).rstrip(URL_TAIL) if m else t
