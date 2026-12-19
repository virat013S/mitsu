import asyncio
import sys
from pathlib import Path

import pytest

from mitsu import codeintel
from mitsu.codeintel import lsp as L


FAKE = Path(__file__).with_name("fake_lsp_server.py")


SAMPLE = "x = 1\ndef greet():\n    return greet()\nbad_name\n"


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    asyncio.run(codeintel.shutdown_all())


def _use_fake(monkeypatch):
    monkeypatch.setenv("MITSU_LSP_PYTHON", f"{sys.executable} {FAKE}")


def test_server_detection_and_overrides(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / "pyright-langserver"
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    monkeypatch.delenv("MITSU_LSP_PYTHON", raising=False)
    servers = {s["key"]: s for s in L.detect_servers()}
    assert servers["python"]["available"] is True
    assert "pyright-langserver" in servers["python"]["command"]
    assert servers["python"]["source"] == "path"
    assert servers["python"]["install"]
    assert servers["typescript"]["available"] is False
    assert L.language_for_path("a.py") == "python"
    assert L.language_for_path("a.tsx") == "typescriptreact"
    assert L.language_for_path("a.unknown") == ""


def test_unavailable_server_explains_how_to_install(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("MITSU_LSP_PYTHON", raising=False)
    f = tmp_path / "a.py"
    f.write_text("x = 1\n")
    with pytest.raises(L.ServerUnavailable) as err:
        L.resolve_server(f)
    assert "Install one" in str(err.value) or "install" in str(err.value).lower()


def test_lsp_diagnostics_and_queries(tmp_path, monkeypatch):
    _use_fake(monkeypatch)
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".git").mkdir()
    f = root / "sample.py"
    f.write_text(SAMPLE)

    async def run():
        diag = await codeintel.diagnostics(f, root)
        assert diag["ok"] is True
        assert diag["server"] == "python"
        assert diag["received"] is True
        assert diag["count"] == 1 and diag["errors"] == 1
        d = diag["diagnostics"][0]
        assert d["severity_name"] == "error"
        assert "bad_name" in d["message"]
        assert d["range"]["start"]["line"] == 4
        assert d["source"] == "fake-lsp" and d["code"] == "F821"

        # Clean file clears diagnostics.
        f.write_text("x = 1\ndef greet():\n    return greet()\nhello = 1\n")
        clean = await codeintel.diagnostics(f, root)
        assert clean["count"] == 0 and clean["received"] is True

        defn = await codeintel.definition(f, 2, 5, root)
        assert defn["locations"] and defn["locations"][0]["range"]["start"]["line"] == 2
        assert defn["locations"][0]["relative"] == "sample.py"

        refs = await codeintel.references(f, 2, 5, root)
        assert len(refs["locations"]) == 2
        assert refs["locations"][1]["range"]["start"]["line"] == 1

        hov = await codeintel.hover(f, 2, 5, root)
        assert "def greet() -> str" in hov["text"]
        assert hov["range"]["start"]["line"] == 1

        syms = await codeintel.document_symbols(f, root)
        names = [s["name"] for s in syms["symbols"]]
        assert names == ["greet", "return", "CALLS"]
        assert syms["symbols"][0]["kind_name"] == "Function"
        assert syms["symbols"][1]["container"] == "greet"
        assert syms["symbols"][0]["range"]["start"]["line"] == 1

        wsym = await codeintel.workspace_symbols("greet", f, root)
        assert wsym["symbols"] and wsym["symbols"][0]["name"] == "greet"

        comp = await codeintel.completion(f, 2, 5, root)
        assert [i["label"] for i in comp["items"]] == ["greet", "goodbye"]

        ren = await codeintel.rename(f, 2, 5, "hello", root)
        assert ren["files"] == 1 and ren["edits"] == 2
        assert ren["changes"][0]["edits"][0]["line"] == 2
        assert ren["changes"][0]["edits"][1]["line"] == 3
        applied = codeintel.apply_workspace_edit(ren, root)
        assert applied["files"] == 1 and applied["edits"] == 2
        assert f.read_text() == "x = 1\ndef hello():\n    return hello()\nhello = 1\n"

    asyncio.run(run())


def test_rename_validation_and_escape_protection(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("secret = 1\n")
    target = root / "a.py"
    target.write_text("alpha = 1\nprint(alpha)\n")

    plan = {"changes": [
        {"path": str(target), "changes": [], "edits": [
            {"line": 1, "character": 1, "end_line": 1, "end_character": 6, "newText": "beta"},
            {"line": 2, "character": 7, "end_line": 2, "end_character": 12, "newText": "beta"},
        ]},
    ]}
    res = codeintel.apply_workspace_edit(plan, root)
    assert res["ok"] and res["edits"] == 2
    assert target.read_text() == "beta = 1\nprint(beta)\n"

    bad = {"changes": [{"path": str(outside), "edits": [
        {"line": 1, "character": 1, "end_line": 1, "end_character": 6, "newText": "pwn"}]}]}
    with pytest.raises(PermissionError):
        codeintel.apply_workspace_edit(bad, root)
    assert outside.read_text() == "secret = 1\n"

    overlap = {"changes": [{"path": str(target), "edits": [
        {"line": 1, "character": 1, "end_line": 1, "end_character": 5, "newText": "x"},
        {"line": 1, "character": 3, "end_line": 1, "end_character": 4, "newText": "y"},
    ]}]}
    with pytest.raises(codeintel.CodeIntelError):
        codeintel.apply_workspace_edit(overlap, root)


def test_rename_retries_a_transient_null_result(tmp_path, monkeypatch):
    _use_fake(monkeypatch)
    monkeypatch.setenv("FAKE_LSP_NULL_RENAME_ONCE", "1")
    root = tmp_path / "proj"
    root.mkdir()
    f = root / "sample.py"
    f.write_text(SAMPLE)

    async def run():
        ren = await codeintel.rename(f, 2, 5, "hello", root)
        assert ren["files"] == 1 and ren["edits"] == 2
        assert ren["attempts"] == 2
        assert ren["changes"][0]["edits"][0]["newText"] == "hello"

    asyncio.run(run())


@pytest.mark.parametrize("bad", ["", "   ", "a\nb", "x" * 201])
def test_rename_rejects_bad_names(tmp_path, monkeypatch, bad):
    _use_fake(monkeypatch)
    f = tmp_path / "sample.py"
    f.write_text(SAMPLE)
    with pytest.raises(codeintel.CodeIntelError):
        asyncio.run(codeintel.rename(f, 1, 1, bad, tmp_path))


def test_toolbox_lsp_tools_work_inside_workspace(tmp_path, monkeypatch):
    from mitsu.agents import coder
    from mitsu.permissions import policy
    from mitsu.tasks.manager import TaskManager

    _use_fake(monkeypatch)
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".git").mkdir()
    f = root / "sample.py"
    f.write_text(SAMPLE)
    token = "lsp-tool-grant"
    policy.grant(token)
    tm = TaskManager()
    box = coder.ToolBox(str(root), token,
                        coder.Control(tm, tm.create("code tool")))
    try:
        async def go():
            res = await box.execute({"tool": "code_diagnostics",
                                     "args": {"path": "sample.py"}})
            assert res["ok"] and "1 error(s)" in res["text"]
            assert "sample.py:4:1: error" in res["text"] and "bad_name" in res["text"]

            res = await box.execute({"tool": "code_symbols",
                                     "args": {"path": "sample.py"}})
            assert res["ok"] and "Function greet" in res["text"]
            res = await box.execute({"tool": "symbols", "args": {
                "path": "sample.py", "query": "greet"}})
            assert res["ok"] and "greet" in res["text"]

            res = await box.execute({"tool": "code_definition", "args": {
                "path": "sample.py", "line": 2, "character": 5}})
            assert res["ok"] and "sample.py:2:1" in res["text"]
            res = await box.execute({"tool": "code_references", "args": {
                "path": "sample.py", "line": 2, "character": 5}})
            assert res["ok"] and "2" in res["text"]
            res = await box.execute({"tool": "code_hover", "args": {
                "path": "sample.py", "line": 2, "character": 5}})
            assert res["ok"] and "def greet() -> str" in res["text"]

            # Rename mutates through the workspace grant and tracks changed files.
            res = await box.execute({"tool": "code_rename", "args": {
                "path": "sample.py", "line": 2, "character": 5,
                "new_name": "hello"}})
            assert res["ok"] and "2 edit(s) in 1 file(s)" in res["text"], res
            assert "def hello():" in f.read_text()
            assert "return hello()" in f.read_text()
            assert "sample.py" in box.changed

            # Path escapes never reach the language server.
            res = await box.execute({"tool": "code_diagnostics",
                                     "args": {"path": "../outside.py"}})
            assert not res["ok"] and "escapes" in res["text"].lower()
            res = await box.execute({"tool": "code_rename", "args": {
                "path": "../outside.py", "line": 1, "character": 1,
                "new_name": "x"}})
            assert not res["ok"]

        asyncio.run(go())
        policy.revoke(token)
        # Without a live grant, rename is refused before any edit is written.
        before = f.read_text()
        box2 = coder.ToolBox(str(root), token, coder.Control(tm, tm.create("no grant")))
        res = asyncio.run(box2.execute({"tool": "code_rename", "args": {
            "path": "sample.py", "line": 2, "character": 5, "new_name": "nope"}}))
        assert not res["ok"] and "grant" in res["text"].lower()
        assert f.read_text() == before
    finally:
        policy.revoke(token)


def test_toolbox_lsp_unavailable_reports_install_hint(tmp_path, monkeypatch):
    from mitsu.agents import coder
    from mitsu.tasks.manager import TaskManager

    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("MITSU_LSP_PYTHON", raising=False)
    f = tmp_path / "x.py"
    f.write_text("x = 1\n")
    box = coder.ToolBox(str(tmp_path), "g", coder.Control(TaskManager(), TaskManager().create("t")))
    res = asyncio.run(box.execute({"tool": "code_diagnostics", "args": {"path": "x.py"}}))
    assert not res["ok"]
    assert "install" in res["text"].lower() and "pyright" in res["text"].lower()
