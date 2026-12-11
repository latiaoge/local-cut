"""这台机器的 ffmpeg 能不能跑完我们这条链（P7-3）。

`config.require_binaries()` 只回答「这个 exe 在不在」。缺 libass 的时候 exe 明明在，
一路切段、混音、响度都过，直到**烧字幕那一步**才炸——前面几十秒全白跑，报错还是
ffmpeg 的原文（「No such filter: 'subtitles'」），不像人话。

所以这里问的是另一个问题：这个 build **编译进去**了哪些组件。

探测用 `ffmpeg -h filter=<名>` / `-h encoder=<名>`，看输出不看退出码：实测
`-h filter=nope_xyz` 也是 exit 0，只有内容能区分。这样做还绕开了 `-filters` 的
列格式差异（6.1 三个 flag 字符、8.x 两个、Windows 带 CRLF）。

三态，其中 unknown **不当作通过**：
    available  —— 用到了，且能用
    missing    —— 用到了，但这台机器没有
    unknown    —— 探测本身没结论（命令跑不起来、输出认不出）。不是「没有」，是「不知道」

结论按 ffmpeg 的路径 + mtime + 版本串缓存到 `data/doctor.json`：一次探测 12 项约 0.4s，
不缓存会把 P6 压到 1.3s 的渲染拖回 1.7s。

    python helpers/doctor.py            # 看一眼这台机器
    python helpers/doctor.py --json
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

# 缓存格式变了就 +1，别让老结论被当成新的
DOCTOR_VER = 1
CACHE = Path(__file__).resolve().parent.parent / "data" / "doctor.json"

# 这条链真正用到的组件。加新滤镜/编码器时**同时**往这里加，否则探测等于没探。
NEED_FILTERS = ("subtitles", "loudnorm", "alimiter", "fade", "afade",
                "scale", "pad", "concat", "asetpts", "anullsrc")
NEED_ENCODERS = ("libx264", "aac")

# 探测命令本身的超时。ffmpeg -h 是瞬时的，卡住说明这台机器有问题，
# 不该让它把渲染入口一起挂住。
PROBE_TIMEOUT = 20


def _probe(cfg: dict, kind: str, name: str) -> str:
    """探一个组件，返回 available / missing / unknown。"""
    arg = f"filter={name}" if kind == "filter" else f"encoder={name}"
    try:
        r = subprocess.run([cfg["ffmpeg"], "-hide_banner", "-h", arg],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=PROBE_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        # exe 不在、跑不起来、超时：全都归 unknown。**不能记成 missing**——
        # 「没探出来」和「确实没有」是两件事，后者会让人去重装 ffmpeg。
        return "unknown"
    out = f"{r.stdout or ''}\n{r.stderr or ''}"
    head = next((ln.strip() for ln in out.splitlines() if ln.strip()), "")
    if kind == "filter":
        if re.match(rf"Filter\s+{re.escape(name)}\b", head):
            return "available"
        if "Unknown filter" in out:
            return "missing"
    else:
        if re.match(rf"Encoder\s+{re.escape(name)}\b", head):
            return "available"
        if "is not recognized" in out:
            return "missing"
    return "unknown"


def _version(cfg: dict) -> str:
    try:
        r = subprocess.run([cfg["ffmpeg"], "-hide_banner", "-version"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=PROBE_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return ""
    return next((ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()), "")


def _fingerprint(cfg: dict) -> dict:
    """缓存键：路径 + size + mtime。

    故意**不**把版本串算进来：取版本要再起一个 ffmpeg 进程（约 30ms），
    而换了 build 的话 path/size/mtime 至少有一个会变，够用了。
    """
    p = Path(cfg["ffmpeg"])
    try:
        st = p.stat()
        size, mtime = st.st_size, int(st.st_mtime)
    except OSError:
        size, mtime = -1, -1
    return {"v": DOCTOR_VER, "path": str(p), "size": size, "mtime": mtime}


def _wanted() -> list[str]:
    return list(NEED_FILTERS) + list(NEED_ENCODERS)


def _covers(cached: dict, names: list[str]) -> bool:
    """缓存里是不是**每一项都探过**。

    只比 ffmpeg 指纹不够：代码里新加一个必需滤镜（或升级后清单变了），指纹没变，
    缓存的旧结论里根本没有它，于是"缺不缺"永远查不出来。这里按名字集合兜一层，
    不指望有人记得去 bump DOCTOR_VER。
    """
    got = {str(i.get("name") or "") for i in cached.get("items") or []}
    return set(names) <= got


def _recount(rep: dict) -> dict:
    """按**当前**清单重算结论。

    缓存里可能留着已经不要的旧项（清单改小、或某次用临时清单探过），
    原样返回会让「缺 nope_x」这种早就不成立的结论一直挂着。
    """
    names = set(_wanted())
    items = [i for i in rep.get("items") or [] if i.get("name") in names]
    keep = {i["name"] for i in items}
    rep["items"] = items
    rep["missing"] = [n for n in rep.get("missing") or [] if n in keep]
    rep["unknown"] = [n for n in rep.get("unknown") or [] if n in keep]
    rep["ok"] = not rep["missing"] and not rep["unknown"]
    return rep


def check(cfg: dict, force: bool = False) -> dict:
    """探一遍（默认走缓存）。返回 {ok, items, missing, unknown, key, version, cached}。"""
    fp = _fingerprint(cfg)
    if not force:
        cached = _read_cache()
        if cached and cached.get("key") == fp and _covers(cached, _wanted()):
            out = dict(cached)
            out["cached"] = True
            return _recount(out)

    items = [{"kind": "filter", "name": n, "status": _probe(cfg, "filter", n)}
             for n in NEED_FILTERS]
    items += [{"kind": "encoder", "name": n, "status": _probe(cfg, "encoder", n)}
              for n in NEED_ENCODERS]
    missing = [i["name"] for i in items if i["status"] == "missing"]
    unknown = [i["name"] for i in items if i["status"] == "unknown"]
    out = {"ok": not missing and not unknown, "items": items,
           "missing": missing, "unknown": unknown,
           "key": fp, "version": _version(cfg), "cached": False}
    _write_cache(out)
    return out


def _read_cache() -> dict | None:
    try:
        return json.loads(CACHE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _write_cache(rep: dict) -> None:
    try:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass          # 缓存写不进去只影响速度，不该让探测失败


def human(rep: dict) -> str:
    """一句话说清，给终端和页面日志用。"""
    if rep["missing"]:
        return (f"这台 ffmpeg 缺 {len(rep['missing'])} 个必需组件："
                f"{'、'.join(rep['missing'])}。烧字幕/响度会在中途失败，"
                f"换一个 full build 的 ffmpeg（config.json 的 ffmpeg 路径）。")
    if rep["unknown"]:
        return (f"有 {len(rep['unknown'])} 个组件探不出来：{'、'.join(rep['unknown'])}。"
                f"不能确认能不能用，渲染照跑，真失败时先看这里。")
    return f"ffmpeg 组件齐全（{len(rep['items'])} 项）。"


def main() -> None:
    ap = argparse.ArgumentParser(description="探这台机器的 ffmpeg 能不能跑完整条链")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--force", action="store_true", help="无视缓存重探")
    args = ap.parse_args()

    import config
    cfg = config.load()
    rep = check(cfg, force=args.force)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
        return
    print(f"ffmpeg：{rep['version'] or '（版本读不出来）'}")
    print(f"路径：{rep['key']['path']}")
    for it in rep["items"]:
        print(f"  {it['status']:>9}  {it['kind']:7} {it['name']}")
    print(("（缓存）" if rep["cached"] else "") + human(rep))


if __name__ == "__main__":
    main()
