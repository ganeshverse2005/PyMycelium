"""HTTP API + static UI."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import tempfile
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import storage
from .analysis.extractor import decode_source
from .analysis.graphs import ProjectView, dumps
from .analysis.pipeline import analyze, shutdown_pool
from .config import settings
from .ingest import github, local
from .ingest.common import content_id
from .jobs import Job, jobs, registry

STATIC = Path(__file__).parent / "static"
from contextlib import asynccontextmanager


@asynccontextmanager
async def _lifespan(_app):
    yield
    shutdown_pool()                      # stop parser worker processes with the server


app = FastAPI(title="PyMycelium — Python code map", lifespan=_lifespan)
_LOCAL_NAMES = {"127.0.0.1", "localhost", "[::1]"} | {h.strip() for h in settings.allowed_hosts.split(",") if h.strip()}


@app.middleware("http")
async def _local_only(request: Request, call_next):
    """Only answer requests addressed to this machine, from this app's own pages.

    * Host check defeats DNS-rebinding (evil.com re-pointed at 127.0.0.1 still sends Host: evil.com).
    * Origin check stops other websites from making your browser POST to the analyzer (CSRF).
    """
    host = (request.headers.get("host") or "").rsplit(":", 1)[0].lower()
    if host not in _LOCAL_NAMES:
        return JSONResponse({"detail": "PyMycelium only accepts requests addressed to this computer"}, status_code=403)
    origin = request.headers.get("origin")
    if origin and origin != "null":
        o = origin.split("://", 1)[-1].rsplit(":", 1)[0].lower()
        if o not in _LOCAL_NAMES:
            return JSONResponse({"detail": "Cross-site requests are not allowed"}, status_code=403)
    # Started by the VS Code extension: every API call must carry the session token, so other
    # programs on this computer can't read your code through the analyzer.
    if settings.local_token and request.url.path.startswith("/api/"):
        given = request.headers.get("x-pyviz-token") or request.query_params.get("t") or ""
        if not hmac.compare_digest(given.encode(), settings.local_token.encode()):
            return JSONResponse({"detail": "Missing or wrong session token"}, status_code=401)
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    return response


# Scripts only from this server and the pinned Monaco release; no eval, no third-party connections.
_MONACO = "https://cdn.jsdelivr.net/npm/monaco-editor@0.52.2/"
CSP = ("default-src 'self'; "
       f"script-src 'self' {_MONACO}; "
       f"style-src 'self' 'unsafe-inline' {_MONACO}; "
       f"font-src 'self' data: {_MONACO}; "
       "img-src 'self' data: blob:; "
       "worker-src 'self' blob: data:; "
       "connect-src 'self'; "
       "object-src 'none'; base-uri 'none'; form-action 'self'")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


def _require_token(request: Request) -> None:
    given = request.headers.get("x-pyviz-token") or ""
    if not settings.local_token or not hmac.compare_digest(given.encode(), settings.local_token.encode()):
        raise HTTPException(403, "This action is only available from the VS Code extension")


def _json(obj, status: int = 200, headers: dict | None = None) -> Response:
    return Response(dumps(obj), status_code=status, media_type="application/json", headers=headers)


def _view(pid: str) -> ProjectView:
    v = registry.get(pid)
    if v is None:
        raise HTTPException(404, "Unknown project (it may have been analysed on another server)")
    return v


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache", "Content-Security-Policy": CSP})


# ================================================================== ingest
def _make_view(graph, entries, pid: str) -> ProjectView:
    return ProjectView(graph, entries, storage.load_project(pid), settings.view_cache_size)


async def _finish(job: Job, pid: str, kind: str, label: str, source: dict, entries, scope: str = "global") -> dict:
    if not storage.project_exists(pid):
        graph = await asyncio.to_thread(analyze, pid, kind, label, source, "", entries, job.update)
        # Building the view indexes every node and edge: do it in a worker thread so the event
        # loop keeps answering other requests (progress events, other projects) meanwhile.
        view = await asyncio.to_thread(_make_view, graph, entries, pid)
        registry.put(pid, view)
    else:
        job.update("cache hit", 1, 1)
        await asyncio.to_thread(registry.get, pid)
    return {"project": pid, "scope": scope, "label": label}


class GitHubReq(BaseModel):
    url: str
    token: str | None = None


@app.post("/api/ingest/github")
async def ingest_github(req: GitHubReq):
    try:
        ref = github.parse_url(req.url)
    except github.GitHubError as e:
        raise HTTPException(400, str(e))
    token = req.token or settings.github_token

    async def work(job: Job) -> dict:
        job.update("resolving branch / commit", 0, 0)
        r = await github.resolve(ref, token)
        scope = f"folder:{r.subpath}" if r.subpath else "global"
        pid = github.project_id(r)
        label = f"{r.slug}@{(r.sha or r.ref or 'HEAD')[:10]}"
        source = {"type": "github", "repo": r.slug, "ref": r.ref, "sha": r.sha, "subpath": r.subpath}
        if pid and storage.project_exists(pid):
            job.update("cache hit — commit already analysed", 1, 1)
            await asyncio.to_thread(registry.get, pid)
            return {"project": pid, "scope": scope, "label": label}
        tar = await github.download(r, token, job.update)
        entries, sha = await asyncio.to_thread(github.ingest_tarball, tar, job.update)
        if not r.sha and sha:
            r.sha = sha
            source["sha"] = sha
            label = f"{r.slug}@{sha[:10]}"
        pid = github.project_id(r) or content_id("gh", entries)
        return await _finish(job, pid, "github", label, source, entries, scope)

    job = jobs.start(f"gh:{ref.slug}:{ref.rest or ''}", ref.slug, work)
    return job.snapshot()


@app.post("/api/ingest/upload")
async def ingest_upload(files: list[UploadFile] = File(default=[]), manifest: str = Form("[]"),
                        name: str = Form("upload")):
    try:
        listing = [(str(p), int(s)) for p, s in json.loads(manifest)]
    except (ValueError, TypeError):
        raise HTTPException(400, "manifest must be a JSON list of [path, size]")
    if len(files) > settings.max_entries or len(listing) > settings.max_entries:
        raise HTTPException(413, "Too many files")
    payload, total = [], 0
    for f in files:
        data = await f.read(settings.max_py_file_bytes + 1)
        if len(data) > settings.max_py_file_bytes:
            continue                          # oversized (generated) file: listed, not analysed
        total += len(data)
        if total > settings.max_upload_bytes:
            raise HTTPException(413, "Upload too large")
        payload.append((f.filename or "unnamed.py", data))
    if not payload and not listing:
        raise HTTPException(400, "No files received")

    async def work(job: Job) -> dict:
        job.update("storing files", 0, len(payload))
        entries = await asyncio.to_thread(local.from_files, payload, listing)
        pid = content_id("up", entries)
        return await _finish(job, pid, "upload", name, {"type": "upload", "name": name}, entries)

    return jobs.start(f"up:{id(payload)}", name, work).snapshot()


@app.post("/api/ingest/zip")
async def ingest_zip(file: UploadFile = File(...)):
    tmp = tempfile.NamedTemporaryFile(prefix="pymycelium-", suffix=".zip", dir=settings.data_dir, delete=False)
    size = 0
    try:
        while chunk := await file.read(1 << 20):
            size += len(chunk)
            if size > settings.max_upload_bytes:
                raise HTTPException(413, "Archive too large")
            tmp.write(chunk)
    except BaseException:
        tmp.close()
        Path(tmp.name).unlink(missing_ok=True)
        raise
    tmp.close()
    name = file.filename or "archive.zip"

    async def work(job: Job) -> dict:
        job.update("reading archive", 0, 0)
        try:
            entries = await asyncio.to_thread(local.from_zip, tmp.name)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
        pid = content_id("zip", entries)
        return await _finish(job, pid, "zip", name, {"type": "zip", "name": name}, entries)

    return jobs.start(f"zip:{tmp.name}", name, work).snapshot()


class PasteReq(BaseModel):
    code: str
    filename: str = "snippet.py"


@app.post("/api/ingest/paste")
async def ingest_paste(req: PasteReq):
    if not req.code.strip():
        raise HTTPException(400, "Nothing to analyse")
    if len(req.code) > settings.max_py_file_bytes:
        raise HTTPException(413, "Snippet too large")

    async def work(job: Job) -> dict:
        entries = await asyncio.to_thread(local.from_paste, req.code, req.filename)
        pid = content_id("paste", entries)
        return await _finish(job, pid, "paste", req.filename, {"type": "paste"}, entries,
                             scope=f"file:{entries[0][0]}")

    return jobs.start(f"paste:{hash(req.code)}", req.filename, work).snapshot()


class LocalReq(BaseModel):
    path: str


@app.post("/api/ingest/local")
async def ingest_local(req: LocalReq, request: Request):
    """Analyse a folder on this machine in place. Only the VS Code extension (which starts the
    server with a random token) may call this, so a web page can't make the server read disks."""
    _require_token(request)
    root = os.path.abspath(req.path)
    if not os.path.isdir(root):
        raise HTTPException(400, f"Not a folder: {root}")
    label = os.path.basename(root.rstrip("\\/")) or root
    pid = "loc-" + hashlib.sha256(os.path.normcase(root).encode()).hexdigest()[:16]   # stable per folder

    async def work(job: Job) -> dict:
        job.update("scanning folder", 0, 0)
        entries = await asyncio.to_thread(local.from_directory, root, job.update)
        fp = content_id("fp", entries)
        meta = storage.load_project(pid)
        if meta and meta["source"].get("fp") == fp:
            job.update("no changes since last analysis", 1, 1)
            await asyncio.to_thread(registry.get, pid)
            return {"project": pid, "scope": "global", "label": label, "changed": False}
        source = {"type": "local", "root": root, "fp": fp}
        graph = await asyncio.to_thread(analyze, pid, "local", label, source, root, entries, job.update)
        registry.put(pid, await asyncio.to_thread(_make_view, graph, entries, pid))
        return {"project": pid, "scope": "global", "label": label, "changed": True}

    return jobs.start(f"loc:{root}", label, work).snapshot()


