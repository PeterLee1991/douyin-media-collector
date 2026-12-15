# -*- coding: utf-8 -*-
"""SQLite 本地库：博主、作品、文件。"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .config import DB_FILE
from .models import Author, Aweme

_LOCK = threading.RLock()
_conn: Optional[sqlite3.Connection] = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS authors (
    sec_uid      TEXT PRIMARY KEY,
    nickname     TEXT,
    unique_id    TEXT,
    avatar       TEXT,
    signature    TEXT,
    follower_count INTEGER DEFAULT 0,
    aweme_count  INTEGER DEFAULT 0,
    follow_rank  INTEGER DEFAULT 0,
    source       TEXT DEFAULT 'manual',
    monitor      INTEGER DEFAULT 0,
    added_at     INTEGER DEFAULT 0,
    last_sync    INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS awemes (
    aweme_id    TEXT PRIMARY KEY,
    sec_uid     TEXT,
    desc        TEXT,
    create_time INTEGER DEFAULT 0,
    kind        TEXT,
    cover       TEXT,
    duration    INTEGER DEFAULT 0,
    n_media     INTEGER DEFAULT 0,
    digg        INTEGER DEFAULT 0,
    comment     INTEGER DEFAULT 0,
    collect     INTEGER DEFAULT 0,
    share       INTEGER DEFAULT 0,
    status      TEXT DEFAULT 'pending',
    dir         TEXT DEFAULT '',
    added_at    INTEGER DEFAULT 0,
    payload     TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS files (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    aweme_id   TEXT,
    sec_uid    TEXT,
    kind       TEXT,
    idx        INTEGER DEFAULT 0,
    path       TEXT,
    size       INTEGER DEFAULT 0,
    url        TEXT,
    status     TEXT DEFAULT 'ok',
    created_at INTEGER DEFAULT 0,
    UNIQUE(aweme_id, idx, kind)
);
CREATE TABLE IF NOT EXISTS fav_items (
    aweme_id    TEXT,
    source      TEXT,
    sec_uid     TEXT,
    author_name TEXT,
    avatar      TEXT,
    desc        TEXT,
    cover       TEXT,
    kind        TEXT,
    create_time INTEGER DEFAULT 0,
    duration    INTEGER DEFAULT 0,
    n_media     INTEGER DEFAULT 0,
    digg        INTEGER DEFAULT 0,
    status      TEXT DEFAULT 'new',
    payload     TEXT DEFAULT '',
    added_at    INTEGER DEFAULT 0,
    PRIMARY KEY(aweme_id, source)
);
CREATE INDEX IF NOT EXISTS idx_awemes_sec ON awemes(sec_uid);
CREATE INDEX IF NOT EXISTS idx_files_aweme ON files(aweme_id);
CREATE INDEX IF NOT EXISTS idx_fav_source ON fav_items(source, create_time DESC);
-- 首屏与统计用的索引：没有它们时 recent_awemes 要全表扫上百万行
CREATE INDEX IF NOT EXISTS idx_awemes_added ON awemes(added_at DESC);
CREATE INDEX IF NOT EXISTS idx_awemes_status ON awemes(status, create_time DESC);
CREATE INDEX IF NOT EXISTS idx_awemes_ct ON awemes(create_time DESC);
CREATE INDEX IF NOT EXISTS idx_files_status ON files(status);
"""


def _payload_of(a: Aweme) -> str:
    return json.dumps([{
        "i": m.index, "k": m.kind, "u": m.urls, "w": m.width, "h": m.height,
        "s": m.size, "br": m.bitrate, "gear": m.gear, "codec": m.codec,
    } for m in a.medias], ensure_ascii=False)


