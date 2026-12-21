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
from tools import contract_check, prefill_reuse_e2e, tandem_eval  # noqa: E402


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
        (float("inf"), {"type": "number", "multipleOf": 0.1}),
        (float("-inf"), {"type": "number", "multipleOf": 0.1}),
        (float("nan"), {"type": "number", "multipleOf": 0.1}),
        (1e308, {"type": "number", "multipleOf": 1e-10}),
    ]
    for value, schema in bad:
        assert contract_check.validate(value, schema), (value, schema)
    assert contract_check.validate("abc", {"type": "string", "pattern": "^[a-z]+$"}) == []
    assert contract_check.validate("x", {"oneOf": [{"const": "x"}, {"const": "y"}]}) == []
    assert contract_check.validate(0.3, {"type": "number", "multipleOf": 0.1}) == []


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

    # Symlink inside run_dir pointing outside must be rejected via realpath.
    (src / "escape_link").write_text("template-copy")
    link = run / "escape_link"
    link.symlink_to(outside)
    try:
        tandem_eval._inside(str(run), "escape_link", "pristine run path")
    except ValueError:
        pass
    else:
        raise AssertionError("accepted symlink escaping run_dir")
    try:
        tandem_eval.restore_run_files({"template": str(src)}, str(run), ["run:escape_link"])
    except ValueError:
        pass
    else:
        raise AssertionError("restore_run_files wrote through symlink escaping run_dir")
    assert outside.read_text() == "safe"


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

    def raw_req(payload):
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        s.sendall(payload)
        data = b""
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
        s.close()
        return data

    def raw(length, body=b""):
        return raw_req(b"POST /mcp HTTP/1.1\r\nHost: localhost\r\nContent-Length: " +
                       str(length).encode() + b"\r\nConnection: close\r\n\r\n" + body)

    try:
        assert b" 400 " in raw(-1)
        dup = (b"POST /mcp HTTP/1.1\r\nHost: localhost\r\n"
               b"Content-Length: 5\r\nContent-Length: 5\r\nConnection: close\r\n\r\nhello")
        assert b" 400 " in raw_req(dup)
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

    # Non-empty TA_ARCHIVE_URL requires TA_ARCHIVE_SHA256.
    env_url = dict(env, TA_RELEASE="abc", TA_ARCHIVE_URL="https://example.com/tandemapp-abc.tar.gz")
    env_url.pop("TA_ARCHIVE_SHA256", None)
    r = subprocess.run(["bash", script], env=env_url, capture_output=True, text=True)
    assert r.returncode != 0 and "TA_ARCHIVE_SHA256 is required" in r.stderr

    # Empty TA_ARCHIVE_URL + empty TA_ARCHIVE_SHA256 (kubectl cp mode) does NOT fail on missing hash.
    env_cp = dict(env, TA_RELEASE="abc")
    env_cp.pop("TA_ARCHIVE_URL", None)
    env_cp.pop("TA_ARCHIVE_SHA256", None)
    r = subprocess.run(["bash", script], env=env_cp, capture_output=True, text=True)
    assert "TA_ARCHIVE_SHA256 is required" not in r.stderr

    # Invalid TA_ARCHIVE_SHA256 format is rejected.
    env_bad = dict(env_cp, TA_ARCHIVE_SHA256="not-a-hash")
    r = subprocess.run(["bash", script], env=env_bad, capture_output=True, text=True)
    assert r.returncode == 2 and "invalid TA_ARCHIVE_SHA256" in r.stderr

    # Non-empty 64-hex TA_ARCHIVE_SHA256 is verified even when TA_ARCHIVE_URL is empty.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    sha_stub = fake_bin / "sha256sum"
    sha_stub.write_text(
        f"#!{sys.executable}\n"
        "import hashlib, sys\n"
        "want, path = sys.stdin.read().strip().split(None, 1)\n"
        "got = hashlib.sha256(open(path, 'rb').read()).hexdigest()\n"
        "sys.exit(0 if got == want.lower() else 1)\n"
    )
    sha_stub.chmod(0o755)
    env_mismatch = dict(env_cp, TA_ARCHIVE_SHA256="0" * 64,
                        PATH=str(fake_bin) + os.pathsep + os.environ["PATH"])
    r = subprocess.run(["bash", script], env=env_mismatch, capture_output=True, text=True)
    assert r.returncode == 1 and "sha256 differs" in r.stdout


