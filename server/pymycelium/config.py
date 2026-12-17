"""Runtime configuration (env-var driven, immutable after import)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    data_dir: Path = Path(os.environ.get("PYVIZ_DATA_DIR", Path.home() / ".pymycelium"))
    github_token: str | None = os.environ.get("GITHUB_TOKEN") or None
    # Overridable so the GitHub path can be tested against a mirror / local server.
    github_api: str = os.environ.get("PYVIZ_GITHUB_API", "https://api.github.com")
    github_codeload: str = os.environ.get("PYVIZ_GITHUB_CODELOAD", "https://codeload.github.com")

    max_py_file_bytes: int = _int("PYVIZ_MAX_PY_BYTES", 2_000_000)      # skip giant generated files
    max_archive_bytes: int = _int("PYVIZ_MAX_ARCHIVE_BYTES", 2_000_000_000)
    max_entries: int = _int("PYVIZ_MAX_ENTRIES", 500_000)
    workers: int = _int("PYVIZ_WORKERS", max(1, (os.cpu_count() or 2) - 0))
    parse_batch: int = _int("PYVIZ_PARSE_BATCH", 64)
    graph_cache_size: int = _int("PYVIZ_GRAPH_CACHE", 8)               # linked projects kept in RAM
    view_cache_size: int = _int("PYVIZ_VIEW_CACHE", 256)               # rendered graph views kept in RAM
    default_max_nodes: int = _int("PYVIZ_MAX_NODES", 1200)             # LOD threshold per view
    # Set by the VS Code extension; required for analysing a folder by local path.
    local_token: str | None = os.environ.get("PYVIZ_LOCAL_TOKEN") or None
    # Extra Host names allowed besides 127.0.0.1/localhost (comma separated), e.g. for remote dev.
    allowed_hosts: str = os.environ.get("PYVIZ_ALLOWED_HOSTS", "")
    max_upload_bytes: int = _int("PYVIZ_MAX_UPLOAD_BYTES", 512_000_000)  # folder / zip upload cap
    max_projects: int = _int("PYVIZ_MAX_PROJECTS", 40)                  # older projects are pruned
    ref_ttl_seconds: int = _int("PYVIZ_REF_TTL", 600)                  # branch -> sha cache TTL


settings = Settings()
settings.data_dir.mkdir(parents=True, exist_ok=True)
