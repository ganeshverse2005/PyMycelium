"""End-to-end analysis tests on an in-memory fixture project that exercises the hard cases:
src-layout, relative imports, re-exports through __init__, inheritance + super(), self.attr
typing, return-annotation inference, lazy imports, callbacks, evaluation-order numbering,
stdlib-name collisions and import cycles.
"""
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
    "src/shop/__init__.py": "from .models import Order, Item\nfrom .service import OrderService\n",
    "src/shop/models.py": '''
from dataclasses import dataclass

class Base:
    def save(self):
        return self.validate()
    def validate(self):
        return True

@dataclass
class Item(Base):
    name: str
    price: float

class Order(Base):
    def __init__(self):
        self.items = []
    def validate(self):
        ok = super().validate()
        return ok and all(i.validate() for i in self.items)
    def total(self) -> float:
        return sum(i.price for i in self.items)
''',
    "src/shop/repo.py": '''
from .models import Order

class Repo:
    def get(self, oid) -> Order:
        return Order()
    def put(self, order: Order):
        order.save()
''',
    "src/shop/service.py": '''
import json
import logging
from shop.repo import Repo
from . import models

log = logging.getLogger(__name__)

def helper(x):
    return x

class OrderService:
    def __init__(self, repo: Repo | None = None):
        self.repo = repo or Repo()
        self.cache = {}

    def checkout(self, oid):
        order = self.repo.get(oid)
        total = order.total()
        self.repo.put(order)
        payload = json.dumps({"t": helper(total)})
        log.info(payload)
        return self._finish(models.Item("x", 1.0))

    def _finish(self, item):
        from .notify import send     # lazy import
        import threading
        threading.Thread(target=self.checkout).start()
        return send(item)
''',
    "src/shop/notify.py": "from . import service\n\ndef send(item):\n    return service.helper(item)\n",
    "tools/json.py": "def fake():\n    pass\n",
    "app/main.py": "import json\n\ndef go():\n    return json.dumps(1)\n",
    "tools/run.py": "import json\nfrom shop import OrderService\n\nif __name__ == '__main__':\n    OrderService().checkout(1)\n",
}


def build():
    facts = {p: extract(src.encode()) for p, src in FILES.items()}
    g = Linker("test", facts).link()
    entries = [(p, len(s), "h" + str(i), True) for i, (p, s) in enumerate(FILES.items())]
    return g, ProjectView(g, entries, {"label": "test"})


def seq(g, nid):
    return {row[1]: (row[0], row[2], row[3]) for row in g.sequences[nid]}


def test_evaluation_order_and_resolution():
    g, _ = build()
    s = seq(g, "src/shop/service.py::OrderService.checkout")
    assert s["self.repo.get"][1] == "src/shop/repo.py::Repo.get"
    # return annotation -> Order -> Order.total
    assert s["order.total"][1] == "src/shop/models.py::Order.total"
    # inherited method via MRO: Order -> Base.save
    assert s["self.repo.put"][1] == "src/shop/repo.py::Repo.put"
    # helper(total) evaluates before json.dumps(...)
    assert s["helper"][0] < s["json.dumps"][0]
    assert s["json.dumps"][1] == "ext:json.dumps" and s["json.dumps"][2] == "e"
    # dataclass constructor through module attribute (no __init__ -> class node)
    assert s["models.Item"][1] == "src/shop/models.py::Item"
    assert s["self._finish"][1] == "src/shop/service.py::OrderService._finish"


def test_super_inheritance_and_stdlib_collision():
    g, _ = build()
    v = seq(g, "src/shop/models.py::Order.validate")
    assert v["super().validate"][1] == "src/shop/models.py::Base.validate"
    assert seq(g, "src/shop/repo.py::Repo.put")["order.save"][1] == "src/shop/models.py::Base.save"
    # `import json` from app/ must stay the stdlib, not tools/json.py ...
    assert ("app/main.py", "tools/json.py") not in g.module_edges
    assert seq(g, "app/main.py::go")["json.dumps"][1] == "ext:json.dumps"
    # ... but a script living next to tools/json.py really does import it (sys.path[0])
    assert ("tools/run.py", "tools/json.py") in g.module_edges


def test_lazy_import_callback_and_reexport():
    g, view = build()
    f = seq(g, "src/shop/service.py::OrderService._finish")
    assert f["send"][1] == "src/shop/notify.py::send"
    refs = [e for e in g.call_edges if e.kind == "ref"]
    assert any(e.dst == "src/shop/service.py::OrderService.checkout" for e in refs)
    # `from shop import OrderService` goes through the package __init__ re-export
    m = seq(g, "tools/run.py::<module>")
    assert m["OrderService().checkout"][1] == "src/shop/service.py::OrderService.checkout"
    assert g.files["tools/run.py"].entry


def test_class_edges_and_cycles():
    g, view = build()
    ce = g.class_edges
    assert ("src/shop/models.py::Order", "src/shop/models.py::Base", "inherits") in ce
    assert ("src/shop/service.py::OrderService", "src/shop/repo.py::Repo", "has") in ce
    # notify -> service is top-level, service -> notify is lazy -> no hard cycle
    assert not any("src/shop/notify.py" in c for c in view.cycles)


def test_views_number_and_collapse():
    g, view = build()
    calls = view.calls_view("file:src/shop/service.py", ext=True, builtins=False, context=True,
                            isolated=True, group="auto", max_nodes=500)
    out = [e for e in calls["edges"] if e["source"] == "src/shop/service.py::OrderService.checkout"
           and "order" in e]
    orders = sorted(o for e in out for o in e["order"])
    assert orders == list(range(1, len(orders) + 1))        # contiguous 1..k among visible edges
    small = view.calls_view("global", False, False, False, True, "none", max_nodes=3)
    assert small["meta"]["lod"] in ("file", "folder")
    mods = view.modules_view("global", ext=True, context=True, group="auto", max_nodes=500)
    assert any(n["id"] == "pkg:dataclasses" for n in mods["nodes"])
    folders = view.folders_view("global", 2, True, 500)
    assert folders["nodes"]
    focus = view.focus_view("src/shop/service.py::OrderService.checkout", "out", 3, False, False, 200)
    assert any(n.get("root") for n in focus["nodes"])
    detail = view.node_detail("src/shop/service.py::OrderService.checkout")
    assert [r["seq"] for r in detail["sequence"]] == sorted(r["seq"] for r in detail["sequence"])
    assert view.search("checkout")[0]["label"] == "checkout"
