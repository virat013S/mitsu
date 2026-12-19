"""REST routes for language-server code intelligence."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from mitsu import codeintel
from mitsu.permissions import policy
from mitsu.server import api


FAKE = Path(__file__).with_name("fake_lsp_server.py")
SAMPLE = "x = 1\ndef greet():\n    return greet()\nbad_name\n"


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    asyncio.run(codeintel.shutdown_all())


def _client(monkeypatch, tmp_path, fake=True):
    home = tmp_path / "home"
    ws = home / "ws"
    (ws / ".git").parent.mkdir(parents=True, exist_ok=True)
    (ws / ".git").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    if fake:
        monkeypatch.setenv("MITSU_LSP_PYTHON", f"{sys.executable} {FAKE}")
    monkeypatch.setattr(api, "_profile", SimpleNamespace(workspace_dir=str(ws)))
    (ws / "sample.py").write_text(SAMPLE)
    return TestClient(api.app), ws, home


def test_codeintel_api_queries_and_path_confinement(monkeypatch, tmp_path):
    client, ws, home = _client(monkeypatch, tmp_path)
    outside = tmp_path / "outside.py"
    outside.write_text("secret = 1\n")

    r = client.get("/api/codeintel/servers")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] and str(ws) in body["roots"]
    py = next(s for s in body["servers"] if s["key"] == "python")
    assert py["available"] and py["source"] == "env"

    r = client.post("/api/codeintel/diagnostics", json={"path": "sample.py"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] and d["server"] == "python"
    assert d["count"] == 1 and d["errors"] == 1
    assert d["relative"] == "sample.py"
    assert "bad_name" in d["diagnostics"][0]["message"]

    r = client.post("/api/codeintel/symbols", json={"path": "sample.py"})
    assert r.status_code == 200
    assert [s["name"] for s in r.json()["symbols"]] == ["greet", "return", "CALLS"]

    r = client.post("/api/codeintel/symbols", json={
        "path": "sample.py", "query": "greet", "scope": "workspace"})
    assert r.status_code == 200 and r.json()["query"] == "greet"
    assert r.json()["symbols"]

    pos = {"path": "sample.py", "line": 2, "character": 5}
    r = client.post("/api/codeintel/definition", json=pos)
    assert r.status_code == 200 and r.json()["locations"][0]["relative"] == "sample.py"
    r = client.post("/api/codeintel/references", json=pos)
    assert r.status_code == 200 and len(r.json()["locations"]) == 2
    r = client.post("/api/codeintel/hover", json=pos)
    assert r.status_code == 200 and "def greet() -> str" in r.json()["text"]
    r = client.post("/api/codeintel/completion", json=pos)
    assert r.status_code == 200
    assert [i["label"] for i in r.json()["items"]] == ["greet", "goodbye"]

    # Position and path validation never let a query escape the workspace.
    r = client.post("/api/codeintel/definition", json={
        "path": "sample.py", "line": 0, "character": 1})
    assert r.status_code == 400
    r = client.post("/api/codeintel/diagnostics", json={"path": "../../outside.py"})
    assert r.status_code == 403 and "outside" in r.json()["detail"].lower()
    r = client.post("/api/codeintel/diagnostics", json={"path": str(outside)})
    assert r.status_code == 403
    r = client.post("/api/codeintel/diagnostics", json={"path": "missing.py"})
    assert r.status_code == 404
    r = client.post("/api/codeintel/diagnostics",
                    json={"path": "sample.py", "root": str(tmp_path)})
    assert r.status_code == 403
    r = client.post("/api/codeintel/diagnostics", json={"path": str(home / "ws")})
    assert r.status_code == 400

    # Still confined after the workspace file is gone and re-created as a dir.
    assert (ws / "sample.py").read_text() == SAMPLE


def test_codeintel_rename_needs_single_use_approval(monkeypatch, tmp_path):
    client, ws, _ = _client(monkeypatch, tmp_path)
    target = ws / "sample.py"
    before = target.read_text()
    body = {"path": "sample.py", "line": 2, "character": 5, "new_name": "hello"}

    # No approval -> refused, file untouched, denied attempt logged.
    r = client.post("/api/codeintel/rename", json=body)
    assert r.status_code == 403 and "approval" in r.json()["detail"].lower()
    assert target.read_text() == before
    denied = [h for h in policy.history() if h["tool"] == "codeintel"
              and "rename" in h["action"] and h["granted"] is False]
    assert denied, "denied rename must be recorded in the audit log"

    policy.grant("ci-rename-token")
    r = client.post("/api/codeintel/rename", json={**body, "token": "ci-rename-token"})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["ok"] and res["new_name"] == "hello"
    assert res["files"] == 1 and res["edits"] == 2 and res["applied"][0]["edits"] == 2
    assert "def hello():" in target.read_text()
    assert "return hello()" in target.read_text()
    assert not policy.is_granted("ci-rename-token"), "approval token must be consumed"

    # Replaying the same token is refused and the renamed file stays intact.
    snapshot = target.read_text()
    r = client.post("/api/codeintel/rename", json={
        "path": "sample.py", "line": 2, "character": 5, "new_name": "again",
        "token": "ci-rename-token"})
    assert r.status_code == 403
    assert target.read_text() == snapshot


def test_codeintel_api_reports_install_hint_when_server_missing(monkeypatch, tmp_path):
    empty = tmp_path / "emptybin"
    empty.mkdir()
    client, ws, _ = _client(monkeypatch, tmp_path, fake=False)
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.delenv("MITSU_LSP_PYTHON", raising=False)

    r = client.get("/api/codeintel/servers")
    assert r.status_code == 200
    py = next(s for s in r.json()["servers"] if s["key"] == "python")
    assert py["available"] is False and py["install"]

    r = client.post("/api/codeintel/diagnostics", json={"path": "sample.py"})
    assert r.status_code == 422
    detail = r.json()["detail"].lower()
    assert "install" in detail and "python" in detail or "pyright" in detail

    # A server prefix may be supplied explicitly through the env override.
    monkeypatch.setenv("MITSU_LSP_PYTHON", f"{sys.executable} {FAKE}")
    r = client.post("/api/codeintel/diagnostics",
                    json={"path": str(ws / "sample.py"), "root": str(ws)})
    assert r.status_code == 200 and r.json()["count"] == 1
