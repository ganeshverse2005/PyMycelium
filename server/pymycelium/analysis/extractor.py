"""Per-file fact extraction (pure function of file *content*).

The output depends only on the bytes of the file, never on its path, so results are cached by
sha256 and reused across repositories, branches and commits. Everything path-dependent
(relative imports, module names, cross-file resolution) happens later in the linker.

Facts produced
--------------
* defs     classes / functions / methods with spans, bases, decorators, params, return annotation
* scopes   for every def (and ``<module>``): ordered call list, local variable "types",
           parameter annotations, function references passed as callbacks
* imports  every import with the scope it occurs in (function-level lazy imports included)
* attrs    instance/class attribute "types" per class (``self.x = Foo()``, dataclass fields)
* uses     every other reference to a name or dotted name (``os.sep``, ``x = helper``, ``@cache``,
           ``class A(Base)``): the raw material of the occurrence index ("where is os used?")

Call ordering
-------------
Calls are numbered in *evaluation order*, not textual order: ``f(g(x), h())`` records
``g`` (1), ``h`` (2), ``f`` (3) — exactly the order Python executes them. Chained calls
``a().b().c()`` record ``a``, ``a().b``, ``a().b().c``. Nested defs/classes are separate
scopes, but their decorators and default values are evaluated in the enclosing scope.

Type expressions (lightweight inference used by the linker)
-----------------------------------------------------------
``i:<expr>`` instance of the type named by <expr>   (from annotations)
``c:<expr>`` result of calling <expr>                (from ``x = Foo(...)``)
``a:<expr>`` alias of <expr>                         (from ``fn = self.method``)
Alternatives are joined with ``|`` (``a:repo|c:Repo`` for ``repo or Repo()``); first that resolves wins.
"""
from __future__ import annotations

import ast
import io
import json
import sys
import tokenize
import zlib

EXTRACTOR_VERSION = 8        # 6: param types from defaults; 7: name uses; 8: decorator details
MODULE_SCOPE = "<module>"

_WRAPPER_TYPES = {"Optional", "Annotated", "ClassVar", "Final", "Required", "NotRequired",
                  "ReadOnly", "typing.Optional", "typing.Annotated", "typing.ClassVar",
                  "typing.Final", "t.Optional"}
_UNION_TYPES = {"Union", "typing.Union", "t.Union"}


# --------------------------------------------------------------------------- helpers
def decode_source(data: bytes) -> str:
    try:
        enc, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
    except SyntaxError:
        enc = "utf-8"
    try:
        return data.decode(enc, errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


def expr_str(node: ast.AST | None) -> str:
    """Render a callee / value expression as a dotted path with ``()`` markers.

    ``self.a.b`` -> "self.a.b";  ``Foo().run`` -> "Foo().run";  ``x[0].y`` -> "?.y"
    """
    if node is None:
        return "?"
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{expr_str(node.value)}.{node.attr}"
    if isinstance(node, ast.Call):
        return f"{expr_str(node.func)}()"
    if isinstance(node, ast.Constant):
        return f"<{type(node.value).__name__}>"
    if isinstance(node, (ast.List, ast.ListComp)):
        return "<list>"
    if isinstance(node, (ast.Dict, ast.DictComp)):
        return "<dict>"
    if isinstance(node, (ast.Set, ast.SetComp)):
        return "<set>"
    if isinstance(node, ast.JoinedStr):
        return "<str>"
    if isinstance(node, ast.Await):
        return expr_str(node.value)
    return "?"


def annot_expr(node: ast.AST | None) -> str | None:
    """Reduce an annotation to the single class it names, or None if it is a container/unknown."""
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):     # forward ref "Foo"
        try:
            return annot_expr(ast.parse(node.value, mode="eval").body)
        except SyntaxError:
            return None
    if isinstance(node, (ast.Name, ast.Attribute)):
        s = expr_str(node)
        return None if "?" in s or s == "None" else s
    if isinstance(node, ast.Subscript):
        head = expr_str(node.value)
        inner = node.slice
        if head in _WRAPPER_TYPES:
            if isinstance(inner, ast.Tuple) and inner.elts:
                inner = inner.elts[0]
            return annot_expr(inner)
        if head in _UNION_TYPES and isinstance(inner, ast.Tuple):
            for e in inner.elts:
                r = annot_expr(e)
                if r:
                    return r
        return None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):      # Foo | None
        return annot_expr(node.left) or annot_expr(node.right)
    return None