def init(path: Path = None) -> None:
    global _conn
    with _LOCK:
        if _conn is not None:
            return
        p = Path(path or DB_FILE)
        p.parent.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(str(p), check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.executescript(SCHEMA)
        _ensure_columns(_conn)
        _conn.commit()


def _ensure_columns(conn: sqlite3.Connection) -> None:
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(awemes)").fetchall()}
        if "payload" not in cols:
            conn.execute("ALTER TABLE awemes ADD COLUMN payload TEXT DEFAULT ''")
        cols = {r[1] for r in conn.execute("PRAGMA table_info(files)").fetchall()}
        if "created_at" not in cols:
            conn.execute("ALTER TABLE files ADD COLUMN created_at INTEGER DEFAULT 0")
        cols = {r[1] for r in conn.execute("PRAGMA table_info(authors)").fetchall()}
        if "follow_rank" not in cols:
            conn.execute("ALTER TABLE authors ADD COLUMN follow_rank INTEGER DEFAULT 0")
    except Exception:
        pass


def _c() -> sqlite3.Connection:
    if _conn is None:
        init()
    return _conn  # type: ignore[return-value]


def upsert_author(a: Author) -> None:
    with _LOCK:
        c = _c()
        now = int(time.time())
        c.execute("""
            INSERT INTO authors(sec_uid,nickname,unique_id,avatar,signature,follower_count,aweme_count,source,monitor,added_at,last_sync,follow_rank)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(sec_uid) DO UPDATE SET
                nickname=COALESCE(NULLIF(excluded.nickname,''), authors.nickname),
                unique_id=COALESCE(NULLIF(excluded.unique_id,''), authors.unique_id),
                avatar=COALESCE(NULLIF(excluded.avatar,''), authors.avatar),
                signature=COALESCE(NULLIF(excluded.signature,''), authors.signature),
                follower_count=MAX(excluded.follower_count, authors.follower_count),
                aweme_count=MAX(excluded.aweme_count, authors.aweme_count),
                follow_rank=CASE WHEN excluded.follow_rank > 0
                                 THEN excluded.follow_rank ELSE authors.follow_rank END
        """, (a.sec_uid, a.nickname, a.unique_id, a.avatar, a.signature,
              a.follower_count, a.aweme_count, a.source, 1 if a.monitor else 0, now,
              a.last_sync or 0, int(getattr(a, "follow_rank", 0) or 0)))
        c.commit()

def prune_following(keep_uids) -> int:
    """删除 source='following' 但本次关注列表里已不存在的博主（取关 / 早前误抓）。"""
    keep = {str(u) for u in (keep_uids or []) if u}
    if not keep:
        return 0
    removed = 0
    with _LOCK:
        c = _c()
        rows = c.execute("SELECT sec_uid FROM authors WHERE source='following'").fetchall()
        dead = [r["sec_uid"] for r in rows if r["sec_uid"] not in keep]
        CHUNK = 400
        for i in range(0, len(dead), CHUNK):
            part = dead[i:i + CHUNK]
            ph = ",".join("?" * len(part))
            c.execute("DELETE FROM authors WHERE sec_uid IN (%s)" % ph, tuple(part))
        c.commit()
        removed = len(dead)
    return removed


def set_monitor(sec_uid: str, on: bool) -> None:
    with _LOCK:
        c = _c()
        c.execute("UPDATE authors SET monitor=? WHERE sec_uid=?", (1 if on else 0, sec_uid))
        c.commit()


def touch_sync(sec_uid: str, ts: int = None) -> None:
    with _LOCK:
        c = _c()
        c.execute("UPDATE authors SET last_sync=? WHERE sec_uid=?", (ts or int(time.time()), sec_uid))
        c.commit()


def delete_author(sec_uid: str) -> None:
    with _LOCK:
        c = _c()
        c.execute("DELETE FROM authors WHERE sec_uid=?", (sec_uid,))
        c.commit()


def list_authors() -> List[Dict[str, Any]]:
    with _LOCK:
        rows = _c().execute(
            "SELECT * FROM authors ORDER BY "
            "CASE WHEN follow_rank > 0 THEN 0 ELSE 1 END, follow_rank ASC, added_at ASC"
        ).fetchall()
        return [dict(r) for r in rows]


def get_author(sec_uid: str) -> Optional[Dict[str, Any]]:
    with _LOCK:
        r = _c().execute("SELECT * FROM authors WHERE sec_uid=?", (sec_uid,)).fetchone()
        return dict(r) if r else None


def has_aweme(aweme_id: str) -> bool:
    with _LOCK:
        r = _c().execute("SELECT 1 FROM awemes WHERE aweme_id=?", (aweme_id,)).fetchone()
        return r is not None


def existing_ids(sec_uid: str = None) -> set:
    with _LOCK:
        if sec_uid:
            rows = _c().execute("SELECT aweme_id FROM awemes WHERE sec_uid=?", (sec_uid,)).fetchall()
        else:
            rows = _c().execute("SELECT aweme_id FROM awemes").fetchall()
        return {r[0] for r in rows}


def upsert_aweme(a: Aweme, status: str = "pending", directory: str = "") -> bool:
    """返回 True 表示新增。"""
    with _LOCK:
        c = _c()
        cur = c.execute("SELECT 1 FROM awemes WHERE aweme_id=?", (a.aweme_id,)).fetchone()
        is_new = cur is None
        st = a.statistics or {}
        payload = _payload_of(a)
        c.execute("""
            INSERT INTO awemes(aweme_id,sec_uid,desc,create_time,kind,cover,duration,n_media,digg,comment,collect,share,status,dir,added_at,payload)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(aweme_id) DO UPDATE SET
                desc=excluded.desc, cover=excluded.cover, n_media=excluded.n_media,
                digg=excluded.digg, comment=excluded.comment, collect=excluded.collect,
                share=excluded.share, dir=COALESCE(NULLIF(excluded.dir,''), awemes.dir),
                payload=excluded.payload
        """, (a.aweme_id, a.sec_uid, a.desc, a.create_time, a.kind, a.cover, a.duration,
              a.n_media, st.get("digg_count") or 0, st.get("comment_count") or 0,
              st.get("collect_count") or 0, st.get("share_count") or 0, status,
              directory, int(time.time()), payload))
        c.commit()
        return is_new


def set_aweme_status(aweme_id: str, status: str, directory: str = None) -> None:
    with _LOCK:
        c = _c()
        if directory is None:
            c.execute("UPDATE awemes SET status=? WHERE aweme_id=?", (status, aweme_id))
        else:
            c.execute("UPDATE awemes SET status=?, dir=? WHERE aweme_id=?", (status, directory, aweme_id))
        c.commit()


def record_file(aweme_id: str, sec_uid: str, kind: str, idx: int, path: str,
                size: int = 0, url: str = "", status: str = "ok") -> None:
    with _LOCK:
        c = _c()
        c.execute("""
            INSERT INTO files(aweme_id,sec_uid,kind,idx,path,size,url,status,created_at)
            VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(aweme_id,idx,kind) DO UPDATE SET
                path=excluded.path, size=excluded.size, url=excluded.url,
                status=excluded.status, created_at=excluded.created_at
        """, (aweme_id, sec_uid, kind, idx, path, size, url, status, int(time.time())))
        c.commit()


def file_exists(aweme_id: str, idx: int, kind: str) -> bool:
    with _LOCK:
        r = _c().execute("SELECT 1 FROM files WHERE aweme_id=? AND idx=? AND kind=? AND status='ok'",
                         (aweme_id, idx, kind)).fetchone()
        return r is not None


def stats() -> Dict[str, int]:
    with _LOCK:
        c = _c()
        return {
            "authors": c.execute("SELECT COUNT(*) FROM authors").fetchone()[0],
            "awemes": c.execute("SELECT COUNT(*) FROM awemes").fetchone()[0],
            "files": c.execute("SELECT COUNT(*) FROM files WHERE status='ok'").fetchone()[0],
            "pending": c.execute("SELECT COUNT(*) FROM awemes WHERE status IN ('pending','partial')").fetchone()[0],
        }


def pending_awemes(limit: int = 500) -> List[Dict[str, Any]]:
    with _LOCK:
        rows = _c().execute(
            "SELECT * FROM awemes WHERE status IN ('pending','partial','failed') "
            "AND payload IS NOT NULL AND payload != '' ORDER BY create_time DESC LIMIT ?",
            (limit,)).fetchall()
        return [dict(r) for r in rows]


def rebuild_aweme(row: Dict[str, Any]) -> Optional[Aweme]:
    from .models import Media
    try:
        payload = json.loads(row.get("payload") or "[]")
    except Exception:
        return None
    if not payload:
        return None
    medias = [Media(index=int(p.get("i") or 0), kind=str(p.get("k") or "video"),
                    urls=[str(u) for u in (p.get("u") or [])],
                    width=int(p.get("w") or 0), height=int(p.get("h") or 0),
                    size=int(p.get("s") or 0), bitrate=int(p.get("br") or 0),
                    gear=str(p.get("gear") or ""), codec=str(p.get("codec") or ""))
              for p in payload]
    aw = Aweme(aweme_id=row["aweme_id"], sec_uid=row.get("sec_uid") or "",
               desc=row.get("desc") or "", create_time=int(row.get("create_time") or 0),
               kind=row.get("kind") or "video", cover=row.get("cover") or "",
               duration=int(row.get("duration") or 0), medias=medias)
    return aw


def iter_files_for_repair() -> List[Dict[str, Any]]:
    """整理目录用：已下载文件 + 作品时间/类型 + 博主昵称。"""
    sql = ("SELECT f.id AS fid, f.aweme_id, f.sec_uid, f.kind, f.idx, f.path, f.size, "
           "       w.create_time, w.kind AS aweme_kind, a.nickname, a.unique_id "
           "FROM files f "
           "LEFT JOIN awemes w ON w.aweme_id = f.aweme_id "
           "LEFT JOIN authors a ON a.sec_uid = w.sec_uid "
           "WHERE f.status = 'ok' ORDER BY w.create_time DESC")
    with _LOCK:
        rows = _c().execute(sql).fetchall()
        return [dict(r) for r in rows]


def aweme_dirs() -> Dict[str, str]:
    """{aweme_id: 当前记录的目录}，整理目录时用来找旧位置。"""
    with _LOCK:
        rows = _c().execute("SELECT aweme_id, dir FROM awemes WHERE dir IS NOT NULL AND dir != ''").fetchall()
        return {r["aweme_id"]: r["dir"] for r in rows}


def update_file_paths(updates: List[tuple]) -> int:
    """批量更新 files.path：[(path, fid), ...]，返回受影响行数。"""
    if not updates:
        return 0
    with _LOCK:
        c = _c()
        c.executemany("UPDATE files SET path=? WHERE id=?", updates)
        c.commit()
    return len(updates)


def set_aweme_dirs(pairs: List[tuple]) -> int:
    """批量更新 awemes.dir：[(dir, aweme_id), ...]。"""
    if not pairs:
        return 0
    with _LOCK:
        c = _c()
        c.executemany("UPDATE awemes SET dir=? WHERE aweme_id=?", pairs)
        c.commit()
    return len(pairs)


def recent_awemes(sec_uid: str = None, limit: int = 50) -> List[Dict[str, Any]]:
    with _LOCK:
        if sec_uid:
            rows = _c().execute("SELECT * FROM awemes WHERE sec_uid=? ORDER BY create_time DESC LIMIT ?",
                                (sec_uid, limit)).fetchall()
        else:
            rows = _c().execute("SELECT * FROM awemes ORDER BY added_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


def list_awemes(sec_uid: str, limit: int = 0) -> List[Dict[str, Any]]:
    """某个博主的作品，按发布时间倒序；limit<=0 表示不限。

    payload（播放地址等原始 JSON）可能是几 KB 一条，列表页几万条会很占内存，
    这里只返回 has_payload 标记；真要下载时再用 get_aweme 取完整 payload。
    """
    cols = ("aweme_id, sec_uid, desc, create_time, kind, cover, duration, n_media, "
            "digg, comment, collect, share, status, dir, added_at, "
            "(payload IS NOT NULL AND payload != '') AS has_payload")
    with _LOCK:
        if limit and limit > 0:
            rows = _c().execute(
                "SELECT " + cols + " FROM awemes WHERE sec_uid=? "
                "ORDER BY create_time DESC LIMIT ?",
                (sec_uid, limit)).fetchall()
        else:
            rows = _c().execute(
                "SELECT " + cols + " FROM awemes WHERE sec_uid=? "
                "ORDER BY create_time DESC",
                (sec_uid,)).fetchall()
        return [dict(r) for r in rows]


def count_awemes(sec_uid: str) -> int:
    with _LOCK:
        return int(_c().execute("SELECT COUNT(*) FROM awemes WHERE sec_uid=?",
                                (sec_uid,)).fetchone()[0])


def get_aweme(aweme_id: str) -> Optional[Dict[str, Any]]:
    if not aweme_id:
        return None
    with _LOCK:
        row = _c().execute("SELECT * FROM awemes WHERE aweme_id=?", (aweme_id,)).fetchone()
        return dict(row) if row else None


def file_counts(sec_uid: str) -> Dict[str, int]:
    """{aweme_id: 已下载文件数}，作品列表显示「部分 3/11」用。"""
    with _LOCK:
        rows = _c().execute(
            "SELECT aweme_id, COUNT(*) AS n FROM files WHERE sec_uid=? AND status='ok' "
            "GROUP BY aweme_id", (sec_uid,)).fetchall()
        return {r["aweme_id"]: int(r["n"] or 0) for r in rows}

# ------------------------------------------------------------------ 喜欢 / 收藏
def upsert_fav(a: Aweme, source: str, author: Author = None) -> bool:
    """写入一条喜欢 / 收藏条目，返回 True 表示新增。"""
    if not a.aweme_id:
        return False
    st = a.statistics or {}
    with _LOCK:
        c = _c()
        cur = c.execute("SELECT 1 FROM fav_items WHERE aweme_id=? AND source=?",
                        (a.aweme_id, source)).fetchone()
        is_new = cur is None
        c.execute("""
            INSERT INTO fav_items(aweme_id,source,sec_uid,author_name,avatar,desc,cover,kind,
                                  create_time,duration,n_media,digg,status,payload,added_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(aweme_id, source) DO UPDATE SET
                sec_uid=excluded.sec_uid, author_name=excluded.author_name,
                avatar=excluded.avatar, desc=excluded.desc, cover=excluded.cover,
                kind=excluded.kind, create_time=excluded.create_time,
                duration=excluded.duration, n_media=excluded.n_media,
                digg=excluded.digg, payload=excluded.payload
        """, (a.aweme_id, source, a.sec_uid,
              (author.nickname if author else "") or "",
              (author.avatar if author else "") or "",
              a.desc, a.cover, a.kind, a.create_time, a.duration,
              len(a.medias), st.get("digg_count") or 0, "new",
              _payload_of(a), int(time.time())))
        c.commit()
        return is_new


def list_fav(source: str, limit: int = 0) -> List[Dict[str, Any]]:
    sql = "SELECT * FROM fav_items WHERE source=? ORDER BY create_time DESC"
    args: List[Any] = [source]
    if limit:
        sql += " LIMIT ?"
        args.append(int(limit))
    with _LOCK:
        return [dict(r) for r in _c().execute(sql, args).fetchall()]


def fav_counts() -> Dict[str, int]:
    out = {"liked": 0, "collected": 0}
    with _LOCK:
        for s, n in _c().execute("SELECT source, COUNT(*) FROM fav_items GROUP BY source").fetchall():
            out[str(s)] = int(n)
    return out


def fav_source_map() -> Dict[str, str]:
    """aweme_id -> 来源（liked / collected）。同时属于两者时「喜欢」优先。"""
    out: Dict[str, str] = {}
    sql = ("SELECT aweme_id, source FROM fav_items "
           "ORDER BY CASE WHEN source='liked' THEN 0 ELSE 1 END")
    with _LOCK:
        for aid, src in _c().execute(sql).fetchall():
            key = str(aid or "")
            if key and key not in out:
                out[key] = str(src or "")
    return out


def fav_author_map() -> Dict[str, str]:
    """aweme_id -> 收藏里记录的作者昵称（喜欢优先）。"""
    out: Dict[str, str] = {}
    sql = ("SELECT aweme_id, author_name FROM fav_items "
           "ORDER BY CASE WHEN source='liked' THEN 0 ELSE 1 END")
    with _LOCK:
        for aid, name in _c().execute(sql).fetchall():
            key = str(aid or "")
            if key and key not in out and name:
                out[key] = str(name)
    return out


def set_fav_status(source: str, ids: List[str], status: str) -> int:
    ids = [str(i) for i in (ids or []) if i]
    if not ids:
        return 0
    n = 0
    with _LOCK:
        c = _c()
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            q = ",".join("?" * len(chunk))
            cur = c.execute("UPDATE fav_items SET status=? WHERE source=? AND aweme_id IN (%s)" % q,
                            [status, source] + chunk)
            n += cur.rowcount
        c.commit()
    return n


def fav_of(aweme_id: str) -> List[str]:
    with _LOCK:
        rows = _c().execute("SELECT source FROM fav_items WHERE aweme_id=?", (str(aweme_id),)).fetchall()
        return [str(r[0]) for r in rows]


def clear_fav(source: str) -> int:
    with _LOCK:
        c = _c()
        cur = c.execute("DELETE FROM fav_items WHERE source=?", (source,))
        c.commit()
        return cur.rowcount


def del_fav(source: str, ids: List[str]) -> int:
    ids = [str(i) for i in (ids or []) if i]
    if not ids:
        return 0
    n = 0
    with _LOCK:
        c = _c()
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            q = ",".join("?" * len(chunk))
            cur = c.execute("DELETE FROM fav_items WHERE source=? AND aweme_id IN (%s)" % q,
                            [source] + chunk)
            n += cur.rowcount
        c.commit()
    return n


def files_of(aweme_id: str) -> List[str]:
    with _LOCK:
        rows = _c().execute("SELECT path FROM files WHERE aweme_id=? AND status='ok' ORDER BY idx",
                            (str(aweme_id),)).fetchall()
    return [str(r[0]) for r in rows if r and r[0]]


def fav_item(aweme_id: str, source: str) -> Optional[Dict[str, Any]]:
    with _LOCK:
        r = _c().execute("SELECT * FROM fav_items WHERE aweme_id=? AND source=?",
                         (str(aweme_id), source)).fetchone()
        return dict(r) if r else None


def fav_author(row: Dict[str, Any]) -> Author:
    return Author(sec_uid=str(row.get("sec_uid") or ""),
                  nickname=str(row.get("author_name") or ""),
                  avatar=str(row.get("avatar") or ""), source="fav")


def rebuild_fav(row: Dict[str, Any]) -> Optional[Aweme]:
    from .models import Media
    try:
        payload = json.loads(row.get("payload") or "[]")
    except Exception:
        return None
    if not payload:
        return None
    medias = [Media(index=int(p.get("i") or 0), kind=str(p.get("k") or "video"),
                    urls=[str(u) for u in (p.get("u") or [])],
                    width=int(p.get("w") or 0), height=int(p.get("h") or 0),
                    size=int(p.get("s") or 0), bitrate=int(p.get("br") or 0),
                    gear=str(p.get("gear") or ""), codec=str(p.get("codec") or ""))
              for p in payload]
    return Aweme(aweme_id=str(row["aweme_id"]), sec_uid=str(row.get("sec_uid") or ""),
                 desc=str(row.get("desc") or ""), create_time=int(row.get("create_time") or 0),
                 kind=str(row.get("kind") or "video"), cover=str(row.get("cover") or ""),
                 duration=int(row.get("duration") or 0), medias=medias)

