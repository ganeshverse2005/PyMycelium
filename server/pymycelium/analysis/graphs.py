"""Query layer: turns a linked ProjectGraph into renderable views.

Every view is produced server-side, already filtered, numbered, grouped and size-limited,
so the browser only ever receives what it can draw smoothly.

Views
-----
calls    function call graph (numbered, evaluation-ordered edges)
classes  inheritance / composition / instantiation graph
modules  file-level import graph (with import-cycle detection)
folders  folder-level dependency graph (aggregated import weights)
focus    ego graph around one function: callees / callers to depth N

Scopes:  global | folder:<dir> | file:<path>

Level of detail
---------------
If a view would exceed ``max_nodes`` it is collapsed one level (functions -> files ->
folders) and every aggregate node carries a ``drill`` scope, so the UI can zoom in
semantically instead of rendering 50k nodes.
"""
from __future__ import annotations

import hashlib
import posixpath
from collections import OrderedDict, defaultdict, deque
from threading import Lock

from .model import ProjectGraph

try:
    import orjson

    def dumps(o) -> bytes:
        return orjson.dumps(o)
except ImportError:  # pragma: no cover
    import json

    def dumps(o) -> bytes:
        return json.dumps(o, separators=(",", ":")).encode()


def _in_scope(path: str, scope: str) -> bool:
    if scope == "global":
        return True
    kind, _, target = scope.partition(":")
    if kind == "file":
        return path == target
    if kind == "folder":
        return target == "" or path.startswith(target + "/")
    return False