@app.get("/api/admin/cache")
def cache_info(request: Request):
    _require_token(request)
    return {"bytes": storage.db_size(), "projects": len(storage.list_projects(10_000)), "path": str(settings.data_dir)}


@app.post("/api/admin/clear")
def cache_clear(request: Request):
    _require_token(request)
    storage.clear_all()
    registry.clear()
    return {"bytes": storage.db_size()}


# ================================================================== jobs
@app.get("/api/jobs/{jid}")
def job_status(jid: str):
    job = jobs.jobs.get(jid)
    if not job:
        raise HTTPException(404, "unknown job")
    return job.snapshot()


@app.get("/api/jobs/{jid}/events")
async def job_events(jid: str, request: Request):
    job = jobs.jobs.get(jid)
    if not job:
        raise HTTPException(404, "unknown job")

    async def stream():
        last = -1
        while True:
            if await request.is_disconnected():
                return
            if job.version != last:
                last = job.version
                yield f"data: {json.dumps(job.snapshot())}\n\n"
                if job.status != "running":
                    return
            await asyncio.sleep(0.15)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ================================================================== project queries
@app.get("/api/projects")
def projects():
    return storage.list_projects()


@app.get("/api/p/{pid}/summary")
def summary(pid: str):
    return _json(_view(pid).summary())