def _value_type(value: ast.AST | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, (ast.BoolOp, ast.IfExp)):          # `a or Foo()`, `x if c else Bar()`
        alts = value.values if isinstance(value, ast.BoolOp) else [value.body, value.orelse]
        types = [t for t in map(_value_type, alts) if t]
        return "|".join(dict.fromkeys(types)) or None
    if isinstance(value, ast.Await):
        value = value.value
    if isinstance(value, ast.Call):
        s = expr_str(value.func)
        return None if s.startswith("?") else f"c:{s}"
    if isinstance(value, (ast.Name, ast.Attribute)):
        s = expr_str(value)
        return None if s.startswith("?") else f"a:{s}"
    if isinstance(value, ast.Constant) and value.value is not None:
        return f"i:<{type(value.value).__name__}>"
    if isinstance(value, (ast.List, ast.ListComp)):
        return "i:<list>"
    if isinstance(value, (ast.Dict, ast.DictComp)):
        return "i:<dict>"
    if isinstance(value, ast.JoinedStr):
        return "i:<str>"
    return None


def _docline(node) -> str | None:
    try:
        d = ast.get_docstring(node, clean=True)
    except Exception:
        return None
    if not d:
        return None
    first = d.strip().splitlines()[0].strip()
    return first[:240]


def _decorator_list(node) -> list[list]:
    """[[expr, is_factory_call, line], ...] innermost decorator last, as written."""
    out = []
    for d in node.decorator_list:
        is_call = isinstance(d, ast.Call)
        out.append([expr_str(d.func if is_call else d), is_call, d.lineno])
    return out


# --------------------------------------------------------------------------- extractor
class _Scope:
    __slots__ = ("key", "kind", "calls", "vars", "params", "refs", "first", "cls", "method_kind", "seq",
                 "uses", "stores", "args")

    def __init__(self, key: str, kind: str, cls: str | None = None):
        self.key = key
        self.kind = kind
        self.calls: list[list] = []
        self.vars: dict[str, str] = {}
        self.params: dict[str, str] = {}
        self.refs: list[list] = []
        self.first: str | None = None
        self.cls = cls
        self.method_kind: str | None = None
        self.seq = 0
        self.uses: list[list] = []          # [dotted, line, col, kind]  kind: n name, d decorator, b base
        self.stores: set[str] = set()       # names assigned in this scope (locals)
        self.args: set[str] = set()

    def dump(self) -> dict:
        d: dict = {"calls": self.calls}
        if self.vars:
            d["vars"] = self.vars
        if self.params:
            d["params"] = self.params
        if self.refs:
            d["refs"] = self.refs
        if self.first:
            d["first"] = self.first
        if self.cls:
            d["cls"] = self.cls
        if self.method_kind:
            d["mk"] = self.method_kind
        uses = self._own_uses()
        if uses:
            d["uses"] = uses
        return d

    def _own_uses(self) -> list[list]:
        """Drop references to this function's own locals and parameters: `x` in `x + 1` says
        nothing about the project. Module and class scopes keep everything."""
        if self.kind != "function":
            return self.uses
        local = self.stores | self.args
        out = []
        for u in self.uses:
            root = u[0].split(".", 1)[0]
            if root in local and u[3] == "n":
                continue
            out.append(u)
        return out


