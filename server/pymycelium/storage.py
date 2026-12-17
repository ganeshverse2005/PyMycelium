"""Persistent, content-addressed cache backed by SQLite (WAL mode).

Layers
------
* ``blobs``    sha256(source) -> zlib(source)          dedups identical files across repos/commits
* ``facts``    (sha256, extractor_version) -> facts    per-file AST facts; path-independent, so reusable
* ``projects`` project metadata + manifest of every entry (py and non-py) for the tree view
* ``graphs``   (project, linker_version) -> linked graph as compressed JSON (never pickle)
* ``refs``     GitHub "owner/repo@branch" -> commit sha, with TTL

Connections are thread-local; SQLite in WAL mode allows concurrent readers with one writer.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import zlib
from typing import Iterable, Iterator

from .config import settings

_DB_PATH = settings.data_dir / "cache.sqlite3"
_local = threading.local()
_write_lock = threading.Lock()

_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
CREATE TABLE IF NOT EXISTS blobs   (hash TEXT PRIMARY KEY, data BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS facts   (hash TEXT NOT NULL, ver INTEGER NOT NULL, data BLOB NOT NULL,
                                    PRIMARY KEY (hash, ver));
CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY, kind TEXT, label TEXT, source TEXT,
                                    root TEXT, created REAL, stats TEXT);
CREATE TABLE IF NOT EXISTS entries (project_id TEXT NOT NULL, path TEXT NOT NULL, size INTEGER,
                                    hash TEXT, is_py INTEGER, PRIMARY KEY (project_id, path))
                                    WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS graphs  (project_id TEXT NOT NULL, ver INTEGER NOT NULL, data BLOB NOT NULL,
                                    PRIMARY KEY (project_id, ver));
CREATE TABLE IF NOT EXISTS refs    (key TEXT PRIMARY KEY, sha TEXT NOT NULL, ts REAL NOT NULL);
"""


def _conn() -> sqlite3.Connection:
    c = getattr(_local, "conn", None)
    if c is None:
        c = sqlite3.connect(_DB_PATH, check_same_thread=False, timeout=60)
        c.executescript(_SCHEMA)
        _local.conn = c
    return c


def _chunks(seq: list, n: int = 500) -> Iterator[list]:
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


# ---------------------------------------------------------------- blobs
def has_blobs(hashes: list[str]) -> set[str]:
    found: set[str] = set()
    c = _conn()
    for part in _chunks(hashes):
        q = f"SELECT hash FROM blobs WHERE hash IN ({','.join('?' * len(part))})"
        found.update(r[0] for r in c.execute(q, part))
    return found


def put_blobs(items: Iterable[tuple[str, bytes]]) -> None:
    rows = [(h, zlib.compress(b, 6)) for h, b in items]
    if not rows:
        return
    with _write_lock:
        c = _conn()
        c.executemany("INSERT OR IGNORE INTO blobs VALUES (?, ?)", rows)
        c.commit()


def get_blob(h: str) -> bytes | None:
    r = _conn().execute("SELECT data FROM blobs WHERE hash=?", (h,)).fetchone()
    return zlib.decompress(r[0]) if r else None


def get_blobs(hashes: list[str]) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    c = _conn()
    for part in _chunks(hashes):
        q = f"SELECT hash, data FROM blobs WHERE hash IN ({','.join('?' * len(part))})"
        for h, d in c.execute(q, part):
            out[h] = zlib.decompress(d)
    return out


# ---------------------------------------------------------------- facts
def get_facts(hashes: list[str], ver: int) -> dict[str, dict]:
    out: dict[str, dict] = {}
    c = _conn()
    for part in _chunks(hashes):
        q = f"SELECT hash, data FROM facts WHERE ver=? AND hash IN ({','.join('?' * len(part))})"
        for h, d in c.execute(q, [ver, *part]):
            out[h] = json.loads(zlib.decompress(d))
    return out


def put_facts(items: Iterable[tuple[str, bytes]], ver: int) -> None:
    """items: (hash, zlib-compressed JSON) — workers compress so the parent stays cheap."""
    rows = [(h, ver, d) for h, d in items]
    if not rows:
        return
    with _write_lock:
        c = _conn()
        c.executemany("INSERT OR REPLACE INTO facts VALUES (?, ?, ?)", rows)
        c.commit()


# ---------------------------------------------------------------- projects
def project_exists(pid: str) -> bool:
    return _conn().execute("SELECT 1 FROM projects WHERE id=?", (pid,)).fetchone() is not None