def test_chatd_env_is_not_executed_and_parses_serve_env(tmp_path):
    marker = tmp_path / "pwn"
    env_file = tmp_path / "chatd.env"
    env_file.write_text(f"QSE_CHAT_ENGINE_KEY=$(touch {marker})\n")
    env = dict(os.environ, HOME=str(tmp_path), REPO=str(tmp_path),
               QSE_CHATD_ENV=str(env_file), QSE_CHAT_URL="http://127.0.0.1:9")
    r = subprocess.run(["bash", os.path.join(ROOT, "ops", "chatd.sh"), "status"],
                       env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode != 0
    assert not marker.exists()

    # Extract read_env_file + helpers from ops/chatd.sh and exercise realistic serve.env syntax.
    chatd_text = open(os.path.join(ROOT, "ops", "chatd.sh")).read()
    parser_block = chatd_text[chatd_text.index("_expand_env_vars()"):chatd_text.index('\nHERE="')]
    serve_env = tmp_path / "serve.env"
    serve_env.write_text(
        "# comment line\n"
        'if [ "$PORT" = "8000" ]; then . /nonexistent/file; fi\n'
        "source /nonexistent/file\n"
        "DIR=/opt/tandem # inline comment\n"
        'QSE_SECRETS="$DIR/state/secrets.env" # trailing comment\n'
        "QSE_OTHER=${DIR}/run\n"
        "SINGLE='$DIR # literal'\n"
        'MULTI="a" "b"\n'
        'ESCAPED="say \\"hi\\" to $DIR"\n'
        "export EXPORTED=yes # ok\n"
        f"INJECT_CMD=$(touch {marker})\n"
        f"INJECT_BT=`touch {marker}`\n"
    )
    harness = tmp_path / "parse.sh"
    harness.write_text(
        "#!/bin/bash\nset -eu\n"
        + parser_block + "\n"
        + f'read_env_file "{serve_env}"\n'
        + 'printf "DIR=%s\\nSECRETS=%s\\nOTHER=%s\\nSINGLE=%s\\nMULTI=%s\\nESCAPED=%s\\nEXPORTED=%s\\nCMD=%s\\nBT=%s\\n" '
        + '"$DIR" "$QSE_SECRETS" "$QSE_OTHER" "$SINGLE" "$MULTI" "$ESCAPED" "$EXPORTED" "$INJECT_CMD" "$INJECT_BT"\n'
    )
    r = subprocess.run(["bash", str(harness)], capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stderr
    assert not marker.exists()
    got = dict(line.split("=", 1) for line in r.stdout.splitlines())
    assert got["DIR"] == "/opt/tandem"
    assert got["SECRETS"] == "/opt/tandem/state/secrets.env"
    assert got["OTHER"] == "/opt/tandem/run"
    assert got["SINGLE"] == "$DIR # literal"
    assert got["MULTI"] == '"a" "b"'
    assert got["ESCAPED"] == 'say "hi" to /opt/tandem'
    assert got["EXPORTED"] == "yes"
    assert got["CMD"] == f"$(touch {marker})"
    assert got["BT"] == f"`touch {marker}`"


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

    # Pre-tag bump succeeds when both HOMEBREW_*_SHA256 vars are unset (updates URLs/versions).
    env_pre = {k: v for k, v in os.environ.items()
               if k not in ("HOMEBREW_SOURCE_SHA256", "HOMEBREW_DASHBOARD_SHA256")}
    r_pre = subprocess.run(["bash", "tools/release.sh", "9.9.10", "--only", "bump"],
                           cwd=tmp_path, env=env_pre, capture_output=True, text=True)
    assert r_pre.returncode == 0, r_pre.stderr
    formula_pre = (tmp_path / "packaging/homebrew/tandemapp.rb").read_text()
    assert "archive/refs/tags/v9.9.10.tar.gz" in formula_pre
    assert "releases/download/v9.9.10/tandemapp-dashboard-9.9.10.tar.gz" in formula_pre
    # Previous hashes are preserved rather than blanked when unset.
    assert '  sha256 "' + "a" * 64 + '"' in formula_pre
    assert '    sha256 "' + "b" * 64 + '"' in formula_pre

    # Partial (only one hash set) or non-64-hex hash is rejected with exit 2.
    r_half = subprocess.run(["bash", "tools/release.sh", "9.9.11", "--only", "bump"],
                            cwd=tmp_path, env=dict(env_pre, HOMEBREW_SOURCE_SHA256="c" * 64),
                            capture_output=True, text=True)
    assert r_half.returncode == 2
    r_bad = subprocess.run(["bash", "tools/release.sh", "9.9.11", "--only", "bump"],
                           cwd=tmp_path,
                           env=dict(env_pre, HOMEBREW_SOURCE_SHA256="Z" * 64,
                                    HOMEBREW_DASHBOARD_SHA256="d" * 64),
                           capture_output=True, text=True)
    assert r_bad.returncode == 2


def test_prefill_reuse_e2e_report_passed():
    ok_rows = [
        {"turn": "A", "resumed_at_end": None},
        {"turn": "B", "resumed_at_end": True},
        {"turn": "C", "resumed_at_end": True},
    ]
    assert prefill_reuse_e2e.report_passed(ok_rows, {"slot": 1}) is True
    assert prefill_reuse_e2e.report_passed([{"turn": "A", "resumed_at_end": None}], {"slot": 1}) is False
    assert prefill_reuse_e2e.report_passed(
        [{"turn": "A", "resumed_at_end": None}, {"turn": "B", "resumed_at_end": None}],
        {"slot": 1},
    ) is False
    assert prefill_reuse_e2e.report_passed(
        [{"turn": "A", "resumed_at_end": None}, {"turn": "B", "resumed_at_end": False}],
        {"slot": 1},
    ) is False
    assert prefill_reuse_e2e.report_passed(ok_rows, {"slot": 0}) is False
    assert prefill_reuse_e2e.report_passed(ok_rows, None) is False


if __name__ == "__main__":
    from scriptmode import run
    run(globals())