class _Extractor:
    def __init__(self) -> None:
        self.defs: list[dict] = []
        self.imports: list[dict] = []
        self.attrs: dict[str, dict[str, list]] = {}
        self.scopes: dict[str, _Scope] = {}
        self._quals: set[str] = set()
        self.entry = False
        self._use_kind = "n"

    # ---- scope helpers
    def _new_qual(self, parent: str, name: str) -> str:
        base = f"{parent}.{name}" if parent else name
        q, i = base, 2
        while q in self._quals:          # redefinitions (property setters, if/else defs, overloads)
            q = f"{base}#{i}"
            i += 1
        self._quals.add(q)
        return q

    # ---- entry
    def run(self, tree: ast.Module) -> None:
        mod = _Scope(MODULE_SCOPE, "module")
        self.scopes[MODULE_SCOPE] = mod
        for stmt in tree.body:
            if isinstance(stmt, ast.If) and self._is_main_guard(stmt.test):
                self.entry = True
            self.walk(stmt, mod, "")

    @staticmethod
    def _is_main_guard(test) -> bool:
        return (isinstance(test, ast.Compare) and isinstance(test.left, ast.Name)
                and test.left.id == "__name__" and len(test.comparators) == 1
                and isinstance(test.comparators[0], ast.Constant)
                and test.comparators[0].value == "__main__")

    # ---- generic walk; `prefix` is the qualname of the enclosing def ('' at module level)
    def walk(self, node: ast.AST, scope: _Scope, prefix: str) -> None:
        t = type(node)
        if t is ast.Call:
            self._call(node, scope, prefix)
        elif t is ast.FunctionDef or t is ast.AsyncFunctionDef:
            self._funcdef(node, scope, prefix)
        elif t is ast.ClassDef:
            self._classdef(node, scope, prefix)
        elif t is ast.Assign:
            self.walk(node.value, scope, prefix)                    # value evaluates first
            for tgt in node.targets:
                self.walk(tgt, scope, prefix)
            vt = _value_type(node.value)
            if vt:
                for tgt in node.targets:
                    self._bind_target(tgt, vt, scope)
        elif t is ast.AnnAssign:
            if node.value is not None:
                self.walk(node.value, scope, prefix)
            ann = annot_expr(node.annotation)
            vt = f"i:{ann}" if ann else _value_type(node.value)
            if vt:
                self._bind_target(node.target, vt, scope)
        elif t is ast.With or t is ast.AsyncWith:
            for item in node.items:
                self.walk(item.context_expr, scope, prefix)
                if item.optional_vars is not None:
                    vt = _value_type(item.context_expr)
                    if vt and vt.startswith("c:"):
                        self._bind_target(item.optional_vars, vt, scope)
            for stmt in node.body:
                self.walk(stmt, scope, prefix)
        elif t is ast.Import:
            for a in node.names:
                self.imports.append({"k": "import", "mod": a.name, "as": a.asname,
                                     "line": node.lineno, "scope": scope.key})
        elif t is ast.ImportFrom:
            for a in node.names:
                self.imports.append({"k": "from", "mod": node.module or "", "lvl": node.level,
                                     "name": a.name, "as": a.asname, "line": node.lineno,
                                     "scope": scope.key})
        elif t is ast.Name:
            if isinstance(node.ctx, ast.Load):
                self._use(node.id, node, scope)
            else:
                scope.stores.add(node.id)
        elif t is ast.Attribute and isinstance(node.ctx, ast.Load):
            dotted = expr_str(node)
            if dotted and dotted[0] not in "?<" and "()" not in dotted:
                self._use(dotted, node, scope)          # os.path.sep: one use of the whole chain
            else:
                self.walk(node.value, scope, prefix)
        elif t in (ast.For, ast.AsyncFor, ast.comprehension):
            for child in ast.iter_child_nodes(node):
                self.walk(child, scope, prefix)
        elif t is ast.arg:
            scope.args.add(node.arg)
        elif t in (ast.Global, ast.Nonlocal):
            pass
        else:
            for child in ast.iter_child_nodes(node):
                self.walk(child, scope, prefix)

    def _use(self, dotted: str, node: ast.AST, scope: _Scope) -> None:
        root = dotted.split(".", 1)[0]
        if root in ("self", "cls") or root == scope.first or root in ("True", "False", "None", "__name__"):
            return
        if dotted.count(".") > 3:                      # a.b.c.d.e -> a.b.c.d (enough to resolve)
            dotted = ".".join(dotted.split(".")[:4])
        scope.uses.append([dotted, node.lineno, node.col_offset, self._use_kind])

    def _bind_target(self, tgt: ast.AST, vt: str, scope: _Scope) -> None:
        if isinstance(tgt, ast.Name):
            if scope.kind == "class":
                self.attrs.setdefault(scope.key, {})[tgt.id] = [vt, scope.key]
            else:
                scope.vars[tgt.id] = vt
        elif (isinstance(tgt, ast.Attribute) and isinstance(tgt.value, ast.Name)
              and scope.first and tgt.value.id == scope.first and scope.cls):
            # self.x = Foo()  -> instance attribute type for the owning class
            self.attrs.setdefault(scope.cls, {}).setdefault(tgt.attr, [vt, scope.key])

    def _call(self, node: ast.Call, scope: _Scope, prefix: str) -> None:
        f = node.func
        # evaluate the callee's inner expression first (chained calls, subscripts...). The dotted
        # name itself (os.path in os.path.join(...)) is recorded by the call, not as a separate use.
        if isinstance(f, ast.Attribute):
            inner = f.value
            while isinstance(inner, ast.Attribute):
                inner = inner.value
            if not isinstance(inner, ast.Name):
                self.walk(inner, scope, prefix)
        elif not isinstance(f, ast.Name):
            self.walk(f, scope, prefix)
        for a in node.args:
            self.walk(a, scope, prefix)
            self._maybe_ref(a.value if isinstance(a, ast.Starred) else a, scope)
        for kw in node.keywords:
            self.walk(kw.value, scope, prefix)
            self._maybe_ref(kw.value, scope)
        if isinstance(f, ast.Name) and f.id == "super":
            return                                   # super() is plumbing, not a callee
        scope.seq += 1
        scope.calls.append([scope.seq, expr_str(f), node.lineno, node.col_offset,
                            getattr(node, "end_lineno", node.lineno) or node.lineno,
                            getattr(node, "end_col_offset", node.col_offset) or node.col_offset])

    @staticmethod
    def _maybe_ref(a: ast.AST, scope: _Scope) -> None:
        """Function/method objects passed as values (callbacks): Thread(target=self.run)."""
        if isinstance(a, (ast.Name, ast.Attribute)):
            s = expr_str(a)
            if not s.startswith("?") and s not in ("self", "cls", "None", "True", "False"):
                scope.refs.append([s, a.lineno, a.col_offset])

    def _funcdef(self, node, scope: _Scope, prefix: str) -> None:
        # decorators and defaults run in the enclosing scope, at definition time
        self._use_kind = "d"
        for d in node.decorator_list:
            self.walk(d, scope, prefix)
        self._use_kind = "n"
        for d in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
            self.walk(d, scope, prefix)

        qual = self._new_qual(prefix, node.name)
        in_class = scope.kind == "class"
        decos = [expr_str(d.func if isinstance(d, ast.Call) else d) for d in node.decorator_list]
        decl = _decorator_list(node)
        a = node.args
        all_args = [*a.posonlyargs, *a.args]
        params = [x.arg for x in all_args]
        if a.vararg:
            params.append("*" + a.vararg.arg)
        params += [x.arg for x in a.kwonlyargs]
        if a.kwarg:
            params.append("**" + a.kwarg.arg)

        mk = None
        if in_class:
            if "staticmethod" in decos:
                mk = "static"
            elif "classmethod" in decos:
                mk = "class"
            elif "property" in decos or any(d.endswith((".setter", ".getter", ".deleter", "cached_property"))
                                            for d in decos):
                mk = "property"

        self.defs.append({
            "q": qual, "n": node.name, "k": "method" if in_class else "function",
            "p": prefix, "l": node.lineno, "e": getattr(node, "end_lineno", node.lineno) or node.lineno,
            "c": node.col_offset, "dec": decos, "async": isinstance(node, ast.AsyncFunctionDef),
            "args": params, "ret": annot_expr(node.returns), "doc": _docline(node), "mk": mk, "decl": decl,
        })

        fs = _Scope(qual, "function", cls=scope.key if in_class else scope.cls if scope.kind == "function" else None)
        fs.method_kind = mk
        fs.args = {p.lstrip("*") for p in params}
        if in_class and all_args and mk != "static":
            fs.first = all_args[0].arg
        elif scope.kind == "function" and scope.first:
            # closures inside methods still see `self`
            fs.first = scope.first if scope.first not in params else None
        for x in [*all_args, *a.kwonlyargs]:
            ann = annot_expr(x.annotation)
            if ann:
                fs.params[x.arg] = f"i:{ann}"
        # unannotated parameters with a literal default: `def f(sep=",")` -> sep is a str
        pos_defaults = dict(zip([x.arg for x in all_args][len(all_args) - len(a.defaults):], a.defaults))
        kw_defaults = {x.arg: d for x, d in zip(a.kwonlyargs, a.kw_defaults) if d is not None}
        for name, default in {**pos_defaults, **kw_defaults}.items():
            if name not in fs.params:
                vt = _value_type(default)
                if vt and vt.startswith("i:<"):
                    fs.params[name] = vt
        self.scopes[qual] = fs
        for stmt in node.body:
            self.walk(stmt, fs, qual)

    def _classdef(self, node: ast.ClassDef, scope: _Scope, prefix: str) -> None:
        self._use_kind = "d"
        for d in node.decorator_list:
            self.walk(d, scope, prefix)
        self._use_kind = "b"
        for b in node.bases:
            self.walk(b, scope, prefix)
        self._use_kind = "n"
        for kw in node.keywords:
            self.walk(kw.value, scope, prefix)
        qual = self._new_qual(prefix, node.name)
        meta = next((expr_str(k.value) for k in node.keywords if k.arg == "metaclass"), None)
        self.defs.append({
            "q": qual, "n": node.name, "k": "class", "p": prefix, "l": node.lineno,
            "e": getattr(node, "end_lineno", node.lineno) or node.lineno, "c": node.col_offset,
            "bases": [expr_str(b) for b in node.bases],
            "dec": [expr_str(d.func if isinstance(d, ast.Call) else d) for d in node.decorator_list],
            "meta": meta, "doc": _docline(node), "decl": _decorator_list(node),
        })
        cs = _Scope(qual, "class", cls=qual)
        self.scopes[qual] = cs
        for stmt in node.body:
            self.walk(stmt, cs, qual)