def save_project(pid: str, kind: str, label: str, source: dict, root: str,
                 entries: list[tuple[str, int, str | None, bool]], stats: dict) -> None:
    with _write_lock:
        c = _conn()
        c.execute("DELETE FROM entries WHERE project_id=?", (pid,))
        c.executemany("INSERT INTO entries VALUES (?, ?, ?, ?, ?)",
                      [(pid, p, s, h, int(py)) for p, s, h, py in entries])
        c.execute("INSERT OR REPLACE INTO projects VALUES (?, ?, ?, ?, ?, ?, ?)",
                  (pid, kind, label, json.dumps(source), root, time.time(), json.dumps(stats)))
        c.commit()


def load_project(pid: str) -> dict | None:
    r = _conn().execute("SELECT id, kind, label, source, root, created, stats FROM projects WHERE id=?",
                        (pid,)).fetchone()
    if not r:
        return None
    return {"id": r[0], "kind": r[1], "label": r[2], "source": json.loads(r[3]), "root": r[4],
            "created": r[5], "stats": json.loads(r[6] or "{}")}


def list_projects(limit: int = 30) -> list[dict]:
    rows = _conn().execute("SELECT id, kind, label, created, stats FROM projects "
                           "ORDER BY created DESC LIMIT ?", (limit,)).fetchall()
    return [{"id": r[0], "kind": r[1], "label": r[2], "created": r[3], "stats": json.loads(r[4] or "{}")}
            for r in rows]


def load_entries(pid: str) -> list[tuple[str, int, str | None, bool]]:
    return [(p, s, h, bool(py)) for p, s, h, py in
            _conn().execute("SELECT path, size, hash, is_py FROM entries WHERE project_id=?", (pid,))]


# ---------------------------------------------------------------- linked graphs
def save_graph(pid: str, ver: int, obj) -> None:
    from .analysis.model import graph_to_bytes
    data = zlib.compress(graph_to_bytes(obj), 3)
    with _write_lock:
        c = _conn()
        c.execute("INSERT OR REPLACE INTO graphs VALUES (?, ?, ?)", (pid, ver, data))
        c.commit()


def load_graph(pid: str, ver: int):
    r = _conn().execute("SELECT data FROM graphs WHERE project_id=? AND ver=?", (pid, ver)).fetchone()
    if not r:
        return None
    from .analysis.model import graph_from_bytes
    try:
        return graph_from_bytes(zlib.decompress(r[0]))
    except Exception:          # older format, corrupt or tampered row: rebuild from cached facts
        return None


# ---------------------------------------------------------------- github refs
def get_ref(key: str, ttl: int) -> str | None:
    r = _conn().execute("SELECT sha, ts FROM refs WHERE key=?", (key,)).fetchone()
    if r and time.time() - r[1] < ttl:
        return r[0]
    return None


def put_ref(key: str, sha: str) -> None:
    with _write_lock:
        c = _conn()
        c.execute("INSERT OR REPLACE INTO refs VALUES (?, ?, ?)", (key, sha, time.time()))
        c.commit()


# ---------------------------------------------------------------- housekeeping
def _drop_orphans(c: sqlite3.Connection) -> None:
    """Remove source blobs / facts no remaining project refers to."""
    c.execute("CREATE TEMP TABLE IF NOT EXISTS live(hash TEXT PRIMARY KEY)")
    c.execute("DELETE FROM live")
    c.execute("INSERT OR IGNORE INTO live SELECT hash FROM entries WHERE hash IS NOT NULL")
    c.execute("DELETE FROM blobs WHERE hash NOT IN (SELECT hash FROM live)")
    c.execute("DELETE FROM facts WHERE hash NOT IN (SELECT hash FROM live)")
    c.execute("DROP TABLE live")


def prune(max_projects: int) -> int:
    """Keep the `max_projects` most recently analysed projects; returns how many were removed."""
    with _write_lock:
        c = _conn()
        old = [r[0] for r in c.execute("SELECT id FROM projects ORDER BY created DESC LIMIT -1 OFFSET ?",
                                       (max_projects,))]
        if not old:
            return 0
        for pid in old:
            for t in ("entries", "graphs"):
                c.execute(f"DELETE FROM {t} WHERE project_id=?", (pid,))
            c.execute("DELETE FROM projects WHERE id=?", (pid,))
        _drop_orphans(c)
        c.commit()
        return len(old)


def clear_all() -> None:
    with _write_lock:
        c = _conn()
        for t in ("entries", "graphs", "projects", "blobs", "facts", "refs"):
            c.execute(f"DELETE FROM {t}")
        c.commit()
        c.execute("VACUUM")


def db_size() -> int:
    total = 0
    for suffix in ("", "-wal"):
        f = _DB_PATH.with_name(_DB_PATH.name + suffix)
        if f.exists():
            total += f.stat().st_size
    return total
