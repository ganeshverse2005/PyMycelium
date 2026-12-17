"""Cross-file linker: turns per-file facts into a resolved project graph.

Resolution model (a deliberately small, fast abstract interpreter):

Targets
    ("sym", node_id)     a class / function / method defined in the project
    ("inst", class_id)   an instance of a project class
    ("super", class_id)  the proxy returned by super() inside class_id
    ("mod", key)         a project module (file path) or namespace dir ("pkg/")
    ("ext", dotted)      something outside the project (stdlib, third party, builtins)

Name lookup follows Python scoping: self/cls -> enclosing function scopes (locals, annotated
params, nested defs, function-level imports; class bodies are skipped) -> module namespace
(defs, imports, star-imports, typed globals) -> builtins. Unannotated parameters shadow
globals and resolve to "unknown", never to a wrong global.

Attribute lookup walks a C3-like MRO for project classes, falls back to instance attribute
types learned from ``self.x = Foo()`` / annotations, then to external base classes
(``class Net(nn.Module)`` -> ``self.parameters()`` is ``torch.nn.Module.parameters``).

All lookups are memoised; recursion is guarded, so cyclic imports or self-referential
aliases cannot hang the linker.
"""
from __future__ import annotations

import builtins
import posixpath
from collections import defaultdict
from typing import Callable

from .extractor import MODULE_SCOPE
from .model import CallEdge, FileInfo, Node, ProjectGraph, clean_ext
from .modules import ModuleIndex

_BUILTINS = set(dir(builtins))
_MAX_DEPTH = 12
Target = tuple


class _Ctx:
    __slots__ = ("path", "chain", "cls", "first", "mk", "key")

    def __init__(self, path: str, chain: list[str], cls: str | None, first: str | None, mk: str | None):
        self.path = path
        self.chain = chain          # function scope keys, innermost first (class scopes excluded)
        self.cls = cls              # owning class node id (for self / cls / super)
        self.first = first
        self.mk = mk
        self.key = (path, chain[0] if chain else MODULE_SCOPE)


