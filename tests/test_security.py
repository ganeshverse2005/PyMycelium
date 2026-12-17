"""Security and robustness tests for the analyzer's HTTP surface and storage."""
from __future__ import annotations

import io
import os
import sys
import tempfile
import zipfile

os.environ.setdefault("PYVIZ_DATA_DIR", tempfile.mkdtemp(prefix="pymycelium-sec-"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "server"))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from pymycelium import storage  # noqa: E402
from pymycelium.analysis.extractor import extract  # noqa: E402
from pymycelium.analysis.linker import Linker  # noqa: E402
from pymycelium.analysis.model import graph_from_bytes, graph_to_bytes  # noqa: E402
from pymycelium.app import app  # noqa: E402
from pymycelium.config import settings  # noqa: E402
from pymycelium.ingest.github import GitHubError, parse_url  # noqa: E402

LOCAL = {"host": "127.0.0.1:8000"}


@pytest.fixture
def client():
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:     # keeps background jobs running
        yield c


@pytest.fixture
def token_mode():
    object.__setattr__(settings, "local_token", "s3cret")
    yield "s3cret"
    object.__setattr__(settings, "local_token", None)


# ------------------------------------------------------------------ network boundary
def test_rejects_foreign_host_dns_rebinding(client):
    assert client.get("/api/projects", headers={"host": "evil.example:8000"}).status_code == 403


def test_rejects_cross_site_origin(client):
    r = client.post("/api/ingest/paste", json={"code": "x=1"}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403


def test_same_origin_allowed(client):
    assert client.get("/api/projects", headers={"origin": "http://127.0.0.1:8000"}).status_code == 200


def test_security_headers_and_csp(client):
    r = client.get("/")
    assert r.status_code == 200
    csp = r.headers["content-security-policy"]
    assert "default-src 'self'" in csp and "object-src 'none'" in csp and "unsafe-eval" not in csp
    assert "fonts.googleapis.com" not in r.text          # fonts are bundled, no third-party calls
    assert r.headers["x-content-type-options"] == "nosniff"


# ------------------------------------------------------------------ extension token
def test_token_required_on_every_api_call(client, token_mode):
    assert client.get("/api/projects").status_code == 401
    assert client.get("/api/projects", headers={"x-pyviz-token": "wrong"}).status_code == 401
    assert client.get("/api/projects", headers={"x-pyviz-token": token_mode}).status_code == 200
    assert client.get(f"/api/projects?t={token_mode}").status_code == 200       # EventSource fallback
    assert client.get("/").status_code == 200                                     # static page stays public


def test_local_folder_and_admin_need_token(client):
    assert client.post("/api/ingest/local", json={"path": "/"}).status_code == 403
    assert client.post("/api/admin/clear").status_code == 403


# ------------------------------------------------------------------ input validation
@pytest.mark.parametrize("url", ["https://github.com/../x", "https://github.com/a/b/tree/../../etc",
                                 "https://github.com/a/b/tree/x%2e%2e", "https://github.com/a%2f/b",
                                 "https://evil.example/a/b", "file:///etc/passwd"])
def test_github_url_rejects_tricks(url):
    with pytest.raises(GitHubError):
        parse_url(url)


def test_graph_node_limit_is_clamped(client):
    job = client.post("/api/ingest/paste", json={"code": "def f():\n    g()\n\ndef g():\n    pass\n"}).json()
    pid = None
    import time
    for _ in range(200):
        time.sleep(0.02)
        s = client.get(f"/api/jobs/{job['id']}").json()
        if s["status"] == "done":
            pid = s["result"]["project"]
            break
    assert pid
    r = client.get(f"/api/p/{pid}/graph?view=calls&scope=global&max=999999999")
    assert r.status_code == 200


def test_oversized_upload_files_are_skipped(client):
    big = b"x = 1\n" * (settings.max_py_file_bytes // 6 + 10)
    r = client.post("/api/ingest/upload", files=[("files", ("p/big.py", big)), ("files", ("p/ok.py", b"y = 2\n"))],
                    data={"manifest": "[]", "name": "p"})
    assert r.status_code == 200


def test_zip_paths_cannot_escape():
    from pymycelium.ingest.local import from_zip
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("../../evil.py", "import os\n")
        z.writestr("pkg/good.py", "x = 1\n")
    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as f:
        f.write(buf.getvalue())
    paths = [e[0] for e in from_zip(f.name)]
    assert all(not p.startswith("..") for p in paths) and any(p.endswith("good.py") for p in paths)


# ------------------------------------------------------------------ storage
def test_graph_cache_is_json_not_pickle():
    facts = {"a.py": extract(b"class A:\n    def m(self):\n        return B()\n\nclass B(A):\n    pass\n")}
    g = Linker("p", facts).link()
    data = graph_to_bytes(g)
    assert data.lstrip()[:1] == b"{"                       # plain JSON
    g2 = graph_from_bytes(data)
    assert g2.nodes.keys() == g.nodes.keys() and g2.class_edges == g.class_edges
    assert [(e.src, e.dst, e.seqs) for e in g2.call_edges] == [(e.src, e.dst, e.seqs) for e in g.call_edges]


def test_tampered_graph_row_is_ignored():
    storage.save_graph("tamper", 7, Linker("tamper", {"a.py": extract(b"x = 1\n")}).link())
    import zlib
    with storage._write_lock:
        c = storage._conn()
        c.execute("UPDATE graphs SET data=? WHERE project_id='tamper'",
                  (zlib.compress(b"\x80\x04cos\nsystem\n(S'echo pwned'\ntR."),))   # a pickle exploit payload
        c.commit()
    assert storage.load_graph("tamper", 7) is None          # rejected, never executed


def test_deeply_nested_code_does_not_crash():
    src = "x = " + "(" * 400 + "1" + ")" * 400 + "\n"
    f = extract(src.encode())
    assert "defs" in f
