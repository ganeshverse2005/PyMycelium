"""Analysis pipeline: manifest -> (cached | parallel-parsed) facts -> linked graph -> stores.

    entries ──► dedupe hashes ──► facts cache lookup ──► misses ──► ProcessPool (batched)
                                         │                               │
                                         └───────────── facts ◄──────────┘
                                                          │
                                                       Linker ──► ProjectGraph ──► SQLite + RAM LRU

Batches stream from SQLite to workers, so peak memory is bounded by the batch size rather
than the repository size. Small jobs are parsed in-process to avoid pool start-up cost.
"""
from __future__ import annotations

import json
import zlib
import os
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeout
from concurrent.futures.process import BrokenProcessPool
from threading import Lock
from typing import Callable

from .. import storage
from ..config import settings
from ..lifetime import worker_init
from .extractor import EXTRACTOR_VERSION, extract_batch


def _failed(hashes: list[str], why: str) -> list[tuple[str, bytes]]:
    """Facts for files whose parser process died (e.g. pathologically nested code)."""
    facts = {"v": EXTRACTOR_VERSION, "loc": 0, "error": {"msg": why, "line": 0},
             "defs": [], "imports": [], "scopes": {}, "attrs": {}}
    blob = zlib.compress(json.dumps(facts).encode())
    return [(h, blob) for h in hashes]
from .linker import Linker
from .model import LINKER_VERSION, ProjectGraph

Progress = Callable[[str, int, int], None]
_pool: ProcessPoolExecutor | None = None
_pool_lock = Lock()
_INLINE_THRESHOLD = 40
_STALL_SECONDS = float(os.environ.get("PYVIZ_POOL_STALL_SECONDS", "60"))   # no batch finished in this long -> fall back


def _get_pool() -> ProcessPoolExecutor:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ProcessPoolExecutor(max_workers=settings.workers, initializer=worker_init)
        return _pool


def _reset_pool() -> None:
    global _pool
    with _pool_lock:
        if _pool is not None:
            for proc in list(getattr(_pool, "_processes", {}).values()):   # kill hung workers too
                try:
                    proc.terminate()
                except Exception:
                    pass
            _pool.shutdown(wait=False, cancel_futures=True)
            _pool = None


def shutdown_pool() -> None:
    _reset_pool()


def compute_facts(py: dict[str, str], progress: Progress) -> dict[str, dict]:
    """py: path -> content hash. Returns path -> facts."""
    hashes = sorted(set(py.values()))
    progress("checking analysis cache", 0, len(hashes))
    cached = storage.get_facts(hashes, EXTRACTOR_VERSION)
    missing = [h for h in hashes if h not in cached]
    progress(f"parsing {len(missing):,} files ({len(cached):,} cached)", 0, len(missing))

    if missing:
        batches = [missing[i:i + settings.parse_batch] for i in range(0, len(missing), settings.parse_batch)]
        done = 0
        if len(missing) <= _INLINE_THRESHOLD:
            for b in batches:
                res = extract_batch(list(storage.get_blobs(b).items()))
                storage.put_facts(res, EXTRACTOR_VERSION)
                for h, blob in res:
                    cached[h] = json.loads(zlib.decompress(blob))
                done += len(b)
                progress("parsing", done, len(missing))
        else:
            pool = _get_pool()
            in_flight = {}
            it = iter(batches)
            window = settings.workers * 3             # bounded queue -> bounded memory

            def submit_next() -> bool:
                nonlocal pool
                b = next(it, None)
                if b is None:
                    return False
                try:
                    fut = pool.submit(extract_batch, list(storage.get_blobs(b).items()))
                except BrokenProcessPool:
                    _reset_pool()
                    pool = _get_pool()
                    fut = pool.submit(extract_batch, list(storage.get_blobs(b).items()))
                in_flight[fut] = b
                return True

            for _ in range(window):
                if not submit_next():
                    break
            def inline_rest() -> None:
                """Worker processes aren't making progress (blocked by OS policy, antivirus, ...):
                finish the job in this process. Slower, but it always completes."""
                nonlocal done
                remaining = [b for b in in_flight.values()] + [b for b in it]
                in_flight.clear()
                _reset_pool()
                for b in remaining:
                    res = extract_batch(list(storage.get_blobs(b).items()))
                    storage.put_facts(res, EXTRACTOR_VERSION)
                    for h, blob in res:
                        cached[h] = json.loads(zlib.decompress(blob))
                    done += len(b)
                    progress("parsing (single process)", done, len(missing))

            while in_flight:
                try:
                    finished = next(as_completed(list(in_flight), timeout=_STALL_SECONDS))
                except FuturesTimeout:
                    inline_rest()
                    break
                for fut in (finished,):
                    batch = in_flight.pop(fut)
                    n = len(batch)
                    try:
                        res = fut.result()
                    except BrokenProcessPool:
                        # a worker crashed (C-level stack overflow etc.): don't lose the whole run
                        res = _failed(batch, "parser crashed on this file; it was skipped")
                        _reset_pool()
                        pool = _get_pool()
                    storage.put_facts(res, EXTRACTOR_VERSION)
                    for h, blob in res:
                        cached[h] = json.loads(zlib.decompress(blob))
                    done += n
                    progress("parsing", done, len(missing))
                    submit_next()
                    break
    return {p: cached[h] for p, h in py.items() if h in cached}


def analyze(pid: str, kind: str, label: str, source: dict, root: str,
            entries: list[tuple[str, int, str | None, bool]], progress: Progress) -> ProjectGraph:
    py = {p: h for p, s, h, is_py in entries if is_py and h}
    facts = compute_facts(py, progress)
    graph = Linker(pid, facts, progress).link()
    stats = dict(graph.stats, files_total=len(entries),
                 skipped_py=sum(1 for p, s, h, is_py in entries if is_py and not h))
    graph.stats = stats
    progress("saving", 0, 1)
    storage.save_project(pid, kind, label, source, root, entries, stats)
    storage.save_graph(pid, LINKER_VERSION, graph)
    storage.prune(settings.max_projects)          # bounded cache: oldest projects go first
    progress("saving", 1, 1)
    return graph
