"""PyMycelium 2 features: unresolved calls, occurrence index and search, decorators, anomalies."""
from __future__ import annotations

import os
import sys
import tempfile

os.environ.setdefault("PYVIZ_DATA_DIR", tempfile.mkdtemp(prefix="pymycelium-test-"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "server"))

from pymycelium.analysis.extractor import extract  # noqa: E402
from pymycelium.analysis.graphs import ProjectView  # noqa: E402
from pymycelium.analysis.linker import Linker  # noqa: E402

FILES = {
    "app/util.py": '''
import os
import os.path
from functools import wraps

def log_calls(fn):
    @wraps(fn)
    def inner(*a, **k):
        return fn(*a, **k)
    return inner

def clean(url, sep=","):
    url = url.strip()
    return sep.join(url.split("/"))

def home():
    return os.path.expanduser("~") + os.sep
''',
    "app/core.py": '''
import os
from app.util import log_calls, clean, home

class A(B):
    pass

class B(A):
    pass

@log_calls
def ping(n):
    if n:
        return pong(n - 1)
    return clean(os.getcwd())

@log_calls
def pong(n):
    return ping(n)

@staticmethod
def odd():
    return home()
''',
}


def build():
    facts = {p: extract(src.encode()) for p, src in FILES.items()}
    g = Linker("t2", facts).link()
    entries = [(p, len(s), f"h{i}", True) for i, (p, s) in enumerate(FILES.items())]
    return g, ProjectView(g, entries, {"label": "t2"})


def test_default_parameter_type_resolves_builtin_method():
    g, _ = build()
    rows = {r[1]: r for r in g.sequences["app/util.py::clean"]}
    assert rows["sep.join"][3] == "b"                      # sep="," -> str.join
    assert rows["url.strip"][3] == "u"                     # unannotated, no default: unknown


def test_unresolved_calls_are_visible_on_request():
    _, view = build()
    off = view.calls_view("file:app/util.py", False, False, False, True, "none", 500)
    on = view.calls_view("file:app/util.py", False, False, False, True, "none", 500, unresolved=True)
    assert not any(n["kind"] == "unresolved" for n in off["nodes"])
    labels = {n["label"] for n in on["nodes"] if n["kind"] == "unresolved"}
    assert "url.strip" in labels


def test_occurrence_index_counts_every_kind_of_use():
    g, _ = build()
    kinds = lambda key: sorted(x[3] for x in g.occ.get(key, []))       # noqa: E731
    assert kinds("app/util.py::log_calls") == ["decorator", "decorator", "import"]
    assert kinds("app/util.py::clean") == ["call", "import"]
    assert kinds("ext:os.sep") == ["name"]
    assert kinds("ext:os.getcwd") == ["call"]
    assert len(g.occ["mod:app/util.py"]) == 1                          # one import line, counted once
    assert kinds("app/core.py::A") == ["base"]


def test_usage_search_rolls_up_packages():
    _, view = build()
    hits = view.usage_search("os")
    top = hits[0]
    assert top["key"] == "pkg:os" and top["kind"] == "package"
    # import os (x2), import os.path, os.getcwd(), os.path.expanduser(), os.sep
    assert top["total"] == 6
    detail = view.usages("pkg:os")
    assert {f["path"] for f in detail["file_list"]} == {"app/util.py", "app/core.py"}
    assert dict(detail["members"])["os.getcwd"] == 1


def test_usage_search_for_a_function_and_stats():
    _, view = build()
    e = next(h for h in view.usage_search("log_calls") if h["key"] == "app/util.py::log_calls")
    assert e["by_kind"] == {"decorator": 2, "import": 1}
    st = view.usage_stats()
    assert st["packages"][0]["label"] == "os"
    assert any(d["key"] == "app/util.py::log_calls" for d in st["decorators"])
    assert any(u["key"] == "app/core.py::odd" for u in st["unused"]) is False   # decorated: skipped


def test_decorators_become_edges_and_details():
    g, view = build()
    deco = [(e.src, e.dst) for e in g.call_edges if e.kind == "decorates"]
    assert ("app/util.py::log_calls", "app/core.py::ping") in deco
    assert ("app/util.py::log_calls", "app/core.py::pong") in deco
    assert ("ext:functools.wraps", "app/util.py::log_calls.inner") in deco
    assert g.nodes["app/core.py::ping"].info["decos"][0]["id"] == "app/util.py::log_calls"
    calls = view.calls_view("file:app/core.py", False, False, True, True, "none", 500)
    assert any(e["kind"] == "decorates" and e["target"] == "app/core.py::ping" for e in calls["edges"])
    off = view.calls_view("file:app/core.py", False, False, True, True, "none", 500, decorators=False)
    assert not any(e["kind"] == "decorates" for e in off["edges"])
    d = view.node_detail("app/util.py::log_calls")
    assert {x["id"] for x in d["decorates"]} == {"app/core.py::ping", "app/core.py::pong"}
    assert view.fan_in.get("app/core.py::ping") == 1            # pong calls it; the decorator does not count


def test_anomalies_find_call_and_inheritance_cycles():
    g, view = build()
    a = view.anomalies()
    cyc = [{n["key"] for n in c["nodes"]} for c in a["call_cycles"]]
    assert {"app/core.py::ping", "app/core.py::pong"} in cyc
    inh = [{n["key"] for n in c["nodes"]} for c in a["inheritance_cycles"]]
    assert {"app/core.py::A", "app/core.py::B"} in inh
    assert a["counts"]["call_cycles"] >= 1 and a["counts"]["inheritance_cycles"] >= 1
    calls = view.calls_view("file:app/core.py", False, False, True, True, "none", 500)
    assert any(e.get("cycle") for e in calls["edges"])
    assert any(n.get("ccycle") is not None for n in calls["nodes"] if n["id"] == "app/core.py::ping")
    classes = view.classes_view("file:app/core.py", False, True, "none", 500)
    assert any(e.get("cycle") for e in classes["edges"] if e["kind"] == "inherits")


def test_anomalies_recursion_redefinition_and_unknown_base():
    src = "def fact(n):\n    return 1 if n < 2 else n * fact(n - 1)\n\ndef f():\n    pass\n\ndef f():\n    pass\n\nclass C(Missing):\n    pass\n"
    g = Linker("t3", {"m.py": extract(src.encode())}).link()
    view = ProjectView(g, [("m.py", len(src), "h", True)], {"label": "t3"})
    a = view.anomalies()
    assert [r["key"] for r in a["recursive"]] == ["m.py::fact"]
    assert [r["key"] for r in a["redefined"]] == ["m.py::f#2"]
    assert a["unresolved_bases"][0]["base"] == "Missing"