@app.get("/api/p/{pid}/tree")
def tree(pid: str, path: str = ""):
    return _json(_view(pid).children(path.strip("/")), headers={"Cache-Control": "private, max-age=3600"})


@app.get("/api/p/{pid}/file")
def file(pid: str, path: str, request: Request):
    v = _view(pid)
    h = v.hash_of.get(path)
    if not h:
        raise HTTPException(404, "Not a Python file in this project (or it was too large to store)")
    etag = f'"{h[:24]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304)
    data = storage.get_blob(h)
    if data is None:
        raise HTTPException(404, "file content missing from cache")
    return _json({"path": path, "content": decode_source(data), "hash": h},
                 headers={"ETag": etag, "Cache-Control": "private, max-age=86400"})


@app.get("/api/p/{pid}/graph")
def graph(pid: str, request: Request, view: str = "calls", scope: str = "global", ext: int = 0,
          builtins: int = 0, context: int = 1, isolated: int = -1, group: str = "auto", depth: int = 1,
          max_n: int = Query(0, alias="max"), node: str = "", dir: str = "out", unres: int = 0, decos: int = 1):
    v = _view(pid)
    max_nodes = min(max_n, 20_000) if max_n > 0 else settings.default_max_nodes
    iso = bool(isolated) if isolated >= 0 else scope.startswith("file:")
    key = f"{v.gen}|{view}|{scope}|{ext}|{builtins}|{context}|{iso}|{group}|{depth}|{max_nodes}|{node}|{dir}|{unres}|{decos}"
    etag = f'"{v.etag(pid, key)}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304)

    def build():
        if view == "calls":
            return v.calls_view(scope, bool(ext), bool(builtins), bool(context), iso, group, max_nodes, bool(unres), bool(decos))
        if view == "classes":
            return v.classes_view(scope, bool(ext), bool(context), group, max_nodes, bool(decos))
        if view == "modules":
            return v.modules_view(scope, bool(ext), bool(context), group, max_nodes)
        if view == "folders":
            return v.folders_view(scope, max(1, min(depth, 6)), bool(context), max_nodes)
        if view == "focus":
            return v.focus_view(node, dir, max(1, min(depth, 8)), bool(ext), bool(builtins), max_nodes)
        raise HTTPException(400, f"unknown view {view}")

    data = v.cached(key, build)
    return Response(data, media_type="application/json",
                    headers={"ETag": etag, "Cache-Control": "private, max-age=0, must-revalidate"})


