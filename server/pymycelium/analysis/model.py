"""In-memory graph model produced by the linker and queried by the view builder."""
from __future__ import annotations

import posixpath
from dataclasses import dataclass, field

LINKER_VERSION = 6


def dirname(path: str) -> str:
    return posixpath.dirname(path)


def clean_ext(dotted: str) -> str:
    """'requests.Session().get' -> 'requests.Session.get' (call markers are noise in labels)."""
    s = dotted.replace("()", "")
    if s.startswith("<") and ">" in s:            # '<str>.join' -> 'str.join'
        s = s[1:].replace(">", "", 1)
    return s


@dataclass(slots=True)
class Node:
    id: str
    kind: str            # class | function | method | scope | external
    name: str            # short display name
    qual: str            # qualified name inside the file ('' for externals)
    fqn: str             # dotted, importable-style name
    path: str            # file path ('' for externals)
    line: int = 0
    end: int = 0
    parent: str | None = None    # enclosing class / function node id
    doc: str | None = None
    info: dict = field(default_factory=dict)   # args, decorators, async, bases, builtin flag...


@dataclass(slots=True)
class FileInfo:
    path: str
    module: str
    loc: int
    error: dict | None
    entry: bool
    doc: str | None
    n_classes: int = 0
    n_functions: int = 0
    ext_imports: list[str] = field(default_factory=list)   # top-level external packages


@dataclass(slots=True)
class CallEdge:
    src: str
    dst: str
    kind: str                      # call | init | ref
    seqs: list[int] = field(default_factory=list)
    sites: list[tuple[int, int]] = field(default_factory=list)     # (line, col) per seq


@dataclass(slots=True)
class ProjectGraph:
    project_id: str
    nodes: dict[str, Node]
    files: dict[str, FileInfo]
    call_edges: list[CallEdge]
    # scope node id -> ordered call list: [seq, expr, target_id|None, cls, line, col, end_line, end_col]
    # cls: 'p' project, 'e' external, 'b' builtin, 'u' unresolved/dynamic
    sequences: dict[str, list[list]]
    class_edges: dict[tuple[str, str, str], int]                   # (a, b, kind) -> weight
    module_edges: dict[tuple[str, str], dict]                       # (fa, fb) -> {names, lines, lazy}
    stats: dict
    version: int = LINKER_VERSION
