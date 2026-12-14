"""LOCAL CUT 剪辑台：本机 Web 界面。

    python web/server.py            # 默认 127.0.0.1:8765，自动开浏览器
    python web/server.py --port 9000 --no-open

只绑 127.0.0.1。所有写操作要求自定义头 X-Req: local，
跨站页面发不出这个头（会触发预检，而这里不放行 OPTIONS），
用来挡「某个网页偷偷 POST 到本机端口」。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import re
import secrets
import socket
import string
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import pipeline  # noqa: E402
import downloader  # noqa: E402
import project     # noqa: E402  helpers/project.py（pipeline 已把 helpers 挂上 sys.path）
import ops         # noqa: E402  helpers/ops.py（原子操作；解析失败的话术要透给用户）
import ai_edit     # noqa: E402  helpers/ai_edit.py（一句话 → op；同样不自己写工程）
import library     # noqa: E402  helpers/library.py（用过的素材归档，P5）
import doctor      # noqa: E402  helpers/doctor.py（ffmpeg 组件探测，P7）
import fonts       # noqa: E402  helpers/fonts.py（字体清单与预览，P11）
import convert     # noqa: E402  helpers/convert.py（格式转换，P11）
import keying      # noqa: E402  helpers/keying.py（绿幕抠图，P11）
import nl_job      # noqa: E402  helpers/nl_job.py（一句话 → 表单字段，P11）
import llm         # noqa: E402  helpers/llm.py（列模型、试连通，P17）

REG = pipeline.Registry()
DL = downloader.Downloads()
INDEX = HERE / "index.html"
EDIT = HERE / "edit.html"
TOKEN_FILE = HERE / "access_token.txt"
TOKEN = ""        # 只有绑非回环地址时才装载；空串表示「不接受任何远程访问」
# 页面点「重启」时本进程的退出码。start.bat 用 VU_RESTART_LOOP=1 声明「我兜着循环」，
# 见到 100 就在同一个窗口里再起一遍——那条路上不能自己 spawn，否则会起出两个服务。
EXIT_RESTART = 100

# 手机上传落在哪：必须是本机一个稳定目录，上传完还要能在文件选择器里看到它
UPLOAD_DIR = Path.home() / "Videos" / "手机上传"
UPLOAD_MAX = 4 * 1024 ** 3      # 4GB：一条手机长视频足够，再大就是选错文件了
UPLOAD_CHUNK = 1 << 20          # 1MB 一块流式写盘，不整块读进内存

# 原片监视框能把哪些文件喂给 <video>/<audio>。只放行音视频，别把头开成任意文件读取
MEDIA_SUFFIXES = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".flv",
                  ".mp3", ".m4a", ".wav", ".aac", ".flac", ".ogg"}

# 编辑器「选作业」的默认起点。作业目录固定是 <素材所在目录>/edit_out/（见 _create_job），
# 而素材默认在 Pictures 下，所以先看这里；页面上还能手填别的目录。
EDIT_ROOT = Path.home() / "Pictures" / "edit_out"

# 素材缩略图抽帧串行化：同一条素材被列表和预览同时请求时，别让两个 ffmpeg 写同一个文件
THUMB_LOCK = threading.Lock()

# 比例对比帧的落盘处。纯缓存：删了下次点「看三种效果」会重抽。
RATIO_SAMPLES = Path(__file__).resolve().parent.parent / "data" / "ratio_samples"

# 抠图预览的临时帧（每个素材一个目录）。也是缓存，可删。
KEY_TMP = Path(__file__).resolve().parent.parent / "data" / "key_preview"


def load_token() -> str:
    """局域网访问码。落盘固定，换设备不用每次重输；删掉文件就会重新生成。"""
    if TOKEN_FILE.exists():
        t = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if t:
            return t
    t = secrets.token_urlsafe(9)
    TOKEN_FILE.write_text(t + "\n", encoding="utf-8")
    return t


def lan_ip() -> str:
    """本机内网地址。不发包，只借路由表查一次出口地址。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("223.5.5.5", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def _roots() -> list[dict]:
    out = [{"name": "桌面", "path": str(Path.home() / "Desktop")},
           {"name": "视频", "path": str(Path.home() / "Videos")},
           {"name": "下载", "path": str(Path.home() / "Downloads")},
           {"name": "用户目录", "path": str(Path.home())}]
    if os.name == "nt":
        for d in string.ascii_uppercase:
            p = f"{d}:\\"
            if os.path.exists(p):
                out.append({"name": f"{d}: 盘", "path": p})
    else:
        out.append({"name": "根目录", "path": "/"})
    return [r for r in out if Path(r["path"]).exists()]


def list_dir(raw: str) -> dict:
    p = Path(raw).expanduser()
    if not p.exists() or not p.is_dir():
        raise ValueError(f"目录不存在：{raw}")
    dirs, files = [], []
    try:
        entries = sorted(p.iterdir(), key=lambda x: x.name.lower())
    except PermissionError:
        raise ValueError(f"没有权限读取：{p}")
    for e in entries:
        if e.name.startswith("."):
            continue
        try:
            if e.is_dir():
                dirs.append({"name": e.name, "path": str(e), "kind": "dir"})
            elif e.suffix.lower() in pipeline.VIDEO_EXT:
                files.append({"name": e.name, "path": str(e),
                              "size": pipeline._human(e.stat().st_size), "kind": "video"})
            elif e.suffix.lower() in pipeline.AUDIO_EXT:
                files.append({"name": e.name, "path": str(e),
                              "size": pipeline._human(e.stat().st_size), "kind": "audio"})
            elif e.suffix.lower() in keying.IMAGE_EXT:
                # 图片只给抠图当背景用，所以单列一个 kind，不混进素材列表
                files.append({"name": e.name, "path": str(e),
                              "size": pipeline._human(e.stat().st_size), "kind": "image"})
        except OSError:
            continue
    parent = str(p.parent) if str(p) != str(p.parent) else None
    return {"cwd": str(p), "parent": parent,
            "dirs": dirs[:400], "files": files[:400]}


def _unique_path(folder: Path, name: str) -> Path:
    """同名就加 -1、-2，不覆盖上一次上传的同名视频。"""
    p = folder / name
    if not p.exists():
        return p
    stem, suffix = p.stem, p.suffix
    for i in range(1, 1000):
        q = folder / f"{stem}-{i}{suffix}"
        if not q.exists():
            return q
    raise ValueError(f"同名文件太多了：{name}")


# ---------- 配置：换模型（P17） ----------
# 顶栏「配置」写的就是这份文件。规矩：只换 llm 段，其余键原样带过。
# 这台机器上 config.json 是手写的、带 CRLF，所以落盘时连换行符都照原样还回去，
# 否则一次保存会把整份文件都变成「改动」。
CONF_LOCK = threading.Lock()


def _clean_llm(raw) -> dict:
    """校验并规整 llm 段。非法就抛 ValueError——这句话会原样显示在弹窗里。"""
    if not isinstance(raw, dict):
        raise ValueError("llm 段格式不对")
    mode = str(raw.get("mode") or "local").strip()
    if mode not in ("local", "online"):
        raise ValueError("mode 只能是 local 或 online")
    out: dict = {"mode": mode,
                 "fallback_to_online": bool(raw.get("fallback_to_online", True))}
    for key in ("local", "online"):
        lab = "本地" if key == "local" else "线上"
        src = raw.get(key) or {}
        base = str(src.get("api_base") or "").strip()
        model = str(src.get("model") or "").strip()
        if not base.startswith(("http://", "https://")):
            raise ValueError(f"{lab}的接口地址要以 http:// 或 https:// 开头")
        if not model:
            raise ValueError(f"{lab}的模型名不能为空")
        try:
            timeout = int(float(src.get("timeout") or 0))
        except (TypeError, ValueError):
            raise ValueError(f"{lab}的超时要填秒数") from None
        if not 5 <= timeout <= 3600:
            raise ValueError(f"{lab}的超时要在 5~3600 秒之间")
        out[key] = {"api_base": base, "api_key": str(src.get("api_key") or "").strip(),
                    "model": model, "timeout": timeout}
    return out


def write_llm(want: dict, path: Path | None = None) -> None:
    """只替换 config.json 里的 llm 段：先读整份、改一段、原子落盘。

    原子（同目录临时文件 + os.replace）：写到一半断电或被杀，原来那份还在。
    读不动就报错，绝不在「读失败」的情况下把文件重写成一份空的。
    """
    path = path or pipeline.config.CONFIG_PATH
    with CONF_LOCK:
        nl = "\n"
        cur: dict = {}
        if path.exists():
            data = path.read_bytes()
            nl = "\r\n" if b"\r\n" in data else "\n"
            try:
                cur = json.loads(data.decode("utf-8"))
            except Exception as e:
                raise ValueError(f"config.json 现在不是合法 JSON（{e}），先修好它再保存") from e
            if not isinstance(cur, dict):
                raise ValueError("config.json 顶层不是对象，没敢动它")
        cur["llm"] = want
        text = json.dumps(cur, ensure_ascii=False, indent=2).replace("\n", nl) + nl
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8", newline="")
        os.replace(tmp, path)


class Restart:
    """在原地重启：关掉监听 → 用同一份 argv 起新进程（同一个控制台）→ 本进程退出。

    为什么不用 os.execv：Windows 上它是「先起子进程、父进程随后才退出」，
    新进程 bind 时旧 socket 还开着，端口会一路漂到 8766，浏览器那一页就再也等不回来。
    这里先把 socket 关干净，再起子进程——端口必定还是原来那个，「漂端口」不会发生。
    子进程不新开控制台（CreateProcess 默认继承父进程的控制台），所以还是原来那个窗口。
    """

    wanted = False


def _restart_argv(port: int) -> list[str]:
    """照原样重跑一遍，但把端口钉死。

    钉端口是因为 pick_port 会「8765 被占就往后漂」：万一老进程当初是从 8765 漂到 8766 的，
    照原样重跑就会漂回去，浏览器那一页（8766 的）当场断掉。argparse 以最后一个 --port 为准，
    所以直接追加在末尾即可。
    """
    argv = [str(a) for a in sys.argv] + ["--port", str(port)]
    if "--no-open" not in argv:
        argv.append("--no-open")   # 从浏览器点的重启，别再弹一个新标签页
    return [sys.executable, *argv]


def _wait_child_ready(port: int, pid: int, limit: float = 10.0) -> bool:
    """等新进程在同一个端口上应答，且 /api/ping 报的 pid 就是它。

    必须等：万一新进程起不来（端口被别的程序抢了、代码有语法错），这里能当场说一句。
    不等的话，最坏结果是「老进程关了、新的也没起来」，页面上只剩一个转圈的圈。
    """
    end = time.time() + limit
    while time.time() < end:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=1) as r:
                if json.loads(r.read().decode("utf-8")).get("pid") == pid:
                    return True
        except Exception:  # noqa: BLE001 - 还没起来，接着等
            pass
        time.sleep(0.25)
    return False