# --------------------------------------------------------------------------- public API
def extract(data: bytes) -> dict:
    text = decode_source(data)
    loc = text.count("\n") + (0 if text.endswith("\n") or not text else 1)
    base = {"v": EXTRACTOR_VERSION, "loc": loc}
    try:
        tree = ast.parse(text)
    except SyntaxError as e:
        return {**base, "error": {"msg": e.msg or "syntax error", "line": e.lineno or 0},
                "defs": [], "imports": [], "scopes": {}, "attrs": {}}
    except (ValueError, RecursionError, MemoryError) as e:
        return {**base, "error": {"msg": f"{type(e).__name__}: {e}"[:200], "line": 0},
                "defs": [], "imports": [], "scopes": {}, "attrs": {}}

    ex = _Extractor()
    partial = None
    try:
        ex.run(tree)
    except RecursionError:
        partial = {"msg": "file too deeply nested; analysis is partial", "line": 0}
    return {
        **base,
        "error": partial,
        "doc": _docline(tree),
        "entry": ex.entry,
        "defs": ex.defs,
        "imports": ex.imports,
        "scopes": {k: s.dump() for k, s in ex.scopes.items()},
        "attrs": ex.attrs,
    }


def extract_batch(items: list[tuple[str, bytes]]) -> list[tuple[str, bytes]]:
    """Process-pool worker: returns (hash, zlib(json(facts))) so the parent never re-serialises."""
    sys.setrecursionlimit(max(sys.getrecursionlimit(), 3000))   # deep enough, safe for 1 MB thread stacks
    out = []
    for h, data in items:
        try:
            facts = extract(data)
        except Exception as e:  # never let one file kill the batch
            facts = {"v": EXTRACTOR_VERSION, "loc": 0, "error": {"msg": f"extractor crash: {e}"[:200], "line": 0},
                     "defs": [], "imports": [], "scopes": {}, "attrs": {}}
        out.append((h, zlib.compress(json.dumps(facts, separators=(",", ":")).encode(), 6)))
    return out
