"""Local sources: folder upload (browser directory picker), .zip upload, pasted code."""
from __future__ import annotations

import os
import zipfile

from ..config import settings
from .common import SKIP_DIRS, BlobWriter, Entry, clean_path, is_python, strip_common_root


def from_files(files: list[tuple[str, bytes]], manifest: list[tuple[str, int]]) -> list[Entry]:
    """`files`: python sources actually uploaded; `manifest`: every path in the folder (for the tree).

    The browser sends the full listing but only .py bodies, so a 2 GB folder full of data
    files uploads in seconds.
    """
    writer = BlobWriter()
    by_path: dict[str, Entry] = {}
    for raw, size in manifest:
        p = clean_path(raw)
        if p:
            by_path[p] = (p, int(size or 0), None, is_python(p))
    for raw, data in files:
        p = clean_path(raw)
        if not p:
            continue
        py = is_python(p)
        h = writer.add(data) if py and len(data) <= settings.max_py_file_bytes else None
        by_path[p] = (p, len(data), h, py)
    writer.flush()
    return strip_common_root(list(by_path.values()))


def from_zip(path: str) -> list[Entry]:
    writer = BlobWriter()
    entries: list[Entry] = []
    with zipfile.ZipFile(path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            p = clean_path(info.filename)
            if p is None or p.startswith("__MACOSX/"):
                continue
            py = is_python(p)
            h = None
            if py and info.file_size <= settings.max_py_file_bytes:
                h = writer.add(zf.read(info))
            entries.append((p, info.file_size, h, py))
            if len(entries) >= settings.max_entries:
                break
    writer.flush()
    return strip_common_root(entries)


def from_paste(code: str, filename: str = "snippet.py") -> list[Entry]:
    name = clean_path(filename or "snippet.py") or "snippet.py"
    if not name.endswith(".py"):
        name += ".py"
    data = code.encode("utf-8")
    writer = BlobWriter()
    h = writer.add(data)
    writer.flush()
    return [(name, len(data), h, True)]


# abs path -> (mtime_ns, size, sha256). Unchanged files are not even re-read on refresh.
_stat_memo: dict[str, tuple[int, int, str]] = {}


def from_directory(root: str, progress=lambda *a: None) -> list[Entry]:
    """Walk a folder on this machine (used by the VS Code extension: no upload at all)."""
    root = os.path.abspath(root)
    writer = BlobWriter()
    entries: list[Entry] = []
    pending_memo: dict[str, tuple[int, int, str]] = {}
    stack = [root]
    while stack and len(entries) < settings.max_entries:
        d = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False):
                        if e.name.startswith(".") or e.name in SKIP_DIRS:
                            continue
                        stack.append(e.path)
                        continue
                    if not e.is_file(follow_symlinks=False):
                        continue
                    st = e.stat()
                except OSError:
                    continue
                rel = os.path.relpath(e.path, root).replace(os.sep, "/")
                py = is_python(rel)
                h = None
                if py and st.st_size <= settings.max_py_file_bytes:
                    memo = _stat_memo.get(e.path)
                    if memo and memo[0] == st.st_mtime_ns and memo[1] == st.st_size:
                        h = memo[2]
                    else:
                        try:
                            with open(e.path, "rb") as f:
                                h = writer.add(f.read())
                            pending_memo[e.path] = (st.st_mtime_ns, st.st_size, h)
                        except OSError:
                            h = None
                entries.append((rel, st.st_size, h, py))
                if len(entries) % 5000 == 0:
                    progress(f"scanning ({len(entries):,} files)", len(entries), 0)
    writer.flush()
    _stat_memo.update(pending_memo)          # only after blobs are safely stored
    return entries
