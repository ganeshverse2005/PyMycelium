"""Background jobs with progress streaming, single-flight dedup, and the project registry.

* JobManager  runs ingest+analysis off the event loop; identical requests share one job
              (single-flight), so ten tabs opening the same repo cost one analysis.
* Registry    LRU of ProjectView objects in RAM -> SQLite pickled graph -> re-link from
              cached facts. A server restart costs a pickle load, never a re-parse.
"""
from __future__ import annotations

import asyncio
import time
import traceback
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from threading import Lock
from typing import Awaitable, Callable

from . import storage
from .analysis.graphs import ProjectView
from .analysis.linker import Linker
from .analysis.model import LINKER_VERSION
from .analysis.pipeline import compute_facts
from .config import settings


@dataclass
class Job:
    id: str
    key: str
    label: str
    status: str = "running"          # running | done | error
    stage: str = "queued"
    done: int = 0
    total: int = 0
    error: str | None = None
    result: dict | None = None
    version: int = 0
    created: float = field(default_factory=time.time)

    def update(self, stage: str, done: int, total: int) -> None:
        self.stage, self.done, self.total = stage, done, total
        self.version += 1

    def snapshot(self) -> dict:
        return {"id": self.id, "label": self.label, "status": self.status, "stage": self.stage,
                "done": self.done, "total": self.total, "error": self.error, "result": self.result}


class JobManager:
    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        self._by_key: dict[str, str] = {}

    def start(self, key: str, label: str, work: Callable[[Job], Awaitable[dict]]) -> Job:
        jid = self._by_key.get(key)
        if jid and self.jobs[jid].status == "running":
            return self.jobs[jid]                         # single-flight
        job = Job(uuid.uuid4().hex[:12], key, label)
        self.jobs[job.id] = job
        self._by_key[key] = job.id

        async def runner():
            try:
                job.result = await work(job)
                job.status = "done"
            except Exception as e:  # surfaced to the UI
                job.status, job.error = "error", str(e) or type(e).__name__
                traceback.print_exc()
            finally:
                job.version += 1
                self._gc()

        asyncio.get_running_loop().create_task(runner())
        return job

    def _gc(self) -> None:
        cutoff = time.time() - 3600
        for jid in [j for j, job in self.jobs.items() if job.status != "running" and job.created < cutoff]:
            self.jobs.pop(jid, None)


class Registry:
    def __init__(self, size: int) -> None:
        self._lru: OrderedDict[str, ProjectView] = OrderedDict()
        self._size = size
        self._lock = Lock()

    def put(self, pid: str, view: ProjectView) -> None:
        with self._lock:
            self._lru[pid] = view
            self._lru.move_to_end(pid)
            while len(self._lru) > self._size:
                self._lru.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._lru.clear()

    def get(self, pid: str) -> ProjectView | None:
        with self._lock:
            v = self._lru.get(pid)
            if v is not None:
                self._lru.move_to_end(pid)
                return v
        meta = storage.load_project(pid)
        if meta is None:
            return None
        entries = storage.load_entries(pid)
        graph = storage.load_graph(pid, LINKER_VERSION)
        if graph is None:   # linker upgraded: re-link from cached per-file facts (no re-parse)
            py = {p: h for p, s, h, is_py in entries if is_py and h}
            graph = Linker(pid, compute_facts(py, lambda *a: None)).link()
            graph.stats = dict(meta["stats"], **graph.stats)
            storage.save_graph(pid, LINKER_VERSION, graph)
        view = ProjectView(graph, entries, meta, settings.view_cache_size)
        self.put(pid, view)
        return view


jobs = JobManager()
registry = Registry(settings.graph_cache_size)
