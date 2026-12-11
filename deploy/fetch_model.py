"""从 ModelScope 拉 faster-whisper 模型（国内实测 10MB/s，HF 镜像只有 1MB/s）。

只用 requests，不装 modelscope 包——那个包会拖进一堆无关依赖。

用法：
    python fetch_model.py                          # 下到 %LOCALAPPDATA%\\video-use\\models\\faster-whisper-small
    python fetch_model.py --dest D:\\models\\fw-small
    python fetch_model.py --check                  # 只校验已有文件，不下载
    python fetch_model.py --repo pengzhendong/faster-whisper-small
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

REQUIRED = ["model.bin", "config.json", "tokenizer.json", "vocabulary.txt"]
DEFAULT_REPO = "pengzhendong/faster-whisper-small"
API = "https://modelscope.cn/api/v1/models/{repo}/repo/files"
RAW = "https://modelscope.cn/models/{repo}/resolve/master/{name}"


def default_dest() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "video-use" / "models" / "faster-whisper-small"


def list_blobs(session, repo: str, rev: str = "master") -> list[str]:
    r = session.get(API.format(repo=repo),
                    params={"Revision": rev, "Root": ""}, timeout=30)
    r.raise_for_status()
    data = r.json()
    if "Data" not in data:
        raise SystemExit(f"ModelScope 返回异常：{str(data)[:200]}")
    files = data["Data"]["Files"]
    return [f["Path"] for f in files
            if f["Type"] == "blob" and not f["Path"].startswith(".")]


def verify(dest: Path) -> list[str]:
    if not dest.is_dir():
        return REQUIRED
    return [f for f in REQUIRED if not (dest / f).exists()]


def main() -> None:
    ap = argparse.ArgumentParser(description="下载 faster-whisper 模型")
    ap.add_argument("--dest", default=str(default_dest()))
    ap.add_argument("--repo", default=DEFAULT_REPO)
    ap.add_argument("--check", action="store_true", help="只校验，不下载")
    args = ap.parse_args()

    dest = Path(args.dest)
    missing = verify(dest)
    if args.check:
        if missing:
            print(f"模型不完整：{dest} 缺 {missing}")
            raise SystemExit(1)
        print(f"模型完整：{dest}")
        return

    try:
        import requests
    except ImportError:
        raise SystemExit("缺 requests，先跑 pip install requests")

    session = requests.Session()
    session.trust_env = True          # 走系统代理
    print(f"仓库：{args.repo}")
    names = list_blobs(session, args.repo)
    print(f"文件：{', '.join(names)}")
    dest.mkdir(parents=True, exist_ok=True)

    for name in names:
        out = dest / name
        if out.exists() and out.stat().st_size > 0:
            print(f"  跳过 {name}（已存在）")
            continue
        url = RAW.format(repo=args.repo, name=name)
        with session.get(url, stream=True, timeout=180) as resp:
            resp.raise_for_status()
            total = int(resp.headers.get("content-length", 0))
            tmp = out.with_suffix(out.suffix + ".part")
            done = 0
            with open(tmp, "wb") as fh:
                for chunk in resp.iter_content(1 << 20):
                    fh.write(chunk)
                    done += len(chunk)
                    if total:
                        pct = done * 100 // total
                        print(f"\r  {name}  {done/1048576:.1f}/{total/1048576:.1f}MB {pct}%",
                              end="", flush=True)
            tmp.replace(out)
        print(f"\r  {name}  {out.stat().st_size/1048576:.1f}MB  完成")

    missing = verify(dest)
    if missing:
        print(f"下载后仍缺：{missing}")
        raise SystemExit(1)
    print(f"\n模型就绪：{dest}")


if __name__ == "__main__":
    main()
