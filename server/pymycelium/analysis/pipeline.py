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
from concurrent.futures import ProcessPoolExecutor, as_completed
from threading import Lock
from typing import Callable

from .. import storage
from ..config import settings
from .extractor import EXTRACTOR_VERSION, extract_batch
from .linker import Linker
from .model import LINKER_VERSION, ProjectGraph

Progress = Callable[[str, int, int], None]
_pool: ProcessPoolExecutor | None = None
_pool_lock = Lock()
_INLINE_THRESHOLD = 40


def _get_pool() -> ProcessPoolExecutor:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ProcessPoolExecutor(max_workers=settings.workers)
        return _pool


def shutdown_pool() -> None:
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.shutdown(cancel_futures=True)
            _pool = None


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
                b = next(it, None)
                if b is None:
                    return False
                fut = pool.submit(extract_batch, list(storage.get_blobs(b).items()))
                in_flight[fut] = len(b)
                return True

            for _ in range(window):
                if not submit_next():
                    break
            while in_flight:
                for fut in as_completed(list(in_flight)):
                    n = in_flight.pop(fut)
                    res = fut.result()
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