def _disposition(name: str, dl: str = "", attach: bool = False) -> str:
    """文件下发的 Content-Disposition 值。

    文件名不能原样塞进头里：http.server 按 latin-1 编头，中文一进来就抛错，
    而这时候头已经发出去了——浏览器看到的是「200 + 内容只收到一半」。
    所以按 RFC 5987 用 filename* 的 UTF-8 百分号编码。

    `dl` 是给人看的名字（按主题起的），没给就用盘上的文件名。
    `attach` 只在「点了下载」（前端带 ?dl=）时为真——但**名字一直用 dl**：
    浏览器右键另存、播放器自带的下载、以及改动前就开着没刷新的旧页面，
    这三条路都不看前端 <a download>，只认这个头。名字写对了，哪条路都不落成 final.mp4。
    """
    return (f"{'attachment' if attach else 'inline'}; "
            f"filename*=UTF-8''{quote(dl or name)}")


class Handler(BaseHTTPRequestHandler):
    server_version = "local-cut/1.0"

    def log_message(self, fmt: str, *a) -> None:   # 静音默认逐请求日志
        pass

    # ---------- 基础 ----------
    def _send(self, code: int, body: bytes, ctype: str = "application/json",
              extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # 默认不缓存（页面数据要随时新）；调用方显式给了就用它的
        if not extra or "Cache-Control" not in extra:
            self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _err(self, msg: str, code: int = 400) -> None:
        self._json({"error": msg}, code)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def _guard(self) -> bool:
        if self.headers.get("X-Req") != "local":
            self._err("缺少 X-Req 头", HTTPStatus.FORBIDDEN)
            return False
        return True

    # ---------- 访问控制（只对非本机生效） ----------
    def _is_local(self) -> bool:
        return self.client_address[0] in ("127.0.0.1", "::1")

    def _cookie_ok(self) -> bool:
        m = re.search(r"(?:^|;\s*)vu_token=([^;]+)", self.headers.get("Cookie") or "")
        return bool(m) and secrets.compare_digest(unquote(m.group(1)), TOKEN)

    def _authed(self, qs: dict) -> bool:
        if self._is_local():
            return True
        if self._cookie_ok():
            return True
        t = (qs.get("t") or [""])[0]
        return bool(t) and secrets.compare_digest(t, TOKEN)

    def _login_page(self, wrong: bool) -> None:
        msg = "<p class=bad>访问码不对</p>" if wrong else ""
        html = f"""<!doctype html><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>访问码 · LOCAL CUT 剪辑台</title>
<style>
 body{{margin:0;height:100vh;display:grid;place-items:center;background:#0d1016;color:#e6ebf2;
      font:14px/1.6 system-ui,"Microsoft YaHei",sans-serif}}
 form{{background:#161b23;border:1px solid #263040;border-radius:14px;padding:26px 24px;width:300px}}
 h1{{font-size:16px;margin:0 0 6px}}
 p{{color:#8b97a8;font-size:13px;margin:0 0 14px}}
 input{{width:100%;box-sizing:border-box;background:#0d1117;color:#e6ebf2;border:1px solid #263040;
        border-radius:9px;padding:10px 12px;font:inherit;outline:none}}
 input:focus{{border-color:#40506a}}
 button{{width:100%;margin-top:12px;padding:10px;border:0;border-radius:9px;background:#5b8cff;
         color:#fff;font:inherit;font-weight:600;cursor:pointer}}
 .bad{{color:#ff6b6b;margin:0 0 10px}}
</style>
<form method="get" action="/">
  <h1>本机剪片台</h1>
  <p>这台机器开了局域网访问，请输入访问码。访问码在启动窗口里，也写在 <code>web/access_token.txt</code>。</p>
  {msg}
  <input name="t" autocomplete="off" autofocus placeholder="访问码">
  <button>进入</button>
</form>"""
        self._send(401, html.encode("utf-8"), "text/html; charset=utf-8")

    # ---------- 路由 ----------
    def do_GET(self) -> None:
        u = urlparse(self.path)
        path, qs = u.path, parse_qs(u.query)
        try:
            if path in ("/", "/index.html"):
                if not INDEX.exists():
                    return self._err("index.html 不见了", 500)
                if not self._is_local() and not self._cookie_ok():
                    t = (qs.get("t") or [""])[0]
                    if t and secrets.compare_digest(t, TOKEN):
                        # 码对了就收进 cookie、把 URL 上的 ?t= 抹掉，免得截图/历史带出去
                        return self._send(302, b"", "text/html; charset=utf-8", {
                            "Location": "/",
                            "Set-Cookie": "vu_token=" + TOKEN +
                                          "; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000"})
                    return self._login_page(bool(t))
                return self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
            if path == "/favicon.ico":
                return self._send(204, b"", "image/x-icon")
            if path == "/edit":
                return self._editor_page(qs)
            if path.startswith("/api/") and not self._authed(qs):
                return self._err("需要访问码：先在浏览器打开 http://<本机IP>:端口/?t=<访问码>", 401)
            if path == "/api/roots":
                return self._json({"roots": _roots()})
            if path == "/api/fs":
                return self._json(list_dir(qs.get("path", [str(Path.home())])[0]))
            if path == "/api/jobs":
                return self._json({"jobs": REG.recent()})
            if path == "/api/check":
                return self._check_file(qs.get("path", [""])[0])
            if path == "/api/media":
                return self._serve_media(qs.get("path", [""])[0])
            if path == "/api/projects":
                return self._api_projects(qs)
            if path == "/api/project":
                return self._api_project(qs)
            if path == "/api/thumb":
                return self._api_thumb(qs)
            if path == "/api/ratio/samples":
                return self._api_ratio_samples(qs)
            if path == "/api/ratio/sample":
                return self._api_ratio_sample(qs)
            if path == "/api/fonts":
                return self._api_fonts(qs)
            if path == "/api/font/preview":
                return self._api_font_preview(qs)
            if path == "/api/tools/file":
                return self._api_tool_file(qs)
            if path == "/api/key/sample":
                return self._api_key_sample(qs)
            if path == "/api/key/preview":
                return self._api_key_preview(qs)
            if path == "/api/library":
                return self._api_library(qs)
            if path == "/api/library/thumb":
                return self._api_library_thumb(qs)
            if path == "/api/ping":
                return self._json({"ok": True, "pid": os.getpid(),
                                   "port": self.server.server_address[1]})
            if path == "/api/config":
                return self._api_config()
            if path == "/api/llm/models":
                return self._api_llm_models(qs)
            m = re.fullmatch(r"/api/download/([\w-]+)", path)
            if m:
                task = DL.get(m.group(1))
                return self._json(task.snapshot()) if task else self._err("任务不存在", 404)
            m = re.fullmatch(r"/api/jobs/([\w-]+)", path)
            if m:
                job = REG.get(m.group(1))
                if not job:
                    return self._err("作业不存在", 404)
                # since= 前端上次收到的日志总行数：只回新行，没带就照旧回尾部 400 行
                raw = (qs.get("since") or [""])[0]
                try:
                    since = int(raw) if raw else None
                except ValueError:
                    since = None                      # 坏参数当全量处理，不因此报错
                return self._json(job.snapshot(since=since))
            # 允许带子目录（P12 的切片产物在 slices/ 下）；越界由 _serve_file 兜住
            # dl= 是下载时想让浏览器存的名字。光靠前端 <a download> 不管用：
            # 响应头里的 filename 优先级更高，成片一律被存成 final.mp4。
            m = re.fullmatch(r"/api/jobs/([\w-]+)/file/(.+)", path)
            if m:
                dl = (qs.get("dl") or [""])[0]
                return self._serve_file(m.group(1), unquote(m.group(2)), dl)
            m = re.fullmatch(r"/api/jobs/([\w-]+)/transcript", path)
            if m:
                return self._api_transcript(m.group(1))
        except ValueError as e:
            return self._err(str(e))
        except Exception as e:  # noqa: BLE001
            return self._err(f"{type(e).__name__}: {e}", 500)
        self._err("未知路径", 404)

    def do_POST(self) -> None:
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        if not self._authed(qs):
            return self._err("需要访问码", 401)
        if not self._guard():
            return
        path = u.path
        try:
            if path == "/api/jobs":
                return self._create_job(self._body())
            if path == "/api/upload":
                return self._upload(qs)
            if path == "/api/download":
                return self._create_download(self._body())
            if path == "/api/ops":
                return self._api_ops(self._body())
            if path == "/api/chat":
                return self._api_chat(self._body())
            if path == "/api/render":
                return self._api_render(self._body())
            if path == "/api/library/scan":
                return self._api_library_scan(self._body())
            if path == "/api/library/add":
                return self._api_library_add(self._body())
            if path == "/api/tools/convert":
                return self._create_convert(self._body())
            if path == "/api/tools/key":
                return self._create_key(self._body())
            if path == "/api/nl":
                return self._api_nl(self._body())
            if path == "/api/config":
                return self._save_config(self._body())
            if path == "/api/config/test":
                return self._api_config_test(self._body())
            if path == "/api/restart":
                return self._api_restart(self._body())
            if path == "/api/reveal":
                return self._reveal(self._body())
            m = re.fullmatch(r"/api/jobs/([\w-]+)/cancel", path)
            if m:
                job = REG.get(m.group(1))
                if not job:
                    return self._err("作业不存在", 404)
                job.cancel()
                return self._json({"ok": True})
            m = re.fullmatch(r"/api/jobs/([\w-]+)/slice/render", path)
            if m:
                return self._slice_render(m.group(1), self._body())
        except Exception as e:  # noqa: BLE001
            return self._err(f"{type(e).__name__}: {e}", 500)
        self._err("未知路径", 404)

    def _check_file(self, path: str) -> None:
        """选素材时先看一眼有没有自带字幕，免得默认勾选烧字幕造成两层字叠一起。"""
        p = Path(path)
        if not p.exists() or not p.is_file():
            return self._err("文件不存在", 404)
        cfg = pipeline.config.load()
        self._json({"burned_subs": pipeline.check_burned_subs(cfg, p)})

    # ---------- 配置 / 模型（P17） ----------
    def _api_config(self) -> None:
        """当前生效的 llm 段（含 config.py 的默认值补齐），配置弹窗按它回填。"""
        cfg = pipeline.config.load()
        self._json({"llm": cfg["llm"], "path": str(pipeline.config.CONFIG_PATH),
                    "pid": os.getpid()})

    def _save_config(self, body: dict) -> None:
        """写 config.json 的 llm 段。

        config.load() 是每次调用都重读磁盘的，没有任何缓存——所以保存完下一句就用新模型，
        退回页面刷新都不用。正在跑的那一单不受影响（它在开跑时就把 cfg 拿走了）。
        """
        # 校验失败按 400 回，把原话给页面；do_POST 的总兜底会把它包成 500 + 类名，那样读起来像崩了
        try:
            want = _clean_llm(body.get("llm"))
            old = pipeline.config.load()["llm"]
            write_llm(want)
        except ValueError as e:
            return self._err(str(e))
        changed = [f for f in ("mode", "fallback_to_online") if old.get(f) != want[f]]
        for key in ("local", "online"):
            for f in ("api_base", "model", "timeout"):
                if (old.get(key) or {}).get(f) != want[key][f]:
                    changed.append(f"{key}.{f}")
        self._json({"ok": True, "llm": want, "changed": changed,
                    "note": "已写入 config.json，下一句就用新的；正在跑的这一单不变。"})

    def _api_llm_models(self, qs: dict) -> None:
        """把 Ollama 上装了哪些模型列出来，省得手打模型名。连不上就把原因带回去。"""
        base = (qs.get("base") or [""])[0].strip() \
            or pipeline.config.load()["llm"]["local"]["api_base"]
        try:
            models = llm.list_models({"api_base": base})
        except Exception as e:  # noqa: BLE001 - 列不出来不影响手填
            return self._json({"models": [], "error": f"{type(e).__name__}: {e}"})
        self._json({"models": models})

    def _api_config_test(self, body: dict) -> None:
        """拿「还没保存的表单值」问一句，验证模型名/Key/地址对不对。

        fallback=False：本地写错模型名时要把原错误说出来，不能悄悄改用线上——
        那样用户以为本地通了，实际上跑的是线上。
        """
        try:
            conf = _clean_llm(body.get("llm"))
        except ValueError as e:
            return self._err(str(e))
        mode = conf["mode"]
        try:
            reply = llm.chat({"llm": conf}, [{"role": "user", "content": "只回两个字：可用"}],
                             fallback=False)
        except Exception as e:  # noqa: BLE001
            msg = f"{type(e).__name__}: {e}"
            # Ollama / OpenAI 把真正的原因写在响应体里（「model 'xxx' not found」），
            # requests 的 400 Client Error 会把它丢掉——这里捞回来接在后面
            body = getattr(getattr(e, "response", None), "text", "")
            if body:
                msg += f"｜{body.strip()[:160]}"
            return self._json({"ok": False, "mode": mode, "model": conf[mode]["model"],
                               "error": msg})
        self._json({"ok": True, "mode": mode, "model": conf[mode]["model"],
                    "reply": (reply or "").strip()[:40]})

    def _api_restart(self, body: dict) -> None:
        """原地重启服务：先回包，再关监听，最后由 main() 起新进程。"""
        if not body.get("confirm"):
            return self._err("重启要带 confirm=true")
        Restart.wanted = True
        self._json({"ok": True, "pid": os.getpid()})
        # shutdown 必须另起线程：serve_forever 正等着它返回，占着 handler 线程就是死锁
        threading.Thread(target=self._shutdown_soon, daemon=True).start()

    def _shutdown_soon(self) -> None:
        time.sleep(0.3)          # 让上面那条响应先落到浏览器
        self.server.shutdown()

    # ---------- 业务 ----------
    def _upload(self, qs: dict) -> None:
        """手机上传：body 就是文件本身，文件名走 `?name=`。

        为什么必须要有这条：素材选择器浏览的是**这台电脑**的磁盘，手机相册里的视频
        在那上面根本不存在——手机上点「选择视频」只能看到电脑的目录，选不到自己的文件。
        收下来的文件落进 UPLOAD_DIR，跟本机素材一样进编辑流程。

        流式写盘：手机一条 200MB 的视频整块 read 进内存，1G 内存的机器会直接卡死。
        """
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return self._err("没收到文件内容（浏览器没带 Content-Length）")
        if n > UPLOAD_MAX:
            return self._err(f"文件太大：{pipeline._human(n)}，上限 {pipeline._human(UPLOAD_MAX)}")

        raw = (qs.get("name") or [""])[0].strip()
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", Path(raw).name).strip(" .") or "上传.mp4"
        if Path(name).suffix.lower() not in pipeline.VIDEO_EXT | pipeline.AUDIO_EXT:
            return self._err(f"只收视频/音频，这个是「{name}」")

        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        target = _unique_path(UPLOAD_DIR, name)
        got = 0
        try:
            with open(target, "wb") as f:
                while got < n:
                    block = self.rfile.read(min(UPLOAD_CHUNK, n - got))
                    if not block:
                        break
                    f.write(block)
                    got += len(block)
        except OSError as e:
            target.unlink(missing_ok=True)
            return self._err(f"写盘失败：{e}", 500)
        if got != n:
            # 断在半路就删掉：留一个半截文件在目录里，用户会当成素材去剪
            target.unlink(missing_ok=True)
            return self._err(f"传输中断（收到 {pipeline._human(got)} / {pipeline._human(n)}）")
        self._json({"path": str(target), "name": target.name, "size": pipeline._human(got)})

    def _create_download(self, data: dict) -> None:
        """链接下载：抖音/小红书/视频号 → 本地文件。耗时在子进程里，接口立刻返回。"""
        url = downloader.clean_input(data.get("url") or "")
        if not url:
            return self._err("请粘贴视频分享链接")
        if not url.lower().startswith("http"):
            return self._err("看起来不是链接，请粘贴完整的分享链接或整段口令")
        kind = "audio" if (data.get("kind") == "audio") else "video"
        cfg = pipeline.config.load()
        task = DL.create(url, kind, cfg)
        self._json({"id": task.id})

    def _create_job(self, data: dict) -> None:
        videos = [str(Path(v)) for v in (data.get("videos") or []) if str(v).strip()]
        if not videos:
            return self._err("至少选一条视频素材")
        for v in videos:
            if not Path(v).exists():
                return self._err(f"素材不存在：{v}")
        music = (data.get("music") or "").strip() or None
        if music and not Path(music).exists():
            return self._err(f"配乐不存在：{music}")

        # P28：每条素材单独的「保留原声 / 保留原字幕 / 一句话备注」。
        # 两个开关是三态：true / false / 省略(null=跟全局)。这里只做形状校验，
        # 不替用户补默认值——补了就和「全局开关」打架，谁说了算会变成谜。
        clips: list[dict] = []
        raw_clips = data.get("clips")
        if raw_clips not in (None, []):
            if not isinstance(raw_clips, list):
                return self._err("clips 要写成数组：[{path, keep_audio, keep_subs, note}]")
            known = {pipeline.clip_key(v) for v in videos}
            for c in raw_clips:
                if not isinstance(c, dict):
                    return self._err("clips 里每一项要是对象")
                cp = str(c.get("path") or "").strip()
                if not cp:
                    return self._err("clips 里有一项没写 path")
                if pipeline.clip_key(cp) not in known:
                    return self._err(f"clips 里的素材不在 videos 里：{Path(cp).name}")
                clips.append({
                    "path": cp,
                    "keep_audio": c.get("keep_audio") if isinstance(c.get("keep_audio"), bool) else None,
                    "keep_subs": c.get("keep_subs") if isinstance(c.get("keep_subs"), bool) else None,
                    "note": str(c.get("note") or "").strip()[:200],
                })

        # 画幅（P11）：不传就是原样，与改造前的出片完全一致
        ratio = (data.get("ratio") or "").strip()
        if ratio and ratio not in pipeline.canvas.RATIOS:
            return self._err(f"不支持的画面比例：{ratio}")
        fit = (data.get("fit") or pipeline.canvas.DEFAULT_FIT).strip()
        if fit not in pipeline.canvas.FITS:
            fit = pipeline.canvas.DEFAULT_FIT
        try:
            res = int(data.get("res") or 1080)
        except (TypeError, ValueError):
            res = 1080
        if res not in pipeline.canvas.RESOLUTIONS:
            res = 1080
        out_dir = (data.get("out_dir") or "").strip()
        if not out_dir:
            out_dir = str(Path(videos[0]).parent / "edit_out")
        Path(out_dir).mkdir(parents=True, exist_ok=True)

        # 长片切片（P12）：mode=slice 时只处理一条素材，挑完直接渲全部候选
        mode = (data.get("mode") or "").strip()
        if mode not in ("", "slice"):
            return self._err(f"不支持的模式：{mode}")
        if mode == "slice" and bool(data.get("no_cut")):
            # 两条路正好相反：切片是从长片里挑高光，不剪片是整条都留。静默取一条会让人以为没生效。
            return self._err("切片是「从长片里挑高光」，和「不剪片」只能选一个")
        s_opts: dict = {}
        if mode == "slice":
            if len(videos) > 1:
                return self._err("切片只处理一条素材；多条素材请先拼成一条")
            raw = data.get("slice_opts") or {}
            if not isinstance(raw, dict):
                return self._err("slice_opts 格式不对")
            try:
                min_s = max(5, min(120, int(raw.get("min_s") or 15)))
                s_opts = {
                    "want": max(1, min(20, int(raw.get("want") or 8))),
                    "min_s": min_s,
                    # 上限必须比 min_s 大，否则一条都挑不出来，用户还不知道为什么
                    "max_s": max(min_s + 5, min(180, int(raw.get("max_s") or 60))),
                }
            except (TypeError, ValueError):
                return self._err("切片参数要填数字")

        job = pipeline.Job(
            id=os.urandom(6).hex(),
            videos=videos,
            music=music,
            topic=(data.get("topic") or "").strip(),
            out_dir=out_dir,
            burn_subs=bool(data.get("burn_subs", True)),
            voiceover=bool(data.get("voiceover", True)),
            cover=bool(data.get("cover", True)),
            mute_source=bool(data.get("mute_source", False)),
            # P27：不剪片（只拼接）/ 只用本机离线能力。两个都是这一单的选择，
            # 不写回 config.json；写入体里的 true/false 直接信，不做字符串猜测。
            no_cut=bool(data.get("no_cut", False)),
            offline=bool(data.get("offline", False)),
            clips=clips,
            cover_title=(data.get("cover_title") or "").strip(),
            script=(data.get("script") or "").strip(),
            ratio=ratio,
            fit=fit,
            res=res,
            sub_font=(data.get("sub_font") or "").strip(),
            cover_font=(data.get("cover_font") or "").strip(),
            mode=mode,
            slice_opts=s_opts,
        )
        REG.add(job)
        # 素材入库（P5）：用户这一刻已经决定要用它们了，先把路径记下。
        # 这里**不探测**——时长/分辨率等作业跑起来、pipeline 里算好那份再补上，
        # 多等一次 ffprobe 换一个页面上不细看的字段不值。
        try:
            conn = library.connect()
            try:
                for v in videos:
                    library.register(conn, v)
                if music:
                    library.register(conn, music)
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 - 素材库是便利，不是建作业的前提
            pass
        self._json({"id": job.id})

    def _api_tool_file(self, qs: dict) -> None:
        """工具产物下载。只认 convert_out，别的目录一律不给。"""
        d = (qs.get("d") or [""])[0]
        n = (qs.get("n") or [""])[0]
        if not d or not n:
            return self._err("参数不全")
        dirp = Path(d).resolve()
        if dirp.name != "convert_out":
            return self._err("只能取 convert_out 里的文件", 403)
        target = (dirp / n).resolve()
        if dirp not in target.parents:
            return self._err("越界访问", 403)
        if not target.is_file():
            return self._err("文件不在了", 404)
        self._stream_file(target)

    def _create_convert(self, data: dict) -> None:
        """格式转换：素材不走流水线，只跑一次 ffmpeg。"""
        files = [str(Path(v)) for v in (data.get("files") or []) if str(v).strip()]
        if not files:
            return self._err("至少选一个文件")
        for f in files:
            if not Path(f).is_file():
                return self._err(f"文件不在了：{f}")
        target = (data.get("target") or "mp4").strip()
        audio_only = bool(data.get("audio_only"))
        if audio_only:
            if target not in convert.AUDIO:
                return self._err(f"不支持的音频格式：{target}")
        elif target not in convert.CONTAINERS:
            return self._err(f"不支持的视频格式：{target}")
        # 产物统一放素材同级 convert_out/：不和作业混，也不会被扫进素材库
        out_dir = Path(files[0]).parent / "convert_out"
        job = pipeline.Job(
            id=os.urandom(6).hex(),
            videos=files,
            music=None,
            topic="",
            out_dir=str(out_dir),
            tool="convert",
            tool_opts={"target": target, "audio_only": audio_only},
        )
        REG.add(job)
        self._json({"id": job.id})

    # ---------- 绿幕抠图（P11） ----------
    def _key_args(self, qs: dict) -> tuple[Path, float, dict]:
        src = Path(((qs.get("file") or [""])[0] or "").strip())
        if not src.is_file():
            raise FileNotFoundError(f"素材不在了：{src}")
        try:
            at = max(0.0, float((qs.get("t") or ["0"])[0] or 0))
        except ValueError:
            at = 0.0
        try:
            opts = {
                "color": (qs.get("color") or [""])[0],
                "similarity": float((qs.get("sim") or [keying.DEFAULT_SIM])[0]),
                "blend": float((qs.get("blend") or [keying.DEFAULT_BLEND])[0]),
                "despill": (qs.get("despill") or ["1"])[0] != "0",
                "format": "mov",          # 预览只关心 alpha，不关心输出格式
            }
        except ValueError:
            return src, at, {}
        return src, at, opts

    def _api_key_sample(self, qs: dict) -> None:
        """自动取键色。取画面四角的中位色，主体的颜色带不偏它。"""
        try:
            src, at, _ = self._key_args(qs)
        except FileNotFoundError as e:
            return self._err(str(e), 404)
        work = KEY_TMP / hashlib.md5(str(src).encode("utf-8")).hexdigest()[:10]
        color = keying.sample_key(pipeline.config.load(), src, work, at)
        self._json({"color": color})

    def _api_key_preview(self, qs: dict) -> None:
        """抠一帧回 PNG（带 alpha）。前端铺棋盘格，透明区一眼看得出来。"""
        try:
            src, at, opts = self._key_args(qs)
        except FileNotFoundError as e:
            return self._err(str(e), 404)
        if not opts:
            return self._err("参数不是数字")
        work = KEY_TMP / hashlib.md5(str(src).encode("utf-8")).hexdigest()[:10]
        cfg = pipeline.config.load()
        if not (opts.get("color") or "").strip():
            opts["color"] = keying.sample_key(cfg, src, work, at)
        try:
            norm = keying.normalize(opts)
            png = keying.preview_png(cfg, src, at, norm, work)
        except ValueError as e:
            return self._err(str(e))
        except RuntimeError as e:
            return self._err(str(e), 500)
        self._send(200, png, "image/png")

    def _create_key(self, data: dict) -> None:
        files = [str(Path(v)) for v in (data.get("files") or []) if str(v).strip()]
        if len(files) != 1:
            return self._err("抠图一次处理一条素材")
        if not Path(files[0]).is_file():
            return self._err(f"文件不在了：{files[0]}")
        opts = data.get("opts") or {}
        try:
            keying.normalize(opts)
        except ValueError as e:
            return self._err(str(e))
        out_dir = Path(files[0]).parent / "convert_out"
        job = pipeline.Job(
            id=os.urandom(6).hex(),
            videos=files,
            music=None,
            topic="",
            out_dir=str(out_dir),
            tool="key",
            tool_opts=opts,
        )
        REG.add(job)
        self._json({"id": job.id})

    def _api_nl(self, body: dict) -> None:
        """一句话 → 表单字段（P11-5）。**纯函数**：不建任务、不写文件、不碰素材。

        模型不可用时降级成正则结果（`model:false`），前端会提示「只认出了这些」——
        一句话入口不该因为模型挂了就整个不能点。
        """
        text = str(body.get("text") or "").strip()
        try:
            d = nl_job.parse(pipeline.config.load(), text=text)
        except nl_job.NlError as e:
            return self._json({"ok": False, "error": str(e), "fields": {}, "actions": [],
                               "say": "", "ask": [], "rejected": [], "conflict": ""})
        self._json(d)

    def _slice_render(self, job_id: str, data: dict) -> None:
        """改选之后重渲。第一轮是自动渲全部候选，走到这儿说明用户改了勾选。"""
        job = REG.get(job_id)
        if not job:
            return self._err("作业不存在", 404)
        if job.mode != "slice":
            return self._err("这个作业不是切片作业", 400)
        if job.status in ("running", "queued"):
            return self._err("作业正在跑，等这一轮结束再改选", 409)
        ids = data.get("ids")
        if not isinstance(ids, list) or not ids:
            return self._err("至少勾一条")
        valid = {int(c["id"]) for c in job.candidates}
        picked: list[int] = []
        for x in ids:
            try:
                n = int(x)
            except (TypeError, ValueError):
                continue
            if n in valid and n not in picked:
                picked.append(n)
        if not picked:
            return self._err("勾选的编号不在候选里")
        job.resume_slice(picked)
        return self._json({"ok": True, "ids": picked})

    def _reveal(self, data: dict) -> None:
        p = Path((data.get("path") or "").strip())
        if not p.exists():
            return self._err("路径不存在")
        target = p if p.is_dir() else p.parent
        if os.name == "nt":
            os.startfile(str(target))   # noqa: S606 - 本机工具，打开资源管理器
        else:
            import subprocess
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(target)])
        self._json({"ok": True})

    # ---------- 编辑器（P1：只读时间线） ----------
    def _editor_page(self, qs: dict) -> None:
        """时间线页面。鉴权与首页同一套：回环直通、远端走 cookie 或 ?t=。"""
        if not EDIT.exists():
            return self._err("edit.html 不见了", 500)
        if not self._is_local() and not self._cookie_ok():
            t = (qs.get("t") or [""])[0]
            if t and secrets.compare_digest(t, TOKEN):
                back = "/edit"
                d = (qs.get("dir") or [""])[0]
                if d:
                    back += "?dir=" + quote(d, safe="")
                return self._send(302, b"", "text/html; charset=utf-8", {
                    "Location": back,
                    "Set-Cookie": "vu_token=" + TOKEN +
                                  "; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000"})
            return self._login_page(bool(t))
        self._send(200, EDIT.read_bytes(), "text/html; charset=utf-8")

    def _edit_dir(self, qs: dict) -> Path:
        """校验 ?dir= 真的是个作业目录。抛 ValueError，由 do_GET 统一回 400 + 原因。"""
        raw = (qs.get("dir") or [""])[0].strip()
        if not raw:
            raise ValueError("缺少 dir 参数（作业目录）")
        d = Path(raw).expanduser()
        if not d.is_dir():
            raise ValueError(f"目录不存在：{raw}")
        if not (d / "edl.json").exists() and not (d / "project.json").exists():
            # 切片作业只出几条切片、不写 edl.json。别的地方（出成片、改操作）都要求
            # 它存在，所以在这里补一次：用作业记的原片建一条「整条原片」的时间线。
            project.ensure_edl(d)
        if not (d / "edl.json").exists() and not (d / "project.json").exists():
            raise ValueError(f"不是作业目录（没有 edl.json）：{raw}")
        return d

    def _api_projects(self, qs: dict) -> None:
        """选作业用的列表：扫一层子目录，只挑有 edl.json 的。"""
        raw = (qs.get("path") or [""])[0].strip()
        root = Path(raw).expanduser() if raw else EDIT_ROOT
        self._json({"root": str(root), "exists": root.is_dir(),
                    "projects": project.project_dirs(root)})

    def _api_project(self, qs: dict) -> None:
        """时间线要的全部数据：每轨每条 clip 的全局起止 + 素材地址。

        时长由后端算（见 project.timeline），前端只画——两条轨各算一套迟早会打架。
        """
        self._json(self._project_payload(self._edit_dir(qs)))

    def _project_payload(self, d: Path) -> dict:
        """时间线数据的唯一组装处：GET 和「改完之后返回新状态」用的是同一份。

        两边各拼一次的话，改完那一次很容易漏字段（比如 export_pending），表现是
        「改完页面不提示要导出」——这种 bug 只发生在改完那一刻，看代码看不出来。
        """
        data = project.timeline(d)
        src = data.get("source") or ""
        data["source_url"] = ("/api/media?path=" + quote(src)) if src else ""
        return data

    def _editor_writable(self) -> bool:
        """`config.json` 里的 `editor.enabled` 是编辑功能的总开关。

        关掉之后页面还能看、能播，但不能改——出问题时把开关一关就退回「只读时间线」，
        比回滚代码快，也不影响已经打开的页面。
        """
        try:
            conf = pipeline.config.load().get("editor") or {}
        except Exception:      # noqa: BLE001 配置读不出来时不该把编辑器一起锁死
            return True
        return bool(conf.get("enabled", True))

    def _api_ops(self, body: dict) -> None:
        """编辑入口：apply / undo / redo / rebase / export。

        所有写操作只走这一个口子，是为了让**校验只有一份**：P4 的 AI 对话以后也往这里
        POST，和人点界面走同一条路。返回值统一是「改完之后的时间线」，前端整份替换，
        不做增量——增量更新是 bug 的温床，而这点数据量根本不需要省。
        """
        raw = str(body.get("dir") or "").strip()
        if not raw:
            return self._err("缺少 dir（作业目录）")
        d = Path(raw).expanduser()
        if not d.is_dir():
            return self._err(f"目录不存在：{raw}")
        if not (d / "edl.json").exists() and not (d / "project.json").exists():
            return self._err(f"不是作业目录（没有 edl.json）：{raw}")
        if not self._editor_writable():
            return self._err("编辑器写入已关闭（config.json 的 editor.enabled=false）", 403)

        action = str(body.get("action") or "apply").strip()
        try:
            if action == "export":
                edl = project.export_edl(d)
                return self._json({"ok": True, "action": "export",
                                   "segments": len(edl.get("segments") or []),
                                   "edl": edl, "project": self._project_payload(d)})
            proj, notes = project.mutate(d, body.get("ops") or [], action,
                                         str(body.get("track") or "video"))
        except ValueError as e:      # ops.OpError 是 ValueError：话术直接给用户看
            return self._err(str(e))
        self._json({"ok": True, "action": action, "notes": notes,
                    "clips": len(ops.video_clips(proj)),
                    "subs": len((project._track(proj, "subtitle") or {}).get("clips") or []),
                    "project": self._project_payload(d)})

    def _api_chat(self, body: dict) -> None:
        """一句话改片（P4）：模型把话翻成 op，这里只做三件事——校验、卡关、落地。

        落地永远走 `project.mutate → ops.apply_ops`，跟界面点按钮同一条路：
        校验只有一份，AI 改错了 Ctrl+Z 一样能退。

        三档结果：
          - 模型给的 op 干跑不过 / 没给出 op → `ok:false` + 原因，不落盘；
          - 指令里没有可核对的对象（「更紧凑一点」）→ `confirm:true`，只回提案；
          - 其余 → 直接落地，回新的时间线。
        """
        raw = str(body.get("dir") or "").strip()
        text = str(body.get("text") or "").strip()
        try:
            d = self._edit_dir({"dir": [raw]})
        except ValueError as e:
            return self._err(str(e))
        if not text:
            return self._err("说一句要改什么")
        if not self._editor_writable():
            return self._err("编辑器写入已关闭（config.json 的 editor.enabled=false）", 403)

        data = project.timeline(d)
        proj = project.load_project(d)
        try:
            plan = ai_edit.nl_to_ops(text, data, proj.get("media") or {},
                                     history=body.get("history") or [],
                                     sel=body.get("sel") or None)
        except ai_edit.AiError as e:
            # 模型连不上不是「改失败」，是「这次没改成」——放 200，让聊天区接着说话
            return self._json({"ok": False, "applied": False, "confirm": False,
                               "reply": str(e), "error": str(e), "ops": [],
                               "describes": [], "diff": []})

        base = {"ok": not plan["error"], "track": plan["track"], "ops": plan["ops"],
                "describes": plan["describes"], "diff": plan["diff"],
                "reply": plan["say"], "applied": False, "confirm": False}
        if plan["error"]:
            base["error"] = plan["error"]
            # error 才是「为什么不行」，say 只是模型的意图说明
            base["reply"] = plan["error"] if not plan["say"] else plan["say"]
            return self._json(base)
        if plan["need_confirm"]:
            base["confirm"] = True
            return self._json(base)

        try:
            _, notes = project.mutate(d, plan["ops"], "apply", plan["track"])
        except ValueError as e:      # 干跑到落地之间不该变，兜一层免得 500
            base.update({"ok": False, "error": str(e), "reply": str(e)})
            return self._json(base)
        base["applied"] = True
        base["notes"] = notes
        base["project"] = self._project_payload(d)
        self._json(base)

    def _api_render(self, body: dict) -> None:
        """「出成片」：把当前工程导出成 edl.json，然后**只重渲**这一个作业。

        为什么不复用首页那条流水线：那条会重跑转写 → 删减 → 配音，把人在时间线上
        做的改动全部覆盖掉，而且多等十几倍的时间。这里只做 render → cover → audit。
        """
        raw = str(body.get("dir") or "").strip()
        if not raw:
            return self._err("缺少 dir（作业目录）")
        d = Path(raw).expanduser()
        if not d.is_dir():
            return self._err(f"目录不存在：{raw}")
        if not (d / "edl.json").exists() and not (d / "project.json").exists():
            return self._err(f"不是作业目录（没有 edl.json）：{raw}")
        if not self._editor_writable():
            return self._err("编辑器写入已关闭（config.json 的 editor.enabled=false）", 403)

        running = REG.running_for(d)
        if running:
            # 同一条片子同时点两下会把 final.mp4 写花，直接把原来那个任务还给他
            return self._json({"id": running.id, "already": True})

        try:
            edl = project.export_edl(d)      # 导出是同步的、几十毫秒，失败了当场说
        except ValueError as e:
            return self._err(str(e))
        segs = edl.get("segments") or []
        if not segs:
            return self._err("时间线是空的，没有画面可出")

        opts = self._render_opts(d)
        job = pipeline.Job(
            id=os.urandom(6).hex(),
            videos=[str(edl.get("source") or "")],
            music=opts.get("music") or None,
            topic=str(opts.get("topic") or ""),
            out_dir=str(d.parent),
            burn_subs=bool(opts.get("burn_subs", True)),
            voiceover=False,                 # 重渲不重配旁白：声音已经在工程里
            cover=bool(opts.get("cover", True)),
            mute_source=bool(opts.get("mute_source", False)),
            no_cut=bool(opts.get("no_cut", False)),
            offline=bool(opts.get("offline", False)),
            # 逐条设置从 render_opts 读回来：重渲不再按段避让字幕（时间线是人改过的），
            # 但页面和日志要知道这几段当初是怎么设的
            clips=list(opts.get("clips") or []),
            cover_title=str(opts.get("cover_title") or ""),
            rerender=True,
        )
        job.edit_dir = d
        if job.music and not Path(job.music).exists():
            job.degrade("music.missing", f"配乐文件不在了（{job.music}），这次没有配乐")
            job.music = None
        REG.add(job)
        self._json({"id": job.id, "segments": len(segs),
                    "duration": round(sum(s["end"] - s["start"] for s in segs), 2)})

    def _render_opts(self, d: Path) -> dict:
        """重渲要按**上次出片时的设置**来。新作业会把它记在 .work/render_opts.json；
        老作业没记过，只能从产物反推——推不出来的（配乐）宁可不加，也不要凭空补一段。
        """
        try:
            opts = json.loads((d / ".work" / "render_opts.json").read_text(encoding="utf-8"))
            if isinstance(opts, dict):
                return opts
        except (OSError, json.JSONDecodeError):
            pass
        return {"cover": (d / "cover.jpg").exists(),
                "burn_subs": (d / "final.srt").exists(),
                "music": None, "mute_source": False, "cover_title": ""}

    def _api_thumb(self, qs: dict) -> None:
        """clip 缩略图：抽一帧落 .work/thumbs，同一帧只抽一次。

        缓存键是「源片时间 + 宽度」而不是 clip id：同一段素材被切开后，几个 clip
        常常指向同一帧，按 id 存会重复抽。
        """
        d = self._edit_dir(qs)
        try:
            t = max(0.0, float((qs.get("t") or ["0"])[0] or 0))
        except ValueError:
            return self._err("t 不是数字")
        try:
            w = max(40, min(640, int((qs.get("w") or ["160"])[0])))
        except ValueError:
            w = 160

        src = project.timeline(d)["source"]
        if not src or not Path(src).is_file():
            return self._err(f"素材不在了：{src or '（工程里没记素材）'}", 404)

        cache = d / ".work" / "thumbs" / f"{int(round(t * 10)):06d}_{w}.jpg"
        if not cache.exists():
            cache.parent.mkdir(parents=True, exist_ok=True)
            cmd = [pipeline.config.load()["ffmpeg"], "-y", "-hide_banner",
                   "-loglevel", "error", "-ss", f"{t:.3f}", "-i", src,
                   "-frames:v", "1", "-vf", f"scale={w}:-2", "-q:v", "6", str(cache)]
            r = subprocess.run(cmd, capture_output=True)
            if r.returncode != 0 or not cache.exists():
                msg = (r.stderr or b"").decode("utf-8", "replace")[-300:]
                return self._err("抽帧失败：" + msg, 500)
        self._send(200, cache.read_bytes(), "image/jpeg")

    # ---------- 画幅对比（P11） ----------
    def _api_ratio_samples(self, qs: dict) -> None:
        """三种填充各抽一帧，让用户在转之前看见差别。

        裁切会丢内容、且不可逆。光给一个下拉，用户没法判断，所以先看图。
        """
        src = Path(((qs.get("file") or [""])[0] or "").strip())
        if not src.is_file():
            return self._err(f"素材不在了：{src}", 404)
        ratio = ((qs.get("ratio") or ["9:16"])[0] or "9:16").strip()
        if ratio not in pipeline.canvas.RATIOS:
            return self._err(f"不支持的比例：{ratio}")
        try:
            res = int((qs.get("res") or ["1080"])[0])
        except ValueError:
            res = 1080
        w, h = pipeline.canvas.size_for(ratio, res)
        cfg = pipeline.config.load()
        info = pipeline.stream_info(cfg, src)
        at = max(0.0, float(info.get("duration") or 0) * 0.3)
        key = hashlib.md5(f"{src}|{at:.2f}|{w}x{h}".encode("utf-8")).hexdigest()[:12]
        RATIO_SAMPLES.mkdir(parents=True, exist_ok=True)
        for fit in pipeline.canvas.FITS:
            out = RATIO_SAMPLES / f"{key}_{fit}.png"
            if out.exists():
                continue
            vf = pipeline.canvas.fit_filter(fit, w, h, info.get("fps") or 30)
            cmd = [cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
                   "-ss", f"{at:.3f}", "-i", str(src), "-frames:v", "1",
                   "-vf", vf, str(out)]
            r = subprocess.run(cmd, capture_output=True)
            if r.returncode != 0 or not out.exists():
                msg = (r.stderr or b"").decode("utf-8", "replace")[-200:]
                return self._err("抽帧失败：" + msg, 500)
        self._json({"key": key, "size": [w, h],
                    "urls": {f: f"/api/ratio/sample?k={key}&f={f}"
                             for f in pipeline.canvas.FITS}})

    def _api_ratio_sample(self, qs: dict) -> None:
        key = (qs.get("k") or [""])[0]
        fit = (qs.get("f") or [""])[0]
        if not re.fullmatch(r"[0-9a-f]{12}", key) or fit not in pipeline.canvas.FITS:
            return self._err("参数不对")
        p = RATIO_SAMPLES / f"{key}_{fit}.png"
        if not p.exists():
            return self._err("这张对比图过期了，再点一次「看三种效果」", 404)
        self._send(200, p.read_bytes(), "image/png")

    # ---------- 字体（P11） ----------
    def _api_fonts(self, qs: dict) -> None:
        """可选字体。自带的排前面，换台电脑也长一样。"""
        self._json({"items": fonts.catalog(),
                    "default_sub": fonts.DEFAULT_SUB,
                    "default_cover": fonts.DEFAULT_COVER})

    def _api_font_preview(self, qs: dict) -> None:
        """渲一行示例字。只有一个名字的下拉框，用户没法判断选的是哪个。"""
        name = (qs.get("f") or [""])[0].strip()
        if not name:
            return self._err("要给字体名")
        text = ((qs.get("t") or ["永字八法 字幕样式 Aa 123"])[0] or "")[:40]
        try:
            png = fonts.preview(name, text)
        except FileNotFoundError:
            return self._err(f"没有这个字体：{name}", 404)
        except Exception as e:  # noqa: BLE001 - PIL 的异常种类多，统一回一句人话
            return self._err(f"预览没出来：{e}", 500)
        self._send(200, png, "image/png")

    # ---------- 素材库（P5） ----------
    def _api_library(self, qs: dict) -> None:
        """用过的素材，最近用的排前面。

        **库是空的就顺手把历史作业收一遍**（扫 EDIT_ROOT 下每个 edl.json 的 media）。
        没有这一步，老用户第一次点开素材库看到的是空白——功能等于不存在。
        只在空库时扫：库有内容了还每次扫目录，条目一多就会明显变慢。
        """
        kind = (qs.get("kind") or ["video"])[0].strip() or None
        if kind == "all":
            kind = None
        q = (qs.get("q") or [""])[0]
        conn = library.connect()
        try:
            s = library.stats(conn)
            scanned = 0
            if s["count"] == 0:
                scanned = library.scan_edits(conn, EDIT_ROOT)
                if scanned:
                    s = library.stats(conn)
            items = library.list_assets(conn, kind=kind, q=q)
        finally:
            conn.close()
        self._json({"items": items, "stats": s, "scanned": scanned, "root": str(EDIT_ROOT)})

    def _api_library_thumb(self, qs: dict) -> None:
        """素材缩略图。没有就现抽一张落盘，下次直接给文件。

        抽帧串行：几行代码的锁换「同一条素材被列表和预览同时请求时不会写出半张图」。
        一屏 20 张串起来约 2~3 秒，且只有第一次是这样。
        """
        try:
            aid = int((qs.get("id") or ["0"])[0])
        except ValueError:
            return self._err("id 不是数字")
        conn = library.connect()
        try:
            if not library.get_asset(conn, aid):
                return self._err("素材不存在", 404)
            with THUMB_LOCK:
                f = library.thumb_file(conn, aid, pipeline.config.load())
        finally:
            conn.close()
        if not f:
            return self._err("缩略图抽不出来：源文件可能已被移动或删除", 404)
        self._send(200, f.read_bytes(), "image/jpeg",
                   {"Cache-Control": "max-age=600"})

    def _api_library_scan(self, body: dict) -> None:
        """手动重扫作业目录。新加进 EDIT_ROOT 的老作业不会自己进库，点一下收进来。"""
        root = Path((body.get("root") or str(EDIT_ROOT)).strip()).expanduser()
        if not root.is_dir():
            return self._err(f"目录不存在：{root}")
        conn = library.connect()
        try:
            n = library.scan_edits(conn, root)
            s = library.stats(conn)
        finally:
            conn.close()
        self._json({"ok": True, "scanned": n, "stats": s})

    def _api_library_add(self, body: dict) -> None:
        """把磁盘上任意一个视频登记进素材库（剪映左上角那个「导入」）。

        不搬文件、不复制：库里只有路径，跟出片页选素材用的是同一份记录。
        入库时探一次时长——插入到时间线要拿它算「这段素材能把片子拉长多少」，
        缺了它得等拖的时候才报错。
        """
        raw = str(body.get("path") or "").strip()
        if not raw:
            return self._err("没给文件路径")
        p = Path(raw).expanduser()
        if not p.is_file():
            return self._err(f"文件不存在：{raw}")
        suf = p.suffix.lower()
        if suf in pipeline.VIDEO_EXT:
            try:
                info = pipeline.stream_info(pipeline.config.load(), p)
            except Exception as e:  # noqa: BLE001 - ffprobe 的各种失败都归成一句话
                return self._err(f"读不出这个视频的信息：{e}")
        elif suf in pipeline.AUDIO_EXT:
            # 音频没有画面，`stream_info()` 会因为「没有视频轨道」直接抛错，
            # 只能自己探时长——时间线摆位置靠的就是这个数。
            try:
                data = pipeline.probe_json(pipeline.config.load(), p)
                dur = float((data.get("format") or {}).get("duration") or 0)
            except Exception as e:  # noqa: BLE001
                return self._err(f"读不出这个音频的信息：{e}")
            if dur <= 0:
                return self._err("这个音频探不出时长，没法摆到时间线上")
            info = {"width": 0, "height": 0, "fps": 0, "duration": dur, "has_audio": True}
        else:
            return self._err("只支持音视频文件")
        conn = library.connect()
        try:
            aid = library.register(conn, p, info)
            item = library.get_asset(conn, aid)
        finally:
            conn.close()
        self._json({"ok": True, "item": item})

    # ---------- 文件（支持 Range，<video> 才能拖进度） ----------
    def _serve_media(self, path: str) -> None:
        """给页面上的原片监视框放素材：按 Range 流式返回，能播也能拖进度条。

        两条都是必须的：页面是 http 起的，`<video src="file:///…">` 会被浏览器拦掉；
        而 `<video>` 要的是分段（Range），一次性灌整个文件的话拖进度条就没反应。
        只放行音视频后缀——这个口子只用来预览，不该变成任意文件读取。
        """
        p = Path(path)
        if not p.is_file():
            return self._err("文件不存在", 404)
        if p.suffix.lower() not in MEDIA_SUFFIXES:
            return self._err("只能预览音视频文件", 400)
        self._stream_file(p)

    def _api_transcript(self, job_id: str) -> None:
        """作业目录里现成的转写结果 → 前 400 句，给首页监视框做「自动打字幕」。

        只读：不改作业、不触发转写。transcripts/ 还没有就返回空数组（200），不是错误：
        转写没跑到那一步时前端本来就该显示「识别中」。
        """
        job = REG.get(job_id)
        if not job or not job.edit_dir:
            return self._err("作业不存在", 404)
        root = job.edit_dir / "transcripts"
        try:
            root = root.resolve()
            if job.edit_dir.resolve() not in root.parents:
                return self._err("越界访问", 403)
        except OSError:
            return self._json({"lines": [], "chars": 0, "language": "", "files": 0})

        lines: list[dict] = []
        chars = 0
        lang = ""
        files = sorted(root.glob("*.json")) if root.is_dir() else []
        for f in files:
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue          # 正在写一半的文件跳过，别为了可视化把接口搞成 500
            if not isinstance(d, dict):
                continue
            lang = str(d.get("language") or "") or lang
            units = d.get("phrases") or []
            if units:
                for u in units:
                    if not isinstance(u, dict):
                        continue
                    t = str(u.get("text") or "").strip()
                    if not t:
                        continue
                    lines.append({"start": round(float(u.get("start") or 0), 2),
                                  "end": round(float(u.get("end") or 0), 2), "text": t})
            else:
                buf: list[str] = []
                a = b = 0.0
                for w in d.get("words") or []:
                    if not isinstance(w, dict):
                        continue
                    t = str(w.get("text") or "")
                    if not t.strip():
                        continue
                    s = float(w.get("start") or 0)
                    e = float(w.get("end") or s)
                    if not buf:
                        a = s
                    buf.append(t)
                    b = e
                    if len("".join(buf).strip()) >= 18 or (e - a) > 4.0:
                        lines.append({"start": round(a, 2), "end": round(b, 2),
                                      "text": "".join(buf).strip()})
                        buf = []
                if buf:
                    lines.append({"start": round(a, 2), "end": round(b, 2),
                                  "text": "".join(buf).strip()})
        chars = sum(len(x["text"]) for x in lines)
        self._json({"lines": lines[:400], "chars": chars, "language": lang,
                    "files": len(files)})

    def _serve_file(self, job_id: str, name: str, dl: str = "") -> None:
        job = REG.get(job_id)
        if not job or not job.edit_dir:
            return self._err("作业不存在", 404)
        target = (job.edit_dir / name).resolve()
        if job.edit_dir.resolve() not in target.parents:
            return self._err("越界访问", 403)
        if not target.exists():
            return self._err("文件不存在", 404)
        # 没带 ?dl=（旧页面 / 播放器自带下载 / 右键另存）也要用主题名：
        # 这单的产物清单里本来就存着「文件名 → 下载名」，直接拿来用。
        attach = bool(dl)
        if not dl:
            dl = next((o.get("dl") or "" for o in (job.outputs or [])
                       if o.get("name") == name), "")
        self._stream_file(target, dl, attach=attach)

    def _stream_file(self, target: Path, dl: str = "", attach: bool = False) -> None:
        size = target.stat().st_size
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if target.suffix.lower() == ".srt":
            ctype = "text/plain; charset=utf-8"

        rng = self.headers.get("Range")
        if rng:
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
            if not m:
                return self._err("Range 不合法", 416)
            start = int(m.group(1)) if m.group(1) else 0
            end = int(m.group(2)) if m.group(2) else size - 1
            end = min(end, size - 1)
            if start > end:
                return self._err("Range 不合法", 416)
            data = self._read_range(target, start, end)
            self.send_response(206)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Content-Length", str(len(data)))
            # 206 也要给名字：有的浏览器下载大文件会先发一个 bytes=0- 的 Range，
            # 这条分支不给头的话，文件名又退回 URL 末段的 final.mp4。
            self.send_header("Content-Disposition", _disposition(target.name, dl, attach))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(size))
        # 带 dl= 就是「点了下载」：写 attachment 并照它命名，浏览器不会再退回 final.mp4。
        self.send_header("Content-Disposition", _disposition(target.name, dl, attach))
        self.end_headers()
        try:
            with target.open("rb") as f:
                while chunk := f.read(1 << 20):
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    @staticmethod
    def _read_range(target: Path, start: int, end: int) -> bytes:
        with target.open("rb") as f:
            f.seek(start)
            return f.read(end - start + 1)