def _tarjan_scc(adj: dict[str, set[str]]) -> list[list[str]]:
    """Iterative Tarjan (no recursion limit issues on huge graphs)."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on: set[str] = set()
    stack: list[str] = []
    out: list[list[str]] = []
    counter = 0
    for root in list(adj):
        if root in index:
            continue
        work = [(root, iter(adj.get(root, ())))]
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on.add(root)
        while work:
            v, it = work[-1]
            advanced = False
            for w in it:
                if w not in index:
                    index[w] = low[w] = counter
                    counter += 1
                    stack.append(w)
                    on.add(w)
                    work.append((w, iter(adj.get(w, ()))))
                    advanced = True
                    break
                if w in on:
                    low[v] = min(low[v], index[w])
            if advanced:
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[v])
            if low[v] == index[v]:
                comp = []
                while True:
                    w = stack.pop()
                    on.discard(w)
                    comp.append(w)
                    if w == v:
                        break
                if len(comp) > 1:
                    out.append(comp)
    return out


class ProjectView:
    def __init__(self, g: ProjectGraph, entries: list[tuple[str, int, str | None, bool]], meta: dict,
                 cache_size: int = 256):
        self.g = g
        self.meta = meta
        self.gen = str((meta or {}).get("created", ""))     # changes on every re-analysis
        self._lock = Lock()
        self._cache: OrderedDict[str, bytes] = OrderedDict()
        self._cache_size = cache_size
        self.hash_of = {p: h for p, _, h, py in entries if py}
        self._build_tree(entries)

        self.by_file: dict[str, list[str]] = defaultdict(list)
        for nid, n in g.nodes.items():
            if n.path:
                self.by_file[n.path].append(nid)
        self.out_calls: dict[str, list] = defaultdict(list)
        self.in_calls: dict[str, list] = defaultdict(list)
        for e in g.call_edges:
            self.out_calls[e.src].append(e)
            self.in_calls[e.dst].append(e)
        self.fan_in = {k: len(v) for k, v in self.in_calls.items()}
        self.class_out: dict[str, list] = defaultdict(list)
        self.class_in: dict[str, list] = defaultdict(list)
        for (a, b, k), c in g.class_edges.items():
            self.class_out[a].append((b, k, c))
            self.class_in[b].append((a, k, c))
        self.mod_out: dict[str, list] = defaultdict(list)
        self.mod_in: dict[str, list] = defaultdict(list)
        for (a, b), d in g.module_edges.items():
            self.mod_out[a].append((b, d))
            self.mod_in[b].append((a, d))
        self.members: dict[str, list[str]] = defaultdict(list)
        for nid, n in g.nodes.items():
            if n.parent:
                self.members[n.parent].append(nid)

        adj: dict[str, set[str]] = defaultdict(set)
        for (a, b), d in g.module_edges.items():
            if not d["lazy"]:
                adj[a].add(b)
        self.cycles = sorted(_tarjan_scc(adj), key=len, reverse=True)
        self.cycle_of: dict[str, int] = {}
        for i, comp in enumerate(self.cycles):
            for p in comp:
                self.cycle_of[p] = i

        self._search = [(n.name.lower(), n.fqn.lower(), nid) for nid, n in g.nodes.items()
                        if n.kind in ("class", "function", "method")]

    # ================================================================== tree
    def _build_tree(self, entries) -> None:
        dirs: dict[str, dict] = defaultdict(lambda: {"dirs": set(), "files": [], "py": 0, "n": 0})
        dirs[""]
        for path, size, h, is_py in entries:
            parent = posixpath.dirname(path)
            dirs[parent]["files"].append((posixpath.basename(path), path, size, is_py, h is not None))
            d = parent
            while True:
                node = dirs[d]
                node["n"] += 1
                if is_py:
                    node["py"] += 1
                if not d:
                    break
                up = posixpath.dirname(d)
                dirs[up]["dirs"].add(d)
                d = up
        self.tree = dirs

    def children(self, path: str) -> list[dict]:
        node = self.tree.get(path)
        if node is None:
            return []
        out = [{"name": posixpath.basename(d), "path": d, "type": "dir", "py": self.tree[d]["py"],
                "n": self.tree[d]["n"]} for d in node["dirs"]]
        out.sort(key=lambda x: x["name"].lower())
        files = [{"name": name, "path": p, "type": "file", "size": size, "py": py, "ok": ok,
                  "err": bool(py and self.g.files.get(p) and self.g.files[p].error)}
                 for name, p, size, py, ok in node["files"]]
        files.sort(key=lambda x: (not x["py"], x["name"].lower()))
        return out + files

    # ================================================================== caching
    def cached(self, key: str, build) -> bytes:
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None:
                self._cache.move_to_end(key)
                return hit
        data = dumps(build())
        with self._lock:
            self._cache[key] = data
            while len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)
        return data

    @staticmethod
    def etag(pid: str, key: str) -> str:
        return hashlib.blake2b(f"{pid}|{key}".encode(), digest_size=12).hexdigest()

    # ================================================================== node payloads
    def _node(self, nid: str, ghost: bool = False, parent: str | None = None) -> dict:
        n = self.g.nodes[nid]
        d = {"id": nid, "label": n.name if n.kind != "method" else n.name, "kind": n.kind, "path": n.path,
             "folder": posixpath.dirname(n.path), "line": n.line, "end": n.end, "fqn": n.fqn,
             "loc": max(1, n.end - n.line + 1) if n.path else 0, "in": self.fan_in.get(nid, 0),
             "out": len(self.out_calls.get(nid, ()))}
        if n.kind == "method" and n.parent:
            d["cls"] = self.g.nodes[n.parent].name
        if n.kind == "scope":
            d["label"] = f"{posixpath.basename(n.path)} (module)"
        if n.doc:
            d["doc"] = n.doc
        if n.info.get("async"):
            d["async"] = True
        if n.info.get("builtin"):
            d["builtin"] = True
        if ghost:
            d["ghost"] = True
        if parent:
            d["parent"] = parent
        return d

    def _file_node(self, path: str, ghost=False, parent=None, agg: int | None = None) -> dict:
        fi = self.g.files.get(path)
        d = {"id": f"f:{path}", "label": posixpath.basename(path), "kind": "file", "path": path,
             "folder": posixpath.dirname(path), "line": 1, "loc": fi.loc if fi else 0,
             "fqn": fi.module if fi else path, "drill": f"file:{path}"}
        if fi:
            d["classes"], d["functions"] = fi.n_classes, fi.n_functions
            if fi.error:
                d["error"] = fi.error.get("msg")
            if fi.entry:
                d["entry"] = True
        if path in self.cycle_of:
            d["cycle"] = self.cycle_of[path]
        if ghost:
            d["ghost"] = True
        if parent:
            d["parent"] = parent
        if agg is not None:
            d["agg"] = agg
        return d

    def _dir_node(self, path: str, ghost=False, parent=None, compound=False) -> dict:
        t = self.tree.get(path, {"py": 0, "n": 0})
        d = {"id": f"d:{path}", "label": (posixpath.basename(path) or "(root)") + "/", "kind": "folder",
             "path": path, "folder": posixpath.dirname(path), "py": t["py"], "n": t["n"],
             "drill": f"folder:{path}"}
        if ghost:
            d["ghost"] = True
        if parent:
            d["parent"] = parent
        if compound:
            d["compound"] = True
        return d

    # ================================================================== numbering
    @staticmethod
    def _number(edges: list[dict]) -> None:
        """Rank call occurrences per source among the *visible* edges: 1..k in execution order."""
        per_src: dict[str, list[int]] = defaultdict(list)
        for e in edges:
            per_src[e["source"]].extend(e.get("seqs", ()))
        rank = {s: {q: i + 1 for i, q in enumerate(sorted(set(v)))} for s, v in per_src.items()}
        for e in edges:
            seqs = e.pop("seqs", None)
            if seqs:
                r = rank[e["source"]]
                e["order"] = sorted(r[q] for q in seqs)

    # ================================================================== calls view
    def calls_view(self, scope: str, ext: bool, builtins: bool, context: bool, isolated: bool,
                   group: str, max_nodes: int) -> dict:
        g = self.g
        core = [nid for nid, n in g.nodes.items()
                if n.kind in ("function", "method", "scope", "class") and n.path and _in_scope(n.path, scope)
                and (n.kind != "class" or nid in self.in_calls or nid in g.sequences)]
        core_set = set(core)
        if not isolated:
            core_set = {nid for nid in core_set if self.out_calls.get(nid) or self.in_calls.get(nid)
                        or g.nodes[nid].kind == "class"}

        if len(core_set) > max_nodes:
            return self._collapse_calls(scope, core_set, max_nodes)

        nodes: dict[str, dict] = {}
        edges: list[dict] = []
        ghosts: set[str] = set()

        def accept(nid: str) -> bool:
            if nid in core_set:
                return True
            n = g.nodes[nid]
            if n.kind == "external":
                return builtins if n.info.get("builtin") else ext
            return context

        for nid in core_set:
            for e in self.out_calls.get(nid, ()):
                if not accept(e.dst):
                    continue
                if e.dst not in core_set:
                    ghosts.add(e.dst)
                edges.append({"id": f"{e.src}>{e.dst}>{e.kind}", "source": e.src, "target": e.dst,
                              "kind": e.kind, "seqs": list(e.seqs), "sites": e.sites[:20], "w": max(1, len(e.sites))})
            if context:
                for e in self.in_calls.get(nid, ()):
                    if e.src not in core_set and e.kind != "ref":
                        ghosts.add(e.src)
                        edges.append({"id": f"{e.src}>{e.dst}>{e.kind}", "source": e.src, "target": e.dst,
                                      "kind": e.kind, "seqs": list(e.seqs), "sites": e.sites[:20],
                                      "w": max(1, len(e.sites)), "incoming": True})

        if group == "auto":
            group = "class" if scope.startswith("file:") else ("file" if len(core_set) <= 350 else "none")
        compounds: dict[str, dict] = {}
        for nid in core_set:
            n = g.nodes[nid]
            parent = None
            if group == "file":
                parent = f"grp:{n.path}"
                if parent not in compounds:
                    compounds[parent] = {"id": parent, "label": n.path, "kind": "group", "compound": True,
                                         "path": n.path, "drill": f"file:{n.path}"}
            elif group == "class" and n.kind == "method" and n.parent:
                parent = f"grp:{n.parent}"
                if parent not in compounds:
                    c = g.nodes[n.parent]
                    compounds[parent] = {"id": parent, "label": f"class {c.name}", "kind": "classgroup",
                                         "compound": True, "path": c.path, "line": c.line, "ref": c.id}
            nodes[nid] = self._node(nid, parent=parent)
        for nid in ghosts:
            if nid not in nodes:
                nodes[nid] = self._node(nid, ghost=g.nodes[nid].kind != "external")
        self._number([e for e in edges if not e.get("incoming")])
        for e in edges:
            e.pop("seqs", None)
        return {"nodes": list(compounds.values()) + list(nodes.values()), "edges": edges,
                "meta": {"lod": "symbol", "core": len(core_set), "group": group}}

    def _collapse_calls(self, scope: str, core: set[str], max_nodes: int) -> dict:
        files = {self.g.nodes[n].path for n in core}
        if len(files) > max_nodes:
            return self._folder_aggregate(scope, max_nodes, source="calls",
                                          message=f"{len(core):,} functions in {len(files):,} files — collapsed to folders")
        w: dict[tuple[str, str], int] = defaultdict(int)
        for nid in core:
            sp = self.g.nodes[nid].path
            for e in self.out_calls.get(nid, ()):
                dp = self.g.nodes[e.dst].path
                if dp and dp != sp and dp in files:
                    w[(sp, dp)] += len(e.sites) or 1
        counts: dict[str, int] = defaultdict(int)
        for nid in core:
            counts[self.g.nodes[nid].path] += 1
        nodes = [self._file_node(p, agg=counts[p]) for p in files]
        edges = [{"id": f"f:{a}>f:{b}", "source": f"f:{a}", "target": f"f:{b}", "kind": "calls", "w": c}
                 for (a, b), c in w.items()]
        return {"nodes": nodes, "edges": edges,
                "meta": {"lod": "file", "core": len(core),
                         "message": f"{len(core):,} functions — collapsed to {len(files):,} files. "
                                    f"Double-click a file to expand it."}}

    # ================================================================== focus (ego) view
    def focus_view(self, nid: str, direction: str, depth: int, ext: bool, builtins: bool,
                   max_nodes: int) -> dict:
        g = self.g
        if nid not in g.nodes:
            return {"nodes": [], "edges": [], "meta": {"error": "unknown node"}}

        def ok(x: str) -> bool:
            n = g.nodes[x]
            if n.kind == "external":
                return builtins if n.info.get("builtin") else ext
            return True

        seen = {nid: 0}
        q = deque([nid])
        edges: dict[str, dict] = {}
        truncated = False
        while q:
            cur = q.popleft()
            dcur = seen[cur]
            if dcur >= depth:
                continue
            nbrs = []
            if direction in ("out", "both"):
                nbrs += [(e, e.dst) for e in self.out_calls.get(cur, ()) if e.kind != "ref" or dcur == 0]
            if direction in ("in", "both"):
                nbrs += [(e, e.src) for e in self.in_calls.get(cur, ())]
            for e, other in nbrs:
                if not ok(other):
                    continue
                if other not in seen:
                    if len(seen) >= max_nodes:
                        truncated = True
                        continue
                    seen[other] = dcur + 1
                    if g.nodes[other].kind != "external":
                        q.append(other)
                eid = f"{e.src}>{e.dst}>{e.kind}"
                edges[eid] = {"id": eid, "source": e.src, "target": e.dst, "kind": e.kind,
                              "seqs": list(e.seqs), "sites": e.sites[:20], "w": max(1, len(e.sites))}
        nodes = []
        for x, dist in seen.items():
            d = self._node(x)
            d["dist"] = dist
            if x == nid:
                d["root"] = True
            nodes.append(d)
        el = list(edges.values())
        self._number(el)
        return {"nodes": nodes, "edges": el,
                "meta": {"lod": "symbol", "focus": nid, "truncated": truncated,
                         "message": "Graph truncated — raise the node limit to see more." if truncated else None}}

    # ================================================================== classes view
    def classes_view(self, scope: str, ext: bool, context: bool, group: str, max_nodes: int) -> dict:
        g = self.g
        core = {nid for nid, n in g.nodes.items() if n.kind == "class" and _in_scope(n.path, scope)}
        if len(core) > max_nodes:
            files = {g.nodes[c].path for c in core}
            if len(files) > max_nodes:
                return self._folder_aggregate(scope, max_nodes, source="classes",
                                              message=f"{len(core):,} classes — collapsed to folders")
            w: dict[tuple[str, str], int] = defaultdict(int)
            for (a, b, k), c in g.class_edges.items():
                if a in core and b in g.nodes and g.nodes[b].path and g.nodes[b].path in files:
                    pa, pb = g.nodes[a].path, g.nodes[b].path
                    if pa != pb:
                        w[(pa, pb)] += c
            counts = defaultdict(int)
            for c in core:
                counts[g.nodes[c].path] += 1
            return {"nodes": [self._file_node(p, agg=counts[p]) for p in files],
                    "edges": [{"id": f"f:{a}>f:{b}", "source": f"f:{a}", "target": f"f:{b}", "kind": "classdep", "w": c}
                              for (a, b), c in w.items()],
                    "meta": {"lod": "file", "message": f"{len(core):,} classes — collapsed to files. Double-click to expand."}}

        nodes: dict[str, dict] = {}
        edges = []
        ghosts = set()
        touching = [(c0, b, k, w) for c0 in core for b, k, w in self.class_out.get(c0, ())]
        if context:
            touching += [(a, c0, k, w) for c0 in core for a, k, w in self.class_in.get(c0, ()) if a not in core]
        for a, b, k, c in touching:
            if a not in core and not (context and b in core):
                continue
            bn = g.nodes.get(b)
            if bn is None:
                continue
            if bn.kind == "external" and not ext:
                continue
            if b not in core and bn.kind != "external" and not context:
                continue
            if a not in core and not context:
                continue
            for x in (a, b):
                if x not in core:
                    ghosts.add(x)
            edges.append({"id": f"{a}>{b}>{k}", "source": a, "target": b, "kind": k, "w": c})
        if group == "auto":
            group = "file" if (not scope.startswith("file:") and len(core) <= 300) else "none"
        compounds = {}
        for nid in core:
            n = g.nodes[nid]
            parent = None
            if group == "file":
                parent = f"grp:{n.path}"
                compounds.setdefault(parent, {"id": parent, "label": n.path, "kind": "group", "compound": True,
                                              "path": n.path, "drill": f"file:{n.path}"})
            d = self._node(nid, parent=parent)
            d["methods"] = sum(1 for m in self.members.get(nid, ()) if g.nodes[m].kind == "method")
            bases = [g.nodes[b].name for b, k, _ in self.class_out.get(nid, ()) if k == "inherits"]
            if bases:
                d["bases"] = bases
            nodes[nid] = d
        for x in ghosts:
            nodes[x] = self._node(x, ghost=g.nodes[x].kind != "external")
        return {"nodes": list(compounds.values()) + list(nodes.values()), "edges": edges,
                "meta": {"lod": "symbol", "core": len(core), "group": group}}

    # ================================================================== modules view
    def modules_view(self, scope: str, ext: bool, context: bool, group: str, max_nodes: int) -> dict:
        g = self.g
        files = {p for p in g.files if _in_scope(p, scope)}
        if len(files) > max_nodes:
            return self._folder_aggregate(scope, max_nodes, source="modules",
                                          message=f"{len(files):,} modules — collapsed to folders. Double-click to expand.")
        nodes: dict[str, dict] = {}
        edges = []
        ghosts = set()
        for (a, b), d in g.module_edges.items():
            ina, inb = a in files, b in files
            if not (ina or (context and inb)):
                continue
            if not (ina and inb) and not context:
                continue
            for p, inside in ((a, ina), (b, inb)):
                if not inside:
                    ghosts.add(p)
            cyc = a in self.cycle_of and self.cycle_of.get(a) == self.cycle_of.get(b) and not d["lazy"]
            edges.append({"id": f"f:{a}>f:{b}", "source": f"f:{a}", "target": f"f:{b}", "kind": "import",
                          "w": len(d["lines"]), "names": d["names"][:12], "lines": d["lines"][:12],
                          "lazy": d["lazy"], "cycle": cyc})
        if ext:
            pk: dict[str, int] = defaultdict(int)
            for p in files:
                for pkg in g.files[p].ext_imports:
                    pk[pkg] += 1
                    edges.append({"id": f"f:{p}>pkg:{pkg}", "source": f"f:{p}", "target": f"pkg:{pkg}",
                                  "kind": "extimport", "w": 1})
            for pkg, c in pk.items():
                nodes[f"pkg:{pkg}"] = {"id": f"pkg:{pkg}", "label": pkg, "kind": "package", "n": c}
        if group == "auto":
            group = "folder" if len(files) <= 150 else "none"
        compounds: dict[str, dict] = {}
        root = scope.partition(":")[2] if scope.startswith("folder:") else ""

        def folder_parent(path: str) -> str | None:
            """Nested folder compounds from the scope root down to the file's directory."""
            if group != "folder":
                return None
            d = posixpath.dirname(path)
            if not d or d == root:
                return None
            cur = d
            while cur and cur != root:
                did = f"d:{cur}"
                if did not in compounds:
                    up = posixpath.dirname(cur)
                    compounds[did] = self._dir_node(cur, parent=f"d:{up}" if up and up != root else None,
                                                    compound=True)
                cur = posixpath.dirname(cur)
            return f"d:{d}"

        for p in files:
            nodes[f"f:{p}"] = self._file_node(p, parent=folder_parent(p))
        for p in ghosts:
            nodes[f"f:{p}"] = self._file_node(p, ghost=True)
        return {"nodes": list(compounds.values()) + list(nodes.values()), "edges": edges,
                "meta": {"lod": "file", "core": len(files), "group": group,
                         "cycles": [c for c in self.cycles if any(x in files for x in c)][:20]}}

    # ================================================================== folders view
    def _bucket(self, path: str, root: str, depth: int) -> str:
        rel = path[len(root) + 1:] if root else path
        parts = rel.split("/")
        if len(parts) == 1:
            return f"f:{path}"                       # file directly inside the scope folder
        pre = "/".join(parts[:min(depth, len(parts) - 1)])
        return f"d:{root}/{pre}" if root else f"d:{pre}"

    def folders_view(self, scope: str, depth: int, context: bool, max_nodes: int) -> dict:
        return self._folder_aggregate(scope, max_nodes, source="modules", depth=depth, context=context)

    def _folder_aggregate(self, scope: str, max_nodes: int, source: str, depth: int = 1,
                          context: bool = True, message: str | None = None) -> dict:
        g = self.g
        kind, _, root = scope.partition(":")
        if kind == "file":
            root = posixpath.dirname(root)
        if kind == "global":
            root = ""
        files = [p for p in g.files if _in_scope(p, f"folder:{root}" if root else "global")]
        # descend through single-child folder chains ("repo/Lib/..." -> "Lib/")
        while files:
            firsts = {(p[len(root) + 1:] if root else p).split("/", 1)[0] for p in files}
            if len(firsts) != 1 or all("/" not in (p[len(root) + 1:] if root else p) for p in files):
                break
            only = next(iter(firsts))
            root = f"{root}/{only}" if root else only

        def count(dep: int) -> int:
            return len({self._bucket(p, root, dep) for p in files})
        # shrink until it fits, or grow while the picture is too coarse to be useful
        while depth > 1 and count(depth) > max_nodes:
            depth -= 1
        while depth < 6 and count(depth) < 14 and count(depth + 1) <= max(40, max_nodes // 4) \
                and count(depth + 1) > count(depth):
            depth += 1
        buckets = {p: self._bucket(p, root, depth) for p in files}

        def bucket_any(p: str) -> str:
            b = buckets.get(p)
            if b:
                return b
            # outside the scope: aggregate at the first folder where the target diverges from root
            d = posixpath.dirname(p)
            if not d:
                return f"f:{p}"
            common = posixpath.commonpath([root, d]) if root else ""
            first = d[len(common):].lstrip("/").split("/", 1)[0]
            return f"d:{posixpath.join(common, first)}" if first else f"d:{d}"

        w: dict[tuple[str, str], int] = defaultdict(int)
        if source == "calls":
            for e in g.call_edges:
                sp, dp = g.nodes[e.src].path, g.nodes[e.dst].path
                if sp in buckets and dp and (dp in buckets or context):
                    a, b = buckets[sp], bucket_any(dp)
                    if a != b:
                        w[(a, b)] += len(e.sites) or 1
        elif source == "classes":
            for (a0, b0, k), c in g.class_edges.items():
                sp, dp = g.nodes[a0].path, g.nodes[b0].path if b0 in g.nodes else ""
                if sp in buckets and dp and (dp in buckets or context):
                    a, b = buckets[sp], bucket_any(dp)
                    if a != b:
                        w[(a, b)] += c
        else:
            for (sp, dp), d in g.module_edges.items():
                if sp in buckets and (dp in buckets or context):
                    a, b = buckets[sp], bucket_any(dp)
                    if a != b:
                        w[(a, b)] += len(d["lines"])
        inside = set(buckets.values())
        stats: dict[str, dict] = defaultdict(lambda: {"files": 0, "loc": 0})
        for p, b in buckets.items():
            stats[b]["files"] += 1
            stats[b]["loc"] += g.files[p].loc
        nodes = []
        for b in inside | {x for ab in w for x in ab}:
            ghost = b not in inside
            if b.startswith("f:"):
                nodes.append(self._file_node(b[2:], ghost=ghost))
            else:
                nd = self._dir_node(b[2:], ghost=ghost)
                if not ghost:
                    nd.update(stats[b])
                nodes.append(nd)
        # cycles at folder level
        adj = defaultdict(set)
        for (a, b) in w:
            adj[a].add(b)
        cyc_nodes = {x for comp in _tarjan_scc(adj) for x in comp}
        edges = [{"id": f"{a}>{b}", "source": a, "target": b, "kind": "dep", "w": c,
                  "cycle": a in cyc_nodes and b in cyc_nodes} for (a, b), c in w.items()]
        return {"nodes": nodes, "edges": edges,
                "meta": {"lod": "folder", "depth": depth, "root": root, "message": message}}

    # ================================================================== details / search / summary
    def node_detail(self, nid: str) -> dict:
        g = self.g
        if nid.startswith("f:"):
            path = nid[2:]
            fi = g.files.get(path)
            syms = [self._node(x) for x in self.by_file.get(path, ()) if g.nodes[x].kind != "scope"]
            imports_out = [{"path": b, **{k: d[k] for k in ("names", "lines", "lazy")}}
                           for b, d in self.mod_out.get(path, ())]
            imports_in = [{"path": a, "lines": d["lines"][:5]} for a, d in self.mod_in.get(path, ())][:500]
            return {"kind": "file", "path": path, "module": fi.module if fi else None, "loc": fi.loc if fi else 0,
                    "error": fi.error if fi else None, "symbols": syms, "imports": imports_out,
                    "imported_by": imports_in, "external": fi.ext_imports if fi else [],
                    "cycle": self.cycles[self.cycle_of[path]] if path in self.cycle_of else None}
        n = g.nodes.get(nid)
        if n is None:
            return {"error": "not found"}
        d = self._node(nid)
        d["info"] = n.info
        seq = []
        for s, expr, dst, code, line, col, el, ec in g.sequences.get(nid, ()):
            row = {"seq": s, "expr": expr, "res": code, "line": line, "col": col, "end_line": el, "end_col": ec}
            if dst:
                t = g.nodes[dst]
                row.update(target=dst, label=t.name if t.kind != "method" else
                           f"{g.nodes[t.parent].name}.{t.name}" if t.parent else t.name,
                           tpath=t.path, tline=t.line, tkind=t.kind)
            seq.append(row)
        d["sequence"] = seq
        d["callers"] = [{"id": e.src, "label": g.nodes[e.src].name, "path": g.nodes[e.src].path,
                         "kind": e.kind, "sites": e.sites[:10]} for e in self.in_calls.get(nid, ())][:300]
        if n.kind == "class":
            d["members"] = [self._node(m) for m in self.members.get(nid, ())]
            d["relations"] = [{"target": b, "label": g.nodes[b].name, "kind": k}
                              for b, k, _ in self.class_out.get(nid, ())] + \
                             [{"source": a, "label": g.nodes[a].name, "kind": k, "incoming": True}
                              for a, k, _ in self.class_in.get(nid, ())][:300]
        return d

    def node_at(self, path: str, line: int) -> dict:
        """Innermost function/method/class whose span contains `line` (editor cursor -> graph)."""
        best = None
        for nid in self.by_file.get(path, ()):
            n = self.g.nodes[nid]
            if n.kind in ("function", "method", "class") and n.line <= line <= n.end:
                if best is None or (n.end - n.line) < (best.end - best.line):
                    best = n
        if best is None:
            mod = f"{path}::<module>"
            return {"id": mod if mod in self.g.nodes else f"f:{path}", "kind": "file"}
        return {"id": best.id, "kind": best.kind, "path": path, "line": best.line}

    def search(self, q: str, limit: int = 40) -> list[dict]:
        q = q.strip().lower()
        if not q:
            return []
        scored = []
        for name, fqn, nid in self._search:
            if name == q:
                s = 0
            elif name.startswith(q):
                s = 1
            elif q in name:
                s = 2
            elif q in fqn:
                s = 3
            else:
                continue
            scored.append((s, len(fqn), nid))
        scored.sort()
        out = [self._node(nid) for _, _, nid in scored[:limit]]
        if len(out) < limit:
            for p in self.g.files:
                if q in p.lower():
                    out.append({"id": f"f:{p}", "label": posixpath.basename(p), "kind": "file", "path": p, "line": 1})
                    if len(out) >= limit:
                        break
        return out

    def summary(self) -> dict:
        g = self.g
        top = sorted(((len(v), k) for k, v in self.in_calls.items() if g.nodes[k].kind != "external"),
                     reverse=True)[:15]
        biggest = sorted(g.files.values(), key=lambda f: f.loc, reverse=True)[:10]
        ext = defaultdict(int)
        for f in g.files.values():
            for p in f.ext_imports:
                ext[p] += 1
        return {
            "meta": self.meta, "stats": g.stats,
            "hubs": [{"id": k, "label": g.nodes[k].name, "path": g.nodes[k].path, "callers": c} for c, k in top],
            "largest": [{"path": f.path, "loc": f.loc} for f in biggest],
            "cycles": [{"size": len(c), "files": c[:12]} for c in self.cycles[:10]],
            "errors": [{"path": f.path, **f.error} for f in g.files.values() if f.error][:100],
            "entries": [f.path for f in g.files.values() if f.entry][:50],
            "external": sorted(ext.items(), key=lambda x: -x[1])[:30],
        }
