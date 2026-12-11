"""素材库：把用过的素材记进 SQLite，下次选素材不用再翻目录找。

三条约定（每条都有代价，写在这儿免得后面反复讨论）：

1. **只记路径，不搬文件**。同一素材被两个工程引用是常态。复制一份进库既费空间，
   又会让「改的是哪一份」变成一个新问题。
2. **只标不删**。文件被移走时把条目降级成 `exists=false`，记录留在库里：
   移动硬盘今天没插，不代表这条素材已经不要了。真要清，走 `--forget` 显式删。
3. **入册不额外探测**。时长/分辨率用作业已经算过的那份（`pipeline.stream_info`）传进来，
   绝不为入库再跑一遍 ffprobe——那是每条素材多等 0.2 秒，换一个页面上不细看的字段。

库落在 `data/library.db`，缩略图在 `data/thumbs/`。两者都是本机数据：
里面有绝对路径和抽帧图，跨机器没有意义，同步只传代码不传 `data/`。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
DATA = SKILL_DIR / "data"

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".avi", ".flv", ".webm", ".m4v", ".ts", ".wmv"}
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".wma"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS assets(
  id           INTEGER PRIMARY KEY,
  key          TEXT UNIQUE NOT NULL,   -- 归一化路径，去重就靠它
  path         TEXT NOT NULL,          -- 原样绝对路径，给用户看、给 ffmpeg 用
  name         TEXT NOT NULL,
  kind         TEXT NOT NULL,          -- video | audio
  size         INTEGER DEFAULT 0,
  mtime        REAL DEFAULT 0,
  dur          REAL,
  w            INTEGER,
  h            INTEGER,
  fps          REAL,
  has_audio    INTEGER,
  thumb        TEXT,                   -- data/thumbs 下的文件名，空=还没抽
  added_at     REAL NOT NULL,
  last_used_at REAL,
  use_count    INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS usages(
  asset_id INTEGER NOT NULL,
  edit_dir TEXT NOT NULL,
  used_at  REAL NOT NULL,
  PRIMARY KEY(asset_id, edit_dir)
);
CREATE INDEX IF NOT EXISTS idx_assets_used ON assets(last_used_at DESC);
"""


class LibraryError(RuntimeError):
    pass


# ---------- 路径 ----------

def normalize(path: str | Path) -> str:
    """去重键：绝对路径 + 小写 + 正斜杠。

    Windows 上 `D:\\a\\B.mp4` 和 `d:/a/b.mp4` 是同一个文件，不归一化就会入库两条，
    用户看到"重复素材"却找不到区别。`normcase` 在 POSIX 上不动大小写，
    也正好是我们要的（Linux 上区分大小写）。
    """
    p = os.path.abspath(os.path.expanduser(str(path)))
    return os.path.normcase(p).replace("\\", "/")


def kind_of(path: str | Path) -> str:
    suf = Path(path).suffix.lower()
    if suf in VIDEO_EXT:
        return "video"
    if suf in AUDIO_EXT:
        return "audio"
    return "other"


def _root(root: str | Path | None = None) -> Path:
    """库放哪儿。默认项目下的 `data/`，可用环境变量 `VU_LIBRARY_DIR` 指到别处
    （想把库放 NAS/移动硬盘时用；测试也靠它把真实库隔离掉）。"""
    return Path(root or os.environ.get("VU_LIBRARY_DIR") or DATA)


def db_path(root: str | Path | None = None) -> Path:
    return _root(root) / "library.db"


def thumb_dir(root: str | Path | None = None) -> Path:
    return _root(root) / "thumbs"


