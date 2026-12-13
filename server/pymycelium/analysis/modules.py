"""Map dotted module names to files, for arbitrary repository layouts.

Repositories rarely run from their root: code lives under ``src/``, ``lib/``, sub-projects,
monorepo packages, or uses namespace packages without ``__init__.py``. Instead of guessing
one sys.path, every file is indexed under *all* of its dotted suffixes:

    src/acme/core/db.py  ->  "src.acme.core.db", "acme.core.db", "core.db", "db"

A suffix is only *valid* when the directory it is rooted in is not itself a regular package
(Python could never import ``core.db`` if ``acme/`` has an ``__init__.py`` — it would be
``acme.core.db``). When several files still match, the candidate closest to the importer wins.
This handles src-layouts, monorepos and script folders without configuration.
"""
from __future__ import annotations

import posixpath
import sys
from collections import defaultdict

_STDLIB = set(getattr(sys, "stdlib_module_names", ())) | set(sys.builtin_module_names)
_SOURCE_ROOTS = {"src", "lib", "python", "pysrc", "source", "packages", "libs"}   # compared lower-case


class ModuleIndex:
    def __init__(self, py_paths: list[str]):
        self.files: set[str] = set(py_paths)
        self.dirs: set[str] = set()
        self.packages: set[str] = set()          # dirs that contain __init__.py
        for p in py_paths:
            d = posixpath.dirname(p)
            if posixpath.basename(p) == "__init__.py":
                self.packages.add(d)
            while d:
                if d in self.dirs:
                    break
                self.dirs.add(d)
                d = posixpath.dirname(d)

        self._by_name: dict[str, list[tuple[str, int]]] = defaultdict(list)   # name -> [(key, root_depth)]
        for p in py_paths:
            parts = p[:-3].split("/")
            if parts[-1] == "__init__":
                parts = parts[:-1]
            self._index(p, parts)
        for d in self.dirs:
            if d not in self.packages:                       # namespace package directory
                self._index(d + "/", d.split("/"))
        self._module_name_cache: dict[str, str] = {}

    def _index(self, key: str, parts: list[str]) -> None:
        if not parts or not all(x.isidentifier() for x in parts[-1:]):
            return
        for i in range(len(parts)):
            root_dir = "/".join(parts[:i])
            if i and root_dir in self.packages:
                continue                                     # rooted inside a regular package: invalid
            if not all(x.isidentifier() for x in parts[i:]):
                continue
            self._by_name[".".join(parts[i:])].append((key, i))

    # ------------------------------------------------------------------ queries
    def module_name(self, path: str) -> str:
        """Best dotted name: climb while parent dirs are regular packages."""
        r = self._module_name_cache.get(path)
        if r is not None:
            return r
        parts = path[:-3].split("/") if path.endswith(".py") else path.rstrip("/").split("/")
        if parts and parts[-1] == "__init__":
            parts = parts[:-1]
        i = len(parts) - 1
        while i > 0 and "/".join(parts[:i]) in self.packages:
            i -= 1
        name = ".".join(parts[i:]) if parts else path
        self._module_name_cache[path] = name
        return name

    def resolve_absolute(self, name: str, importer: str) -> str | None:
        cands = self._by_name.get(name)
        if not cands:
            return None
        top = name.split(".", 1)[0]
        if top in _STDLIB:
            # `import json` binds to some_dir/json.py only when that dir is plausibly on sys.path
            # for the importer: repo root, a conventional source root, or the importer's own root.
            def plausible(c: tuple[str, int]) -> bool:
                key, depth = c
                if depth == 0:
                    return True
                root = "/".join(key.split("/")[:depth])
                return root.rsplit("/", 1)[-1].lower() in _SOURCE_ROOTS or importer.startswith(root + "/")
            cands = [c for c in cands if plausible(c)]
            if not cands:
                return None
        if len(cands) == 1:
            return cands[0][0]
        idir = posixpath.dirname(importer)

        def score(c: tuple[str, int]) -> tuple:
            key, depth = c
            kdir = key.rstrip("/")
            common = posixpath.commonpath([idir, kdir]) if idir else ""
            shared = len(common.split("/")) if common else 0
            is_file = 0 if key.endswith(".py") else 1        # prefer real modules over namespace dirs
            return (is_file, -shared, depth, len(key), key)
        return min(cands, key=score)[0]

    def resolve_relative(self, mod: str, level: int, importer: str) -> str | None:
        pkg = posixpath.dirname(importer).split("/") if posixpath.dirname(importer) else []
        if level - 1 > len(pkg):
            return None
        base = pkg[:len(pkg) - (level - 1)] if level > 1 else pkg
        parts = base + (mod.split(".") if mod else [])
        return self.lookup_parts(parts)

    def lookup_parts(self, parts: list[str]) -> str | None:
        if not parts:
            return "__init__.py" if "__init__.py" in self.files else None
        p = "/".join(parts)
        if p + ".py" in self.files:
            return p + ".py"
        if p + "/__init__.py" in self.files:
            return p + "/__init__.py"
        if p in self.dirs:
            return p + "/"
        return None

    def submodule(self, key: str, name: str) -> str | None:
        """`pkg` (a package __init__ or namespace dir) + 'name' -> child module key."""
        if key.endswith("/__init__.py"):
            base = key[: -len("/__init__.py")]
        elif key == "__init__.py":
            base = ""
        elif key.endswith("/"):
            base = key[:-1]
        else:
            return None                                      # plain module: no submodules
        return self.lookup_parts((base.split("/") if base else []) + [name])

    @staticmethod
    def file_of(key: str) -> str | None:
        return key if key.endswith(".py") else None
