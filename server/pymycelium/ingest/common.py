"""Shared ingest helpers: path sanitising, hashing, batched blob writes."""
from __future__ import annotations

import hashlib
import posixpath

from .. import storage

Entry = tuple[str, int, str | None, bool]   # (path, size, sha256 | None, is_python)

# Directories that are never source code worth analysing; still listed, never parsed.
SKIP_DIRS = {".git", "__pycache__", ".mypy_cache", ".pytest_cache", ".tox", ".venv", "venv",
             "node_modules", ".eggs", "site-packages", ".ruff_cache", ".idea", ".vscode"}


def clean_path(p: str) -> str | None:
    p = p.replace("\\", "/").lstrip("/")
    norm = posixpath.normpath(p)
    if norm in (".", "") or norm.startswith("../") or norm == ".." or "\x00" in norm:
        return None
    return norm


def is_python(path: str) -> bool:
    if not path.endswith(".py"):
        return False
    return not any(part in SKIP_DIRS for part in path.split("/")[:-1])


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class BlobWriter:
    """Accumulates (hash, bytes) and writes in batches; skips blobs already stored."""

    def __init__(self, batch_bytes: int = 32_000_000):
        self.buf: dict[str, bytes] = {}
        self.size = 0
        self.limit = batch_bytes

    def add(self, data: bytes) -> str:
        h = sha(data)
        if h not in self.buf:
            self.buf[h] = data
            self.size += len(data)
            if self.size >= self.limit:
                self.flush()
        return h

    def flush(self) -> None:
        if not self.buf:
            return
        existing = storage.has_blobs(list(self.buf))
        storage.put_blobs((h, d) for h, d in self.buf.items() if h not in existing)
        self.buf.clear()
        self.size = 0


def strip_common_root(entries: list[Entry]) -> list[Entry]:
    """'repo-main/a/b.py' -> 'a/b.py' when every entry shares one top folder."""
    if not entries:
        return entries
    tops = {e[0].split("/", 1)[0] for e in entries}
    if len(tops) == 1 and all("/" in e[0] for e in entries):
        n = len(next(iter(tops))) + 1
        return [(p[n:], s, h, py) for p, s, h, py in entries]
    return entries


def content_id(prefix: str, entries: list[Entry]) -> str:
    h = hashlib.sha256()
    for p, s, d, py in sorted(entries):
        h.update(f"{p}\0{d or s}\n".encode())
    return f"{prefix}-{h.hexdigest()[:16]}"
