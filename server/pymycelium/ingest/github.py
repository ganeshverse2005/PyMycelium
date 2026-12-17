"""GitHub ingestion: URL parsing, ref -> commit resolution, streaming tarball ingest.

Why a tarball and not the contents API?  One HTTP request fetches the entire repository,
regardless of size, without burning the 60 req/h anonymous API quota on per-file calls.
The archive is streamed to a temp file, then read in tar *stream* mode (no random access,
constant memory). Only .py file bodies are kept; every other path is recorded for the tree.

Commit pinning: the branch/tag is resolved to a commit sha first (cached with a TTL), so the
project id is content-stable — re-opening the same commit is an instant cache hit, and a
new commit re-uses every unchanged file's cached analysis (content-addressed facts).
"""
from __future__ import annotations

import hashlib
import re
import tarfile
import tempfile
from dataclasses import dataclass
from typing import Callable

import httpx

from .. import storage
from ..config import settings
from .common import BlobWriter, Entry, clean_path, is_python, strip_common_root

Progress = Callable[[str, int, int], None]

_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?github\.com[/:]([^/\s]+)/([^/\s#?]+?)(?:\.git)?(?:/(tree|blob|commit)/([^?#]+))?/?(?:[?#].*)?$")
_SHORT_RE = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?$")
_SSH_RE = re.compile(r"^git@github\.com:([^/]+)/(.+?)(?:\.git)?$")


class GitHubError(Exception):
    pass


@dataclass
class RepoRef:
    owner: str
    repo: str
    rest: str | None = None          # "<ref>/<subpath>" from /tree/ URLs (ambiguous until resolved)
    ref: str | None = None
    sha: str | None = None
    subpath: str = ""

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.repo}"


_NAME_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")


def parse_url(url: str) -> RepoRef:
    url = url.strip()
    for rx in (_URL_RE, _SSH_RE, _SHORT_RE):
        m = rx.match(url)
        if m:
            g = m.groups()
            owner, repo = g[0], g[1]
            rest = g[3] if len(g) > 3 else None
            # GitHub names are [A-Za-z0-9._-]; rejecting anything else keeps '..', '%2e' and other
            # path tricks out of the API / download URLs we build from them.
            if not (_NAME_OK.match(owner) and _NAME_OK.match(repo)) or ".." in owner + repo:
                break
            if rest and (".." in rest.split("/") or any(c in rest for c in "\\%\x00")):
                break
            return RepoRef(owner, repo, rest=rest.strip("/") if rest else None)
    raise GitHubError("Not a GitHub repository URL. Expected https://github.com/<owner>/<repo>[/tree/<branch>/<path>]")


def _headers(token: str | None, accept: str = "application/vnd.github+json") -> dict:
    h = {"Accept": accept, "User-Agent": "pymycelium", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


async def resolve(ref: RepoRef, token: str | None) -> RepoRef:
    """Fill in ref.ref / ref.sha / ref.subpath. Never raises for API trouble: falls back to HEAD."""
    api = settings.github_api
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
        async def commit_sha(r: str) -> str | None:
            key = f"{ref.slug}@{r}"
            hit = storage.get_ref(key, settings.ref_ttl_seconds)
            if hit:
                return hit
            resp = await c.get(f"{api}/repos/{ref.slug}/commits/{r}",
                               headers=_headers(token, "application/vnd.github.sha"))
            if resp.status_code == 200 and re.fullmatch(r"[0-9a-f]{40}", resp.text.strip()):
                sha = resp.text.strip()
                storage.put_ref(key, sha)
                return sha
            if resp.status_code in (401, 403, 429) and "rate limit" in resp.text.lower():
                raise GitHubError("rate-limited")
            return None

        try:
            if ref.rest:
                segs = ref.rest.split("/")
                for i in range(1, min(len(segs), 6) + 1):        # branch names may contain '/'
                    cand = "/".join(segs[:i])
                    sha = await commit_sha(cand)
                    if sha:
                        ref.ref, ref.sha, ref.subpath = cand, sha, "/".join(segs[i:])
                        return ref
                raise GitHubError(f"Could not find branch/tag/commit in '{ref.rest}'")
            meta = await c.get(f"{api}/repos/{ref.slug}", headers=_headers(token))
            if meta.status_code == 404:
                raise GitHubError(f"Repository {ref.slug} not found (private repos need a token)")
            if meta.status_code == 200:
                ref.ref = meta.json().get("default_branch") or "HEAD"
                ref.sha = await commit_sha(ref.ref)
                return ref
        except GitHubError as e:
            if str(e) != "rate-limited":
                raise
        except httpx.HTTPError:
            pass
    # API unavailable / rate limited: download HEAD (or the raw ref) and read the sha from the archive
    if ref.rest and not ref.ref:
        ref.ref = ref.rest.split("/")[0]
        ref.subpath = "/".join(ref.rest.split("/")[1:])
    ref.ref = ref.ref or "HEAD"
    return ref


def project_id(ref: RepoRef) -> str | None:
    if not ref.sha:
        return None
    return "gh-" + hashlib.sha256(f"{ref.slug}@{ref.sha}".encode()).hexdigest()[:16]


async def download(ref: RepoRef, token: str | None, progress: Progress) -> str:
    """Stream the tarball to a temp file; returns the file path.

    With a token the API tarball endpoint is tried first (works for private repos); if that
    route fails (bad token, API outage) we fall back to anonymous codeload for public repos.
    """
    target = ref.sha or ref.ref or "HEAD"
    routes = []
    if token:
        routes.append((f"{settings.github_api}/repos/{ref.slug}/tarball/{target}", _headers(token)))
    routes.append((f"{settings.github_codeload}/{ref.slug}/tar.gz/{target}", {"User-Agent": "pymycelium"}))
    last: Exception | None = None
    for url, headers in routes:
        try:
            return await _stream_to_file(url, headers, ref, target, progress)
        except (httpx.HTTPError, GitHubError) as e:
            last = e
            if isinstance(e, GitHubError) and "exceeds" in str(e):
                raise
    if isinstance(last, httpx.HTTPError):
        raise GitHubError(f"Could not download {ref.slug}: {last}")
    raise last or GitHubError("download failed")


async def _stream_to_file(url: str, headers: dict, ref: RepoRef, target: str, progress: Progress) -> str:
    tmp = tempfile.NamedTemporaryFile(prefix="pymycelium-", suffix=".tar.gz", dir=settings.data_dir, delete=False)
    got = 0
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(60, read=300), follow_redirects=True) as c:
            async with c.stream("GET", url, headers=headers) as resp:
                if resp.status_code == 404:
                    raise GitHubError(f"Archive not found for {ref.slug}@{target}")
                if resp.status_code >= 400:
                    raise GitHubError(f"GitHub returned HTTP {resp.status_code} for the archive")
                total = int(resp.headers.get("content-length") or 0)
                async for chunk in resp.aiter_bytes(1 << 20):
                    got += len(chunk)
                    if got > settings.max_archive_bytes:
                        raise GitHubError("Repository archive exceeds PYVIZ_MAX_ARCHIVE_BYTES")
                    tmp.write(chunk)
                    progress(f"downloading {got / 1e6:,.1f} MB", got, total or 0)
    except BaseException:
        tmp.close()
        _unlink(tmp.name)
        raise
    tmp.close()
    return tmp.name


def _unlink(path: str) -> None:
    import os
    try:
        os.unlink(path)
    except OSError:
        pass


def ingest_tarball(path: str, progress: Progress) -> tuple[list[Entry], str | None]:
    """Blocking: read tar in stream mode. Returns (entries, commit sha from pax header)."""
    entries: list[Entry] = []
    writer = BlobWriter()
    sha = None
    try:
        with tarfile.open(path, mode="r|gz") as tf:
            for m in tf:
                if sha is None:
                    sha = (tf.pax_headers or {}).get("comment")
                if not m.isfile():
                    continue
                p = clean_path(m.name)
                if p is None:
                    continue
                py = is_python(p)
                h = None
                if py and m.size <= settings.max_py_file_bytes:
                    f = tf.extractfile(m)
                    if f is not None:
                        h = writer.add(f.read())
                entries.append((p, m.size, h, py))
                if len(entries) % 2000 == 0:
                    progress(f"extracting ({len(entries):,} files)", len(entries), 0)
                if len(entries) >= settings.max_entries:
                    break
        writer.flush()
    finally:
        _unlink(path)
    if sha and not re.fullmatch(r"[0-9a-f]{40}", sha):
        sha = None
    return strip_common_root(entries), sha