def connect(root: str | Path | None = None) -> sqlite3.Connection:
    p = db_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    # timeout：两个作业同时跑时 index 页也要读库，锁 3 秒就好，不要立刻抛 locked
    conn = sqlite3.connect(p, timeout=3.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


# ---------- 写 ----------

def register(conn: sqlite3.Connection, path: str | Path, info: dict | None = None) -> int:
    """入库或刷新一条。**不探测**，info 只填调用方已经有的字段。

    info 可含：dur / w / h / fps / has_audio（`pipeline.stream_info` 的键名是
    duration/width/height/fps/has_audio，这里两种都认）。
    """
    p = Path(path)
    if not p.exists():
        raise LibraryError(f"文件不存在：{p}")
    st = p.stat()
    key = normalize(p)
    dur = _pick(info, "dur", "duration")
    w = _pick(info, "w", "width")
    h = _pick(info, "h", "height")
    fps = _pick(info, "fps")
    has_audio = _pick(info, "has_audio")

    row = conn.execute("SELECT id, dur, w, h, thumb FROM assets WHERE key=?", (key,)).fetchone()
    if row:
        # 只刷新体积/时间戳和缺的元数据，**不动 path/name**：
        # 第一次入库时文件是真实存在的，那时记下的写法才是用户认得的那个。
        conn.execute(
            """UPDATE assets SET size=?, mtime=?,
                 dur=COALESCE(?, dur), w=COALESCE(?, w), h=COALESCE(?, h),
                 fps=COALESCE(?, fps), has_audio=COALESCE(?, has_audio)
               WHERE id=?""",
            (st.st_size, st.st_mtime,
             dur, w, h, fps, None if has_audio is None else int(bool(has_audio)), row["id"]))
        conn.commit()
        return int(row["id"])

    cur = conn.execute(
        """INSERT INTO assets(key, path, name, kind, size, mtime, dur, w, h, fps,
                              has_audio, added_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (key, str(p), p.name, kind_of(p), st.st_size, st.st_mtime,
         dur, w, h, fps, None if has_audio is None else int(bool(has_audio)), time.time()))
    conn.commit()
    return int(cur.lastrowid)


def record_use(conn: sqlite3.Connection, path: str | Path, edit_dir: str | Path,
               info: dict | None = None) -> int:
    """记一次「这个作业用了这条素材」。同一作业重复调用不重复计数——
    编辑器里点十次「出成片」不该让使用次数涨到十。
    """
    aid = register(conn, path, info)
    ed = str(Path(edit_dir).resolve())
    now = time.time()
    hit = conn.execute("SELECT 1 FROM usages WHERE asset_id=? AND edit_dir=?",
                       (aid, ed)).fetchone()
    if hit:
        conn.execute("UPDATE usages SET used_at=? WHERE asset_id=? AND edit_dir=?", (now, aid, ed))
        conn.execute("UPDATE assets SET last_used_at=? WHERE id=?", (now, aid))
    else:
        conn.execute("INSERT INTO usages(asset_id, edit_dir, used_at) VALUES(?,?,?)", (aid, ed, now))
        conn.execute("UPDATE assets SET last_used_at=?, use_count=use_count+1 WHERE id=?",
                     (now, aid))
    conn.commit()
    return aid


def forget(conn: sqlite3.Connection, asset_id: int, root: str | Path | None = None) -> None:
    """显式删除一条（含缩略图）。默认不给界面这个口子：失效条目留着比删掉安全。"""
    row = conn.execute("SELECT thumb FROM assets WHERE id=?", (asset_id,)).fetchone()
    if row and row["thumb"]:
        f = thumb_dir(root) / row["thumb"]
        if f.exists():
            f.unlink(missing_ok=True)
    conn.execute("DELETE FROM usages WHERE asset_id=?", (asset_id,))
    conn.execute("DELETE FROM assets WHERE id=?", (asset_id,))
    conn.commit()


# ---------- 读 ----------

def _item(row: sqlite3.Row, with_exists: bool = True) -> dict:
    d = {k: row[k] for k in row.keys()}
    d["has_audio"] = None if d.get("has_audio") is None else bool(d["has_audio"])
    d["thumb_url"] = f"/api/library/thumb?id={d['id']}" if d.get("thumb") else None
    if with_exists:
        # 每条 stat 一次：120 条也就几毫秒，换来「文件不在了」能即时显示。
        # 这里刻意不缓存——缓存了就要管失效，而素材被移走正是要发现的那件事。
        d["exists"] = Path(d["path"]).is_file()
    return d


def list_assets(conn: sqlite3.Connection, kind: str | None = None, q: str = "",
                limit: int = 120) -> list[dict]:
    """最近用过的排前面；没用过的按入库时间。"""
    sql = "SELECT * FROM assets"
    args: list = []
    where = []
    if kind:
        where.append("kind=?")
        args.append(kind)
    if q.strip():
        where.append("name LIKE ?")
        args.append(f"%{q.strip()}%")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY COALESCE(last_used_at, added_at) DESC LIMIT ?"
    args.append(max(1, min(500, limit)))
    return [_item(r) for r in conn.execute(sql, args)]


def get_asset(conn: sqlite3.Connection, asset_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
    return _item(row) if row else None


def usages_of(conn: sqlite3.Connection, asset_id: int) -> list[str]:
    rows = conn.execute("SELECT edit_dir FROM usages WHERE asset_id=? ORDER BY used_at DESC",
                        (asset_id,)).fetchall()
    return [r["edit_dir"] for r in rows]


def stats(conn: sqlite3.Connection) -> dict:
    rows = conn.execute("SELECT * FROM assets").fetchall()
    missing = [r for r in rows if not Path(r["path"]).is_file()]
    total = sum(float(r["dur"] or 0) for r in rows)
    return {"count": len(rows), "missing": len(missing),
            "total_seconds": round(total, 1),
            "video": sum(1 for r in rows if r["kind"] == "video"),
            "audio": sum(1 for r in rows if r["kind"] == "audio")}


def scan_edits(conn: sqlite3.Connection, root: str | Path) -> int:
    """把「以前剪过的作业用过的素材」收进库。

    素材来源按可靠程度取：
      1. `project.json` 的 `media`（编辑器存下的完整素材表，含配乐）；
      2. `edl.json` 的 `media`（P0 之后写的才有）；
      3. `edl.json` 的 `source` —— 老作业只有这一个字段，**大部分作业走这条**。
    第一条没有 `media` 字段，只看它的话一个素材都收不到（实测 4 个作业收 0 条）。

    返回收进来的素材条数（同一素材被几个作业用过只算一条，但每个作业的引用都要记——
    「这个素材被哪几个工程用过」正是库要回答的问题）。
    """
    root = Path(root)
    if not root.is_dir():
        return 0
    seen: set[str] = set()
    for d in sorted(root.iterdir()):
        if not d.is_dir():
            continue
        rows: list[dict] = []
        pj = d / "project.json"
        if pj.is_file():
            try:
                rows = [m for m in (json.loads(pj.read_text(encoding="utf-8"))
                                    .get("media") or {}).values() if isinstance(m, dict)]
            except (OSError, ValueError):
                rows = []
        if not rows:
            edl = d / "edl.json"
            try:
                data = json.loads(edl.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            rows = [m for m in (data.get("media") or {}).values() if isinstance(m, dict)]
            if not rows and data.get("source"):
                rows = [{"path": data["source"], "dur": data.get("duration")}]

        for m in rows:
            if not m.get("path"):
                continue
            raw = Path(str(m["path"]))
            full = raw if raw.is_absolute() else (d / raw)
            if not full.is_file():
                continue          # 源文件已经搬走的，留着下次作业记（记录不凭空造）
            seen.add(normalize(full))
            try:
                # 老 edl 的 media 带 dur，正好省一次探测
                record_use(conn, full, d, {"dur": m.get("dur")})
            except (LibraryError, OSError, sqlite3.Error):
                continue
    return len(seen)


# ---------- 缩略图 ----------

def thumb_file(conn: sqlite3.Connection, asset_id: int, cfg: dict,
               width: int = 320, root: str | Path | None = None) -> Path | None:
    """取（必要时抽）一条素材的缩略图。

    抽帧点取 10% 处而不是第 0 帧：片头常常是黑场或台标，抽出来一片黑，
    在列表里等于没有缩略图。时长很短或探测不到时退回 0.5s。
    """
    row = conn.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
    if not row:
        return None
    src = Path(row["path"])
    if not src.is_file():
        return None

    name = row["thumb"] or (hashlib.sha1(row["key"].encode("utf-8")).hexdigest()[:16] + ".jpg")
    dest = thumb_dir(root) / name
    # 源文件没变就直接复用；mtime 变了重抽，避免"换了同名文件缩略图还是旧的"
    if dest.exists() and dest.stat().st_mtime >= src.stat().st_mtime:
        if not row["thumb"]:
            conn.execute("UPDATE assets SET thumb=? WHERE id=?", (name, asset_id))
            conn.commit()
        return dest

    dest.parent.mkdir(parents=True, exist_ok=True)
    dur = float(row["dur"] or 0)
    at = dur * 0.1 if dur > 2 else min(0.5, max(0.0, dur / 2))
    cmd = [cfg["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
           "-ss", f"{at:.3f}", "-i", str(src), "-frames:v", "1",
           "-vf", f"scale={int(width)}:-2", "-q:v", "5", str(dest)]
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0 or not dest.exists() or dest.stat().st_size == 0:
        dest.unlink(missing_ok=True)
        return None
    conn.execute("UPDATE assets SET thumb=? WHERE id=?", (name, asset_id))
    conn.commit()
    return dest


# ---------- 内部 ----------

def _pick(info: dict | None, *keys: str):
    if not info:
        return None
    for k in keys:
        if info.get(k) is not None:
            return info[k]
    return None


# ---------- 命令行（只为排查，不是主流程） ----------

def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description="素材库")
    ap.add_argument("--list", action="store_true", help="列出库里的素材")
    ap.add_argument("--missing", action="store_true", help="只列文件已不在的条目")
    ap.add_argument("--forget", type=int, metavar="ID", help="删掉某条记录（含缩略图）")
    args = ap.parse_args()

    conn = connect()
    if args.forget:
        forget(conn, args.forget)
        print(f"已删除 id={args.forget}")
        return

    items = list_assets(conn, limit=500)
    if args.missing:
        items = [i for i in items if not i["exists"]]
    for i in items:
        flag = "" if i["exists"] else "  [找不到]"
        dur = f"{i['dur']:.1f}s" if i.get("dur") else "?"
        print(f"{i['id']:>3}  {dur:>7}  {i['use_count']}次  {i['name']}{flag}")
    s = stats(conn)
    print(f"\n共 {s['count']} 条（视频 {s['video']} / 音频 {s['audio']}），"
          f"合计 {s['total_seconds']}s，失效 {s['missing']} 条")


if __name__ == "__main__":
    main()