@app.get("/api/p/{pid}/node")
def node(pid: str, id: str):
    return _json(_view(pid).node_detail(id))


@app.get("/api/p/{pid}/at")
def symbol_at(pid: str, path: str, line: int):
    return _json(_view(pid).node_at(path, line))


@app.get("/api/p/{pid}/search")
def search(pid: str, q: str, limit: int = 40):
    return _json(_view(pid).search(q, min(limit, 200)))


@app.get("/api/p/{pid}/usages/search")
def usage_search(pid: str, q: str, scope: str = "global", limit: int = 30):
    return _json(_view(pid).usage_search(q, scope, min(limit, 200)))


@app.get("/api/p/{pid}/usages")
def usages(pid: str, key: str, scope: str = "global"):
    return _json(_view(pid).usages(key, scope))


@app.get("/api/p/{pid}/stats")
def usage_stats(pid: str, scope: str = "global", limit: int = 25):
    v = _view(pid)
    return Response(v.cached(f"{v.gen}|stats|{scope}|{limit}", lambda: v.usage_stats(scope, min(limit, 200))),
                    media_type="application/json")


@app.get("/api/p/{pid}/anomalies")
def anomalies(pid: str, scope: str = "global"):
    v = _view(pid)
    return Response(v.cached(f"{v.gen}|anomalies|{scope}", lambda: v.anomalies(scope)), media_type="application/json")


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception):
    return JSONResponse({"detail": f"{type(exc).__name__}: {exc}"}, status_code=500)
