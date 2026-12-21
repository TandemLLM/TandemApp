"""CPU-only regression tests for the app-tools-packaging audit fixes.

Run with `python3 tests/test_tools_packaging_audit_fixes.py` (or pytest). No engine or GPU is used.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import threading
import importlib.util

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "packaging"))

import app_release  # noqa: E402
from tools import contract_check, tandem_eval  # noqa: E402


def test_contract_constraints_are_enforced():
    bad = [
        (-1, {"type": "integer", "minimum": 0}),
        (11, {"type": "integer", "maximum": 10}),
        (0, {"type": "number", "exclusiveMinimum": 0}),
        (1, {"type": "number", "exclusiveMaximum": 1}),
        ("1", {"type": "string", "pattern": "^[a-z]+$"}),
        ([], {"type": "array", "minItems": 1}),
        ([1, 1], {"type": "array", "uniqueItems": True}),
        ("x", {"oneOf": [{"const": "x"}, {"type": "string"}]}),
        ({"x": -1}, {"type": "object", "additionalProperties": {"type": "integer", "minimum": 0}}),
    ]
    for value, schema in bad:
        assert contract_check.validate(value, schema), (value, schema)
    assert contract_check.validate("abc", {"type": "string", "pattern": "^[a-z]+$"}) == []
    assert contract_check.validate("x", {"oneOf": [{"const": "x"}, {"const": "y"}]}) == []


def test_eval_paths_cannot_escape(tmp_path):
    src = tmp_path / "template"
    src.mkdir()
    (src / "ok.txt").write_text("ok")
    outside = tmp_path / "victim"
    outside.write_text("safe")
    for i, name in enumerate(("../victim", str(outside), "a/../../victim")):
        run = tmp_path / f"run-{i}"
        suite = {"template": str(src), "copy": ["ok.txt"], "rewrite_files": [name]}
        try:
            tandem_eval.prepare(suite, str(run))
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted escaping path {name!r}")
        assert outside.read_text() == "safe"
    run = tmp_path / "good-run"
    tandem_eval.prepare({"template": str(src), "copy": ["ok.txt"],
                         "rewrite_files": ["ok.txt"]}, str(run))
    assert (run / "ok.txt").read_text() == "ok"


def test_release_version_cannot_escape_tar(tmp_path):
    old_read, old_entries = app_release.inst.read_version, app_release.entries
    try:
        app_release.entries = lambda dist=None: []
        for bad in ("../escape", "/tmp/escape", "..", "a/b", "a\\b"):
            app_release.inst.read_version = lambda root, bad=bad: bad
            try:
                app_release.pack(str(tmp_path / "bad.tar.gz"))
            except SystemExit:
                pass
            else:
                raise AssertionError(f"accepted VERSION {bad!r}")
    finally:
        app_release.inst.read_version, app_release.entries = old_read, old_entries


def test_mcp_content_length_is_bounded():
    spec = importlib.util.spec_from_file_location(
        "chart_mcp_stdio_http", os.path.join(ROOT, "charts", "tandemapp", "files", "mcp-stdio-http.py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class FakeChild:
        def handle(self, msg):
            return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {}}

    server = module.ThreadingHTTPServer(("127.0.0.1", 0), module.make_handler(FakeChild(), "/mcp"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    def raw(length, body=b""):
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        s.sendall(b"POST /mcp HTTP/1.1\r\nHost: localhost\r\nContent-Length: " +
                  str(length).encode() + b"\r\nConnection: close\r\n\r\n" + body)
        data = b""
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
        s.close()
        return data

    try:
        assert b" 400 " in raw(-1)
        old = module.MAX_BODY_BYTES
        module.MAX_BODY_BYTES = 10
        try:
            assert b" 413 " in raw(11)
        finally:
            module.MAX_BODY_BYTES = old
        body = b'{"jsonrpc":"2.0","id":1,"method":"x"}'
        response = raw(len(body), body)
        assert b" 200 " in response and b'"result"' in response
    finally:
        server.shutdown()
        server.server_close()


def test_init_requires_safe_release_and_hash(tmp_path):
    script = os.path.join(ROOT, "charts", "tandemapp", "files", "init.sh")
    root = tmp_path / "root"
    env = dict(os.environ, TA_ROOT=str(root), TA_RELEASE="../../outside", TA_WAIT_S="0")
    r = subprocess.run(["bash", script], env=env, capture_output=True, text=True)
    assert r.returncode != 0 and "invalid TA_RELEASE" in r.stderr
    assert not (tmp_path / "outside").exists()
    incoming = root / "incoming"
    incoming.mkdir(parents=True)
    (incoming / "tandemapp-abc.tar.gz").write_bytes(b"")
    env.update(TA_RELEASE="abc")
    env.pop("TA_ARCHIVE_SHA256", None)
    r = subprocess.run(["bash", script], env=env, capture_output=True, text=True)
    assert r.returncode != 0 and "TA_ARCHIVE_SHA256 is required" in r.stderr


def test_chatd_env_is_not_executed(tmp_path):
    marker = tmp_path / "pwn"
    env_file = tmp_path / "chatd.env"
    env_file.write_text(f"QSE_CHAT_ENGINE_KEY=$(touch {marker})\n")
    env = dict(os.environ, HOME=str(tmp_path), REPO=str(tmp_path),
               QSE_CHATD_ENV=str(env_file), QSE_CHAT_URL="http://127.0.0.1:9")
    r = subprocess.run(["bash", os.path.join(ROOT, "ops", "chatd.sh"), "status"],
                       env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode != 0
    assert not marker.exists()


def test_release_gate_checks_xargs_status(tmp_path):
    text = open(os.path.join(ROOT, "tools", "release.sh")).read()
    start = text.index("step suite; mkdir -p")
    end = text.index("step files;", start)
    snippet = text[start:end]
    gate = tmp_path / "gate"
    (gate / "venv" / "bin").mkdir(parents=True)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("")
    fake = tmp_path / "bin"
    fake.mkdir()
    xargs = fake / "xargs"
    xargs.write_text('#!/bin/bash\nprintf "files=1 ok=1 fail=0 skipped=0 tests=1\\n"\nexit 1\n')
    xargs.chmod(0o755)
    script = tmp_path / "suite.sh"
    script.write_text("step() { :; }\n" + snippet)
    env = dict(os.environ, D=str(gate), PATH=str(fake) + os.pathsep + os.environ["PATH"])
    r = subprocess.run(["bash", str(script)], cwd=tmp_path, env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "script_suite exited 1" in (gate / "suite" / "bad").read_text()


def test_homebrew_bump_updates_hashes(tmp_path):
    for rel in ("tools/release.sh", "VERSION", "charts/tandemapp/Chart.yaml",
                "packaging/homebrew/tandemapp.rb", "README.md"):
        dst = tmp_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(os.path.join(ROOT, rel), dst)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "remote", "add", "origin", "https://github.com/example/repo.git"],
                   cwd=tmp_path, check=True)
    env = dict(os.environ, HOMEBREW_SOURCE_SHA256="a" * 64,
               HOMEBREW_DASHBOARD_SHA256="b" * 64)
    r = subprocess.run(["bash", "tools/release.sh", "9.9.9", "--only", "bump"],
                       cwd=tmp_path, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    formula = (tmp_path / "packaging/homebrew/tandemapp.rb").read_text()
    assert "archive/refs/tags/v9.9.9.tar.gz" in formula
    assert "releases/download/v9.9.9/tandemapp-dashboard-9.9.9.tar.gz" in formula
    assert "  sha256 \"" + "a" * 64 + "\"" in formula
    assert "    sha256 \"" + "b" * 64 + "\"" in formula
    assert "0746f5f8d406af344fd547f1c8daa5f5c33dbc293bb8d6a16d80b4bb88f59372" in formula


if __name__ == "__main__":
    from scriptmode import run
    run(globals())