def pick_port(want: int) -> int:
    for port in range(want, want + 20):
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise SystemExit("8765 起连续 20 个端口都被占用，换一个 --port")


def align_console_encoding() -> None:
    """cmd 窗口的 chcp 和 Python 的 stdout 编码经常不是一回事：双击过 start.bat 的
    窗口是 65001，而 Python 可能仍按 936 写，中文日志就成了乱码。
    控制台里按当前代码页对齐，重定向到文件时固定 UTF-8。"""
    if os.name != "nt":
        return
    try:
        import ctypes
        codec = f"cp{ctypes.windll.kernel32.GetConsoleOutputCP()}"
    except Exception:  # noqa: BLE001 - 拿不到就按原样输出，不值得因此起不来
        return
    for stream in (sys.stdout, sys.stderr):
        try:
            want = codec if stream.isatty() else "utf-8"
            if (stream.encoding or "").lower().replace("-", "") != want:
                stream.reconfigure(encoding=want, errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def main() -> None:
    global TOKEN
    align_console_encoding()
    ap = argparse.ArgumentParser(description="LOCAL CUT 剪辑台")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="0.0.0.0",
                    help="绑定地址，默认 0.0.0.0 让同 WiFi 的手机也能打开；"
                         "只在本机用就写 127.0.0.1")
    ap.add_argument("--no-open", action="store_true")
    args = ap.parse_args()

    host = args.host
    port = pick_port(args.port)
    url = f"http://127.0.0.1:{port}/"
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    print(f"剪辑台已启动：{url}")
    if host != "127.0.0.1":
        TOKEN = load_token()
        ip = lan_ip()
        print(f"  局域网   http://{ip}:{port}/?t={TOKEN}")
        print(f"  访问码   {TOKEN}（写在 {TOKEN_FILE}，删掉文件会重新生成）")
        print("  本机打开不需要访问码；手机在同一 WiFi 下用上面的局域网地址。")
    else:
        print("  仅本机可访问（--host 127.0.0.1）。去掉这个参数就会同时监听局域网。")
    # ffmpeg 组件齐不齐：缺 libass 只会在渲染到烧字幕那一步炸，在这里先说一句更省事
    try:
        doc = doctor.check(pipeline.config.load())
        if not doc["ok"]:
            print(f"  [ffmpeg] {doctor.human(doc)}")
    except Exception as e:  # noqa: BLE001 探测失败不该挡住启动
        print(f"  [ffmpeg] 组件探测没跑起来（{type(e).__name__}），渲染照常")
    # 配音要 edge-tts、封面要 Pillow，缺了不影响剪片，但页面上的两个开关会失败
    for mod, tip in (("edge_tts", "自动配音"), ("PIL", "封面")):
        try:
            __import__(mod)
        except ImportError:
            print(f"  [注意] 当前 Python 没有 {mod}，{tip}不可用："
                  f"{sys.executable} -m pip install "
                  f"{'edge-tts' if mod == 'edge_tts' else 'pillow'}")
    print("关闭窗口或 Ctrl+C 退出")
    if not args.no_open:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
    finally:
        srv.server_close()      # 先把端口让出来，新进程才 bind 得到同一个号
    if not Restart.wanted:
        return
    if os.environ.get("VU_RESTART_LOOP"):
        # start.bat 在外面兜着循环：退一个特殊码让它重跑。这条路最稳——新进程由同一个
        # cmd 起，窗口铁定还在；而「父进程 spawn + 自己退出」会让 cmd 走到结尾、窗口关掉，
        # 挂在这个控制台上的新进程会被一起带走。
        print("重启中：由启动脚本在同一个窗口里再起一遍…")
        sys.stdout.flush()
        os._exit(EXIT_RESTART)
    print("重启中：在同一个终端窗口里起新进程（端口、访问码都不变）…")
    sys.stdout.flush()
    try:
        proc = subprocess.Popen(_restart_argv(port), cwd=str(Path.cwd()))
    except Exception as e:  # noqa: BLE001 - 起不来就明说，不能让窗口静默消失
        print(f"[重启] 新进程没起来：{type(e).__name__}: {e}")
        return
    if _wait_child_ready(port, proc.pid):
        print(f"重启完成：新进程 pid={proc.pid}，还在 {port} 端口。这个窗口别关，日志还在这里打。")
        sys.stdout.flush()
        os._exit(0)
    print(f"[重启] 新进程（pid={proc.pid}）没在 {port} 端口应答。"
          f"看它上面的报错，或手动重跑一次。")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