class Linker:
    def __init__(self, project_id: str, facts: dict[str, dict], progress: Callable[[str, int, int], None] | None = None):
        self.pid = project_id
        self.facts = facts
        self.progress = progress or (lambda *a: None)
        self.mi = ModuleIndex(list(facts))
        self.nodes: dict[str, Node] = {}
        self.defs: dict[str, dict[str, dict]] = {}           # path -> qual -> def
        self.scope_args: dict[tuple[str, str], set[str]] = {}
        self.class_bases: dict[str, list[Target]] = {}
        self.class_members: dict[str, dict[str, str]] = {}   # class id -> name -> member node id
        self._mro: dict[str, list[str]] = {}
        self._ns: dict[str, dict[str, tuple]] = {}           # path -> top-level bindings
        self._stars: dict[str, list[str]] = {}
        self._local_imports: dict[tuple[str, str], dict[str, tuple]] = {}
        self._bind_cache: dict[tuple[str, str], Target | None] = {}
        self._in_progress: set = set()
        self._expr_cache: dict[tuple, Target | None] = {}
        self._depth = 0

    # ================================================================== phase 1: symbols
    def _index_symbols(self) -> None:
        for path, f in self.facts.items():
            mod = self.mi.module_name(path)
            self.defs[path] = {d["q"]: d for d in f.get("defs", ())}
            for d in f.get("defs", ()):
                q = d["q"]
                nid = f"{path}::{q}"
                parent = f"{path}::{d['p']}" if d["p"] else None
                kind = d["k"]
                info = {k: d[k] for k in ("args", "dec", "async", "bases", "mk", "ret", "meta") if d.get(k)}
                self.nodes[nid] = Node(nid, kind, d["n"], q, f"{mod}.{q.split('#')[0]}", path,
                                       d["l"], d["e"], parent, d.get("doc"), info)
                if d["k"] != "class":
                    self.scope_args[(path, q)] = {a.lstrip("*") for a in d.get("args", ())}
                if parent and kind == "method":
                    self.class_members.setdefault(parent, {})[d["n"]] = nid
                elif parent and d["k"] == "class" and self.defs[path].get(d["p"], {}).get("k") == "class":
                    self.class_members.setdefault(parent, {})[d["n"]] = nid      # nested class
            # pseudo node holding module-level calls
            if f.get("scopes", {}).get(MODULE_SCOPE, {}).get("calls"):
                nid = f"{path}::{MODULE_SCOPE}"
                self.nodes[nid] = Node(nid, "scope", posixpath.basename(path), MODULE_SCOPE,
                                       mod, path, 1, f.get("loc", 1), None, f.get("doc"), {})

    # ================================================================== phase 2: namespaces
    def _import_binding(self, path: str, imp: dict) -> list[tuple[str, tuple]]:
        if imp["k"] == "import":
            mod = imp["mod"]
            if imp["as"]:
                key = self.mi.resolve_absolute(mod, path)
                return [(imp["as"], ("mod", key) if key else ("ext", mod))]
            top = mod.split(".", 1)[0]
            key = self.mi.resolve_absolute(top, path)
            return [(top, ("mod", key) if key else ("ext", top))]
        lvl, mod, name = imp.get("lvl", 0), imp["mod"], imp["name"]
        key = self.mi.resolve_relative(mod, lvl, path) if lvl else self.mi.resolve_absolute(mod, path)
        if name == "*":
            if key:
                self._stars.setdefault(path, []).append(key)
            return []
        bound = imp["as"] or name
        if key:
            return [(bound, ("from", key, name, f"{mod}.{name}"))]
        if lvl:
            return [(bound, ("unresolved",))]
        return [(bound, ("ext", f"{mod}.{name}" if mod else name))]

    def _build_namespaces(self) -> None:
        for path, f in self.facts.items():
            ns: dict[str, tuple] = {}
            mscope = f.get("scopes", {}).get(MODULE_SCOPE, {})
            for name, t in mscope.get("vars", {}).items():
                ns[name] = ("var", t)
            for imp in f.get("imports", ()):
                for name, b in self._import_binding(path, imp):
                    if imp["scope"] == MODULE_SCOPE:
                        ns[name] = b
                    else:
                        self._local_imports.setdefault((path, imp["scope"]), {})[name] = b
            for d in f.get("defs", ()):
                if not d["p"]:
                    ns[d["n"]] = ("sym", f"{path}::{d['q']}")
            self._ns[path] = ns

    def _resolve_binding(self, b: tuple, path: str, scope: str = MODULE_SCOPE) -> Target | None:
        kind = b[0]
        if kind in ("sym", "mod", "ext"):
            return b
        if kind == "from":
            _, key, name, ext = b
            r = self._module_attr(key, name)
            return r
        if kind == "var":
            return self._resolve_type(b[1], self._ctx_for_scope(path, scope))
        return None

    def _ns_lookup(self, path: str, name: str) -> Target | None:
        ck = (path, name)
        if ck in self._bind_cache:
            return self._bind_cache[ck]
        if ck in self._in_progress:
            return None
        self._in_progress.add(ck)
        try:
            b = self._ns.get(path, {}).get(name)
            r = self._resolve_binding(b, path) if b else None
            if r is None and b is None:
                for star in self._stars.get(path, ()):
                    r = self._module_attr(star, name)
                    if r is not None:
                        break
        finally:
            self._in_progress.discard(ck)
        self._bind_cache[ck] = r
        return r

    def _module_attr(self, key: str, name: str) -> Target | None:
        if key.endswith(".py"):
            r = self._ns_lookup(key, name)
            if r is not None:
                return r
        sub = self.mi.submodule(key, name)
        return ("mod", sub) if sub else None

    # ================================================================== classes
    def _ctx_for_scope(self, path: str, scope: str) -> _Ctx:
        """Build the lookup context for a scope key ('<module>', 'A', 'A.f', 'f.g'...)."""
        defs = self.defs.get(path, {})
        sc = self.facts[path].get("scopes", {}).get(scope, {})
        chain: list[str] = []
        q = scope
        while q and q != MODULE_SCOPE:
            d = defs.get(q)
            if d is None:
                break
            if d["k"] != "class":
                chain.append(q)
            q = d["p"]
        cls = sc.get("cls")
        return _Ctx(path, chain, f"{path}::{cls}" if cls else None, sc.get("first"), sc.get("mk"))

    def _resolve_classes(self) -> None:
        for nid, n in self.nodes.items():
            if n.kind != "class":
                continue
            d = self.defs[n.path][n.qual]
            ctx = self._ctx_for_scope(n.path, d["p"] or MODULE_SCOPE)
            bases = []
            for b in d.get("bases", ()):
                if b in ("object", "?"):
                    continue
                try:
                    t = self._resolve_dotted(b, ctx)
                except RecursionError:
                    t = None
                bases.append(t if t else ("unresolved", b))
            self.class_bases[nid] = bases

    def mro(self, cid: str) -> list[str]:
        r = self._mro.get(cid)
        if r is not None:
            return r
        self._mro[cid] = [cid]                       # cycle guard
        out = [cid]
        for b in self.class_bases.get(cid, ()):
            if b[0] == "sym" and self.nodes.get(b[1], None) and self.nodes[b[1]].kind == "class":
                for c in self.mro(b[1]):
                    if c not in out:
                        out.append(c)
        self._mro[cid] = out
        return out

    def _ext_base(self, cid: str) -> str | None:
        for c in self.mro(cid):
            for b in self.class_bases.get(c, ()):
                if b[0] == "ext":
                    return b[1]
        return None

    def _class_lookup(self, cid: str, name: str, instance: bool, skip_first: bool = False) -> Target | None:
        chain = self.mro(cid)[1 if skip_first else 0:]
        for c in chain:
            m = self.class_members.get(c, {}).get(name)
            if m:
                return ("sym", m)
        for c in chain:
            n = self.nodes[c]
            a = self.facts[n.path].get("attrs", {}).get(n.qual, {}).get(name)
            if a:
                return self._resolve_type(a[0], self._ctx_for_scope(n.path, a[1]))
        eb = self._ext_base(cid)
        if eb:
            return ("ext", f"{eb}.{name}")
        return None

    # ================================================================== expression evaluation
    def _lookup_name(self, name: str, ctx: _Ctx) -> Target | None:
        if ctx.cls and ctx.first and name == ctx.first:
            return ("sym", ctx.cls) if ctx.mk == "class" else ("inst", ctx.cls)
        if name.startswith("<"):                                        # literal: <str>, <list>
            return ("ext", f"{name}()")
        path = ctx.path
        for scope in ctx.chain:
            sc = self.facts[path]["scopes"].get(scope, {})
            t = sc.get("vars", {}).get(name) or sc.get("params", {}).get(name)
            if t:
                inner = _Ctx(path, ctx.chain, ctx.cls, ctx.first, ctx.mk)
                return self._resolve_type(t, inner, exclude=(scope, name))
            nested = self.defs[path].get(f"{scope}.{name}")
            if nested:
                return ("sym", f"{path}::{nested['q']}")
            li = self._local_imports.get((path, scope), {}).get(name)
            if li:
                return self._resolve_binding(li, path, scope)
            if name in self.scope_args.get((path, scope), ()):
                return None                                             # unannotated param shadows globals
        r = self._ns_lookup(path, name)
        if r is not None:
            return r
        if name in self._ns.get(path, {}):
            return None
        if name in _BUILTINS:
            return ("ext", f"builtins.{name}")
        return None

    def _resolve_type(self, texpr: str, ctx: _Ctx, exclude: tuple | None = None) -> Target | None:
        if "|" in texpr:
            for alt in texpr.split("|"):
                r = self._resolve_type(alt, ctx, exclude)
                if r is not None:
                    return r
            return None
        guard = (ctx.path, texpr, exclude)
        if guard in self._in_progress or self._depth > _MAX_DEPTH:
            return None
        self._in_progress.add(guard)
        self._depth += 1
        try:
            kind, expr = texpr[0], texpr[2:]
            if exclude:     # resolve against outer scopes to avoid `x = x.foo()` self-reference loops
                ctx = _Ctx(ctx.path, [s for s in ctx.chain if s != exclude[0]] if expr.split(".")[0] == exclude[1]
                           else ctx.chain, ctx.cls, ctx.first, ctx.mk)
            t = self._resolve_dotted(expr, ctx)
            if kind == "i":
                if t and t[0] == "sym" and self.nodes[t[1]].kind == "class":
                    return ("inst", t[1])
                if t and t[0] == "ext":
                    return ("ext", t[1] + "()") if not t[1].endswith("()") else t
                return None
            if kind == "c":
                return self._call_result(t)
            return t
        finally:
            self._depth -= 1
            self._in_progress.discard(guard)

    def _call_result(self, t: Target | None) -> Target | None:
        if t is None:
            return None
        k = t[0]
        if k == "sym":
            n = self.nodes[t[1]]
            if n.kind == "class":
                return ("inst", t[1])
            ret = n.info.get("ret")
            if ret:
                return self._resolve_type(f"i:{ret}", self._ctx_for_scope(n.path, n.qual))
            return None
        if k == "ext":
            return ("ext", t[1] + "()")
        if k == "inst":
            m = self._class_lookup(t[1], "__call__", True)
            return self._call_result(m) if m and m[0] == "sym" else None
        return None

    def _get_attr(self, t: Target | None, name: str) -> Target | None:
        if t is None:
            return None
        k = t[0]
        if k == "mod":
            return self._module_attr(t[1], name)
        if k == "inst":
            return self._class_lookup(t[1], name, True)
        if k == "sym":
            n = self.nodes[t[1]]
            return self._class_lookup(t[1], name, False) if n.kind == "class" else None
        if k == "super":
            return self._class_lookup(t[1], name, True, skip_first=True)
        if k == "ext":
            return ("ext", f"{t[1]}.{name}")
        return None

    def _resolve_dotted(self, expr: str, ctx: _Ctx) -> Target | None:
        if not expr or expr[0] == "?":
            return None
        segs = expr.split(".")
        head = segs[0]
        if head == "super()":
            cur = ("super", ctx.cls) if ctx.cls else None
        elif head.endswith("()"):
            cur = self._call_result(self._lookup_name(head[:-2], ctx))
        else:
            cur = self._lookup_name(head, ctx)
        for seg in segs[1:]:
            if cur is None:
                return None
            if seg.endswith("()"):
                cur = self._call_result(self._get_attr(cur, seg[:-2]))
            else:
                cur = self._get_attr(cur, seg)
        return cur

    def resolve_call(self, expr: str, ctx: _Ctx) -> Target | None:
        ck = (ctx.key, expr)
        if ck in self._expr_cache:
            return self._expr_cache[ck]
        r = self._resolve_dotted(expr, ctx)
        self._expr_cache[ck] = r
        return r

    # ================================================================== phase 3: edges
    def _ext_node(self, dotted: str) -> str:
        name = clean_ext(dotted)
        builtin = name.startswith("builtins.") or name.split(".", 1)[0] in ("str", "list", "dict", "set",
                                                                            "bytes", "int", "float", "tuple")
        if name.startswith("builtins."):
            name = name[9:]
        nid = f"ext:{name}"
        if nid not in self.nodes:
            self.nodes[nid] = Node(nid, "external", name.rsplit(".", 1)[-1] if not builtin else name,
                                   "", name, "", info={"builtin": builtin, "pkg": name.split(".", 1)[0]})
        return nid

    def _call_target(self, t: Target | None) -> tuple[str | None, str, str]:
        """-> (node id, class code, edge kind)."""
        if t is None:
            return None, "u", "call"
        k = t[0]
        if k == "sym":
            n = self.nodes[t[1]]
            if n.kind == "class":
                init = self._class_lookup(t[1], "__init__", True)
                if init and init[0] == "sym":
                    return init[1], "p", "init"
                return t[1], "p", "init"
            return t[1], "p", "call"
        if k == "inst":
            m = self._class_lookup(t[1], "__call__", True)
            if m and m[0] == "sym":
                return m[1], "p", "call"
            return None, "u", "call"
        if k == "ext":
            nid = self._ext_node(t[1])
            return nid, ("b" if self.nodes[nid].info.get("builtin") else "e"), "call"
        return None, "u", "call"

    # ================================================================== occurrence index
    @staticmethod
    def occ_key(t: Target | None) -> str | None:
        """Stable key for 'the thing this expression refers to'."""
        if t is None:
            return None
        k = t[0]
        if k == "sym":
            return t[1]
        if k == "ext":
            name = clean_ext(t[1])
            if name.startswith("builtins."):
                name = name[9:]
            return f"ext:{name}" if name and name[0] not in "?<" else None
        if k == "mod":
            return f"mod:{t[1]}"
        return None

    def _import_occurrences(self, occ: dict[str, list[list]]) -> None:
        for path, f in self.facts.items():
            seen: set[tuple[str, int]] = set()
            for imp in f.get("imports", ()):
                src = f"{path}::{imp['scope']}" if f"{path}::{imp['scope']}" in self.nodes else f"f:{path}"
                keys: list[str] = []
                if imp["k"] == "import":
                    key = self.mi.resolve_absolute(imp["mod"], path)
                    keys.append(f"mod:{key}" if key else f"ext:{imp['mod']}")
                else:
                    lvl = imp.get("lvl", 0)
                    key = (self.mi.resolve_relative(imp["mod"], lvl, path) if lvl
                           else self.mi.resolve_absolute(imp["mod"], path))
                    if key:
                        keys.append(f"mod:{key}")
                        if imp["name"] != "*":
                            try:
                                t = self._module_attr(key, imp["name"])
                            except RecursionError:
                                t = None
                            k2 = self.occ_key(t)
                            if k2 and k2 != keys[0]:
                                keys.append(k2)
                    elif not lvl and imp["mod"]:
                        keys.append(f"ext:{imp['mod']}")
                        if imp["name"] != "*":
                            keys.append(f"ext:{imp['mod']}.{imp['name']}")
                for k in keys:
                    if (k, imp["line"]) not in seen:          # `from m import a, b`: one line, one use of m
                        seen.add((k, imp["line"]))
                        occ[k].append([path, imp["line"], 0, "import", src])

    def _decorator_edges(self, call_edges: dict) -> int:
        n = 0
        for path, f in self.facts.items():
            for d in f.get("defs", ()):
                decl = d.get("decl")
                if not decl:
                    continue
                nid = f"{path}::{d['q']}"
                ctx = self._ctx_for_scope(path, d["p"] or MODULE_SCOPE)   # decorators run in the enclosing scope
                resolved = []
                for expr, is_call, line in decl:
                    try:
                        t = self.resolve_call(expr, ctx)
                    except RecursionError:
                        t = None
                    did = None
                    if t and t[0] == "sym":
                        did = t[1]
                    elif t and t[0] == "ext":
                        did = self._ext_node(t[1])
                    resolved.append({"expr": expr, "call": bool(is_call), "line": line, "id": did})
                    if did and did != nid:
                        key = (did, nid, "decorates")
                        e = call_edges.get(key)
                        if e is None:
                            e = call_edges[key] = CallEdge(did, nid, "decorates")
                        e.sites.append((line, 0))
                self.nodes[nid].info["decos"] = resolved
                n += 1
        return n

    def link(self) -> ProjectGraph:
        total = len(self.facts)
        self.progress("linking: symbols", 0, total)
        self._index_symbols()
        self._build_namespaces()
        self._resolve_classes()

        call_edges: dict[tuple[str, str, str], CallEdge] = {}
        sequences: dict[str, list[list]] = {}
        class_edges: dict[tuple[str, str, str], int] = defaultdict(int)
        occ: dict[str, list[list]] = defaultdict(list)
        n_calls = n_resolved = 0

        for i, (path, f) in enumerate(self.facts.items()):
            if i % 200 == 0:
                self.progress("linking: calls", i, total)
            for scope_key, sc in f.get("scopes", {}).items():
                calls = sc.get("calls")
                refs = sc.get("refs")
                uses = sc.get("uses")
                if not calls and not refs and not uses:
                    continue
                d = self.defs[path].get(scope_key)
                if d is not None and d["k"] == "class":
                    src = f"{path}::{scope_key}"               # class-body calls attributed to the class
                else:
                    src = f"{path}::{scope_key}"
                    if src not in self.nodes:
                        src = f"f:{path}"                  # module scope without calls of its own
                ctx = self._ctx_for_scope(path, scope_key)
                owner_cls = ctx.cls
                seq_rows = []
                for seq, expr, line, col, el, ec in calls or ():
                    n_calls += 1
                    try:
                        t = self.resolve_call(expr, ctx)
                    except RecursionError:          # absurd re-export / inheritance chains
                        t = None
                    dst, code, ekind = self._call_target(t)
                    if code in ("p", "e", "b"):
                        n_resolved += 1
                    k = self.occ_key(t)
                    if k:
                        occ[k].append([path, line, col, "call", src])
                    if src.startswith("f:"):
                        continue
                    seq_rows.append([seq, expr, dst, code, line, col, el, ec])
                    if dst is None:
                        continue
                    key = (src, dst, ekind)
                    e = call_edges.get(key)
                    if e is None:
                        e = call_edges[key] = CallEdge(src, dst, ekind)
                    e.seqs.append(seq)
                    e.sites.append((line, col))
                    if ekind == "init" and owner_cls:
                        tgt_cls = dst if self.nodes[dst].kind == "class" else self.nodes[dst].parent
                        if tgt_cls and tgt_cls != owner_cls:
                            class_edges[(owner_cls, tgt_cls, "creates")] += 1
                if seq_rows:
                    sequences[src] = seq_rows
                for dotted, line, col, ukind in uses or ():
                    try:
                        t = self.resolve_call(dotted, ctx)
                    except RecursionError:
                        t = None
                    k = self.occ_key(t)
                    if k:
                        occ[k].append([path, line, col, {"d": "decorator", "b": "base"}.get(ukind, "name"), src])
                for expr, line, col in refs or ():
                    try:
                        t = self.resolve_call(expr, ctx)
                    except RecursionError:
                        t = None
                    if t and t[0] == "sym" and t[1] != src and not src.startswith("f:"):
                        key = (src, t[1], "ref")
                        e = call_edges.get(key)
                        if e is None:
                            e = call_edges[key] = CallEdge(src, t[1], "ref")
                        e.sites.append((line, col))

        # decorators: `@log_calls def ping` means ping = log_calls(ping) -> edge log_calls -decorates-> ping
        n_decorated = self._decorator_edges(call_edges)

        # class relations: inheritance, composition (self.x = Foo()), annotated uses
        for cid, bases in self.class_bases.items():
            for b in bases:
                if b[0] == "sym" and self.nodes[b[1]].kind == "class":
                    class_edges[(cid, b[1], "inherits")] += 1
                elif b[0] == "ext":
                    class_edges[(cid, self._ext_node(b[1]), "inherits")] += 1
            n = self.nodes[cid]
            for attr, (texpr, scope) in self.facts[n.path].get("attrs", {}).get(n.qual, {}).items():
                t = self._resolve_type(texpr, self._ctx_for_scope(n.path, scope))
                if t and t[0] == "inst" and t[1] != cid:
                    class_edges[(cid, t[1], "has")] += 1
            for mname, mid in self.class_members.get(cid, {}).items():
                m = self.nodes[mid]
                if m.kind != "method":
                    continue
                sc = self.facts[m.path]["scopes"].get(m.qual, {})
                mctx = self._ctx_for_scope(m.path, m.qual)
                for p, texpr in sc.get("params", {}).items():
                    t = self._resolve_type(texpr, mctx)
                    if t and t[0] == "inst" and t[1] != cid:
                        class_edges[(cid, t[1], "uses")] += 1

        self._import_occurrences(occ)
        module_edges, files = self._module_graph()
        stats = {
            "files_py": total, "classes": sum(1 for n in self.nodes.values() if n.kind == "class"),
            "functions": sum(1 for n in self.nodes.values() if n.kind in ("function", "method")),
            "calls": n_calls, "resolved_calls": n_resolved,
            "parse_errors": sum(1 for fi in files.values() if fi.error),
            "loc": sum(fi.loc for fi in files.values()),
            "import_edges": len(module_edges),
            "occurrences": sum(len(v) for v in occ.values()),
            "decorated": n_decorated,
        }
        self.progress("linking: done", total, total)
        return ProjectGraph(self.pid, self.nodes, files, list(call_edges.values()), sequences,
                            dict(class_edges), module_edges, stats, dict(occ))

    def _module_graph(self) -> tuple[dict, dict]:
        edges: dict[tuple[str, str], dict] = {}
        files: dict[str, FileInfo] = {}
        for path, f in self.facts.items():
            ext: set[str] = set()
            fi = FileInfo(path, self.mi.module_name(path), f.get("loc", 0), f.get("error"), bool(f.get("entry")),
                          f.get("doc"))
            for d in f.get("defs", ()):
                if d["k"] == "class":
                    fi.n_classes += 1
                else:
                    fi.n_functions += 1
            for imp in f.get("imports", ()):
                lazy = imp["scope"] != MODULE_SCOPE
                targets: list[tuple[str, str]] = []
                if imp["k"] == "import":
                    key = self.mi.resolve_absolute(imp["mod"], path)
                    if key:
                        targets.append((key, imp["mod"]))
                    else:
                        ext.add(imp["mod"].split(".", 1)[0])
                else:
                    lvl = imp.get("lvl", 0)
                    key = (self.mi.resolve_relative(imp["mod"], lvl, path) if lvl
                           else self.mi.resolve_absolute(imp["mod"], path))
                    if key:
                        sub = self.mi.submodule(key, imp["name"]) if imp["name"] != "*" else None
                        if sub and sub.endswith(".py") and not (key.endswith(".py") and imp["name"] in self._ns.get(key, {})):
                            targets.append((sub, imp["name"]))
                        elif key.endswith(".py"):
                            targets.append((key, imp["name"]))
                    elif not lvl and imp["mod"]:
                        ext.add(imp["mod"].split(".", 1)[0])
                for key, name in targets:
                    if not key.endswith(".py") or key == path:
                        continue
                    e = edges.get((path, key))
                    if e is None:
                        e = edges[(path, key)] = {"names": [], "lines": [], "lazy": True}
                    if name not in e["names"]:
                        e["names"].append(name)
                    e["lines"].append(imp["line"])
                    e["lazy"] = e["lazy"] and lazy
            fi.ext_imports = sorted(ext)
            files[path] = fi
        return edges, files
