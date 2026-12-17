"""In-memory graph model produced by the linker and queried by the view builder."""
from __future__ import annotations

import posixpath
from dataclasses import dataclass, field

LINKER_VERSION = 9          # 7: JSON (no pickle); 8: occurrence index; 9: decorator edges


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
    # occurrence index: key -> [[path, line, col, kind, src], ...]
    #   key   project node id | "ext:<dotted>" | "mod:<file or dir>"
    #   kind  call | ref | name | decorator | base | import
    occ: dict[str, list[list]] = field(default_factory=dict)
    version: int = LINKER_VERSION


# ----------------------------------------------------------------------------- safe serialisation
# Graphs are cached as plain JSON, never pickle: loading a tampered cache file can at worst fail,
# it can never execute code.
try:
    import orjson as _json

    def _dumps(o) -> bytes:
        return _json.dumps(o)
    _loads = _json.loads
except ImportError:  # pragma: no cover
    import json as _json

    def _dumps(o) -> bytes:
        return _json.dumps(o, separators=(",", ":")).encode()
    _loads = _json.loads


def graph_to_bytes(g: ProjectGraph) -> bytes:
    return _dumps({
        "v": g.version, "pid": g.project_id, "stats": g.stats,
        "nodes": [[n.id, n.kind, n.name, n.qual, n.fqn, n.path, n.line, n.end, n.parent, n.doc, n.info]
                  for n in g.nodes.values()],
        "files": [[f.path, f.module, f.loc, f.error, f.entry, f.doc, f.n_classes, f.n_functions, f.ext_imports]
                  for f in g.files.values()],
        "calls": [[e.src, e.dst, e.kind, e.seqs, [list(x) for x in e.sites]] for e in g.call_edges],
        "seq": g.sequences,
        "cls": [[a, b, k, w] for (a, b, k), w in g.class_edges.items()],
        "mods": [[a, b, d] for (a, b), d in g.module_edges.items()],
        "occ": g.occ,
    })


def graph_from_bytes(data: bytes) -> ProjectGraph:
    d = _loads(data)
    if not isinstance(d, dict) or d.get("v") != LINKER_VERSION:
        raise ValueError("stale or foreign graph format")
    nodes = {r[0]: Node(*r) for r in d["nodes"]}
    files = {r[0]: FileInfo(*r) for r in d["files"]}
    calls = [CallEdge(src, dst, kind, list(seqs), [tuple(x) for x in sites]) for src, dst, kind, seqs, sites in d["calls"]]
    return ProjectGraph(d["pid"], nodes, files, calls, d["seq"],
                        {(a, b, k): w for a, b, k, w in d["cls"]},
                        {(a, b): m for a, b, m in d["mods"]}, d["stats"], _intern_occ(d.get("occ") or {}))


def _intern_occ(occ: dict) -> dict:
    """Occurrence rows repeat the same file paths and scope ids thousands of times: share one copy."""
    from sys import intern
    for rows in occ.values():
        for r in rows:
            r[0] = intern(r[0])
            r[3] = intern(r[3])
            r[4] = intern(r[4])
    return occ
