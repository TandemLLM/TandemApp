"""TandemLLM Lab in the side app (proxy/lab.py, the app hooks, authz): management routes and
roles, the engine relay, static panels and path escapes, install validation, the patch stack on a
temporary git repo, the restart runner and health/safe-mode/rollback against a fake engine.

No network and no systemd: the engine is a local fake HTTP server, the runner is a fake, plugins
are local git repositories (or plain directories) in a temp dir.

    PYTHONPATH=$PWD python3 -m pytest -q tests/test_lab.py
"""

from __future__ import annotations

import functools
import glob
import inspect
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from proxy import app as proxy_app  # noqa: E402
from proxy import authz, lab  # noqa: E402
from proxy_util import Proxy as _Proxy  # noqa: E402

Proxy = lambda env=None: _Proxy(env=env, local=False)  # noqa: E731
PW = {n: f"the password of {n} here" for n in ("own", "adm", "ops", "view")}

ENV_TEXT = (
    "#!/bin/sh\n"
    "# engine start environment\n"
    "unset QSE_EXT QSE_FETCH_ASSETS\n"
    'if [ "${QSE_MODE}" = chat ]; then\n'
    "    QSE_EXT=${QSE_EXT:-tandemapp.engine_ext}\n"
    "else\n"
    "    QSE_CONDUCTOR_CONFIG=off\n"
    "    QSE_EXT=\n"
    "fi\n"
)


# ---------------------------------------------------------------------------- fixtures & builders
def git(repo, *args: str, check: bool = True) -> str:
    env = dict(os.environ)
    env.update({"GIT_AUTHOR_NAME": "AgentSparko",
                "GIT_AUTHOR_EMAIL": "124781906+AgentSparko@users.noreply.github.com",
                "GIT_COMMITTER_NAME": "AgentSparko",
                "GIT_COMMITTER_EMAIL": "124781906+AgentSparko@users.noreply.github.com"})
    p = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, env=env, check=False)
    if check and p.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {p.stderr or p.stdout}")
    return p.stdout


@pytest.fixture
def labenv(tmp_path, monkeypatch):
    root = tmp_path / "lab"
    root.mkdir()
    systemd = tmp_path / "systemd"
    systemd.mkdir()
    host = tmp_path / "lab_host.py"
    host.write_text("# fake Lab host\n")
    monkeypatch.setenv("TANDEM_LAB_DIR", str(root))
    monkeypatch.setenv("TANDEM_LAB_SYSTEMD_DIR", str(systemd))
    monkeypatch.setenv("TANDEM_LAB_HOST_SRC", str(host))
    monkeypatch.setenv("TANDEM_LAB_HEALTH_TIMEOUT", "0.6")
    monkeypatch.setenv("TANDEM_LAB_HEALTH_INTERVAL", "0.03")
    return types.SimpleNamespace(root=root, systemd=systemd, host=host)


REAL_VALID_URL = lab._valid_url


def _local_valid_url(url):
    """The tests install from local repositories and directories; the public-https rule of
    `_valid_url` has its own test (`@pytest.mark.real_urls`)."""
    url = (url or "").strip()
    if not url:
        raise lab.LabError(400, "bad_request", "url is required")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme in ("https", "file") or (parts.scheme == "" and os.path.isabs(url)):
        return url
    raise lab.LabError(400, "bad_request", "install from an https URL")


@pytest.fixture(autouse=True)
def local_install_urls(monkeypatch, request):
    if request.node.name != "test_install_takes_public_https_urls_only":
        monkeypatch.setattr(lab, "_valid_url", _local_valid_url)


class FakeEngine:
    """A tiny engine: /health (fails for the first `fail_until` restarts), /v1/lab/status,
    /v1/lab/plugins/<id>/enable|disable, /v1/dashboard/live; it records every request."""

    def __init__(self):
        self.fail_until = -1          # healthy until a test says otherwise
        self.restarts = 0
        self.health_calls = 0
        self.lab_status_404 = False   # an engine without the Lab host
        self.requests: list[tuple[str, str, dict]] = []
        self.bodies: list[tuple[str, bytes]] = []
        self.status = {"lab": "0.1.0", "ext_api": "3.4", "safe_mode": False, "plugins": []}
        engine = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, doc):
                body = json.dumps(doc).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                engine.requests.append(("GET", self.path, dict(self.headers)))
                if self.path == "/health":
                    engine.health_calls += 1
                    ok = engine.restarts > engine.fail_until
                    self._send(200 if ok else 503,
                               {"status": "ok", "inflight": {"waiting": 0, "running": 2}} if ok else {"status": "starting"})
                elif self.path == "/v1/lab/status":
                    if engine.lab_status_404:
                        self._send(404, {"error": {"type": "not_found", "message": "no route /v1/lab/status"}})
                    else:
                        self._send(200, engine.status)
                elif self.path.startswith("/v1/dashboard/live"):
                    self._send(200, {"requests": [{"id": "r1"}, {"id": "r2"}]})
                else:
                    self._send(404, {"error": {"type": "not_found", "message": self.path}})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                engine.requests.append(("POST", self.path, dict(self.headers)))
                self._send(200, {"id": "hotplug", "enabled": True, "loaded": True})

            def do_DELETE(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                engine.requests.append(("DELETE", self.path, dict(self.headers)))
                engine.bodies.append((self.path, body))
                self._send(200, {"ok": True, "unloaded": "thing", "bytes": len(body)})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class FakeRunner:
    def __init__(self, engine: FakeEngine | None = None):
        self.engine = engine
        self.calls: list[tuple] = []
        self.omit: set[str] = set()      # keys the "engine's environment" is made to lack
        self.crash = False               # a traceback in the new engine log (the crash path)
        self.crash_checks = 0

    def engine_crashed(self, repo=None, marker=None):
        self.crash_checks += 1
        return self.crash

    def engine_env(self, repo=None):
        """Like the real /proc read: the drop-ins' Environment= lines, serve.env's QSE_EXT, and
        TANDEM_LAB_DIR (the host drop-in), minus `omit`."""
        env: dict[str, str] = {}
        sd = os.environ.get("TANDEM_LAB_SYSTEMD_DIR")
        if sd:
            for path in glob.glob(os.path.join(sd, "*.d", "*.conf")):
                try:
                    with open(path, "r", encoding="utf-8") as fh:
                        for line in fh:
                            m = re.match(r'Environment="([^"]+)"', line.strip())
                            if m and "=" in m.group(1):
                                k, _, v = m.group(1).partition("=")
                                env[k] = v
                except OSError:
                    continue
        if repo:
            try:
                with open(os.path.join(repo, "ops", "serve.env"), "r", encoding="utf-8") as fh:
                    for line in fh:
                        if line.strip().startswith("QSE_EXT="):
                            env["QSE_EXT"] = line.strip().split("=", 1)[1]
            except OSError:
                pass
        return {k: v for k, v in env.items() if k not in self.omit}

    def daemon_reload(self):
        self.calls.append(("daemon-reload",))

    def restart(self, unit, repo=None):
        self.calls.append(("restart", unit))
        if self.engine:
            self.engine.restarts += 1

    def log_tail(self, unit, repo=None, lines=40):
        self.calls.append(("log_tail", unit))
        return ["engine: starting", "engine: lab host crashed on plugin"]


def fake_svc(engine: FakeEngine | None, *, backend_id="engine", kind="tandemllm", enabled=True, key="backend-secret-key"):
    url = f"http://127.0.0.1:{engine.port}/v1" if engine is not None else "http://127.0.0.1:9/v1"

    class Cfg:
        def backends(self):
            return [{"id": backend_id, "kind": kind, "enabled": enabled, "url": url, "label": "Fake Engine"}]

        def key_for(self, bid):
            return key

    return types.SimpleNamespace(cfg=Cfg())


def manifest(pid, kind, reload, *, env=None, epoch=None, ext_api="3.4", base_commit="0" * 7,
             version="0.1.0", summary="test plugin", unit=None, verify=None):
    lines = ["[plugin]", f'id = "{pid}"', f'name = "{pid.title()} plugin"',
             f'version = {json.dumps(version)}', f'summary = {json.dumps(summary)}',
             f'kind = "{kind}"', 'authors = ["Test"]', 'license = "MIT"',
             "[reload]", f'class = "{reload}"', 'reason = "test"', "[ui]", f'element = "lab-{pid}"']
    if kind in ("extension", "mixed"):
        lines += ["[engine]", f'ext_api = "{ext_api}"']
    if kind in ("patch", "mixed"):
        lines += ["[engine]", f'base_commit = "{base_commit}"']
    if env:
        lines += ["[env]"] + [f'{k} = "{v}"' for k, v in env.items()]
    if epoch:
        lines += ["[state]", f'epoch = "{epoch}"']
    if unit or verify:
        lines += ["[tests]"]
        if unit:
            lines += [f"unit = {json.dumps(unit)}"]
        if verify:
            lines += [f"verify = {json.dumps(verify)}"]
    return "\n".join(lines) + "\n"


def add_plugin(root, pid, *, kind="app", reload="none", patch_text=None, ext_text=None, env=None, epoch=None,
               readme="# readme\n", credits="credits\n", skill=None, panel=None, install=True, enabled=False,
               requires=None, version="0.1.0", summary="test plugin", unit=None, verify=None):
    d = root / "plugins" / pid
    for sub in ("", "app", "engine", "skills/tuning"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    (d / "lab.toml").write_text(manifest(pid, kind, reload, env=env, epoch=epoch, version=version,
                                         summary=summary, unit=unit, verify=verify))
    (d / "README.md").write_text(readme)
    (d / "CREDITS.md").write_text(credits)
    if kind in ("app", "mixed"):
        (d / "app" / "panel.js").write_text(panel if panel is not None else f"// panel {pid}\n")
    if kind == "extension" or ext_text is not None:
        (d / "engine" / "ext.py").write_text(ext_text if ext_text is not None else "EXT_API = '3.4'\nHOT = True\n")
    if patch_text is not None:
        (d / "engine" / f"{pid}.patch").write_text(patch_text)
    if env:
        (d / "engine" / "env.json").write_text(json.dumps(env))
    if skill:
        (d / "skills" / "tuning" / "SKILL.md").write_text(
            f"---\nname: {skill}\ndescription: how to tune {pid}\n---\n# tune\n")
    if install:
        def add(st):
            st["plugins"][pid] = {"version": "0.1.0", "kind": kind, "reload": reload, "enabled": enabled,
                                  "installed_at": "2026-12-30T14:00:00Z", "source": "test",
                                  "files": [], "requires": list(requires or [])}
        lab.update_state(str(root), add)
    return d


def make_engine(tmp_path):
    repo = tmp_path / "engine"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "t@example.invalid")
    git(repo, "config", "user.name", "Test")
    (repo / "engine").mkdir()
    (repo / "engine" / "ops.py").write_text("def scale():\n    x = 1\n    y = 2\n    return x + y\n")
    (repo / "engine" / "other.py").write_text("def other():\n    return 2\n")
    (repo / "ops").mkdir()
    (repo / "ops" / "serve.env").write_text(ENV_TEXT)
    (repo / "README.md").write_text("engine\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "base")
    return repo


def make_patch(repo, pid, relpath, old, new):
    p = repo / relpath
    text = p.read_text()
    assert old in text, (pid, old)
    p.write_text(text.replace(old, new, 1))
    diff = git(repo, "diff", "--", relpath)
    git(repo, "checkout", "--", relpath)
    assert "diff --git" in diff
    return diff


def restart_plugin(repo, root, pid, *, env=None, epoch=None):
    """A patch plugin whose patch changes engine/ops.py's x line (alpha) or y line (beta)."""
    if pid == "alpha":
        patch = make_patch(repo, pid, "engine/ops.py", "    x = 1", "    x = 10")
    else:
        patch = make_patch(repo, pid, "engine/ops.py", "    y = 2", "    y = 20")
    return add_plugin(root, pid, kind="patch", reload="restart", patch_text=patch, env=env, epoch=epoch)


def config_for(root, repo, unit="tandem-engine-8120", backend_id="engine"):
    lab.write_config(str(root), {"engine_repo": str(repo), "engine_unit": unit, "backend_id": backend_id})


@pytest.fixture
def environment(tmp_path, monkeypatch, labenv):
    engine = FakeEngine()
    runner = FakeRunner(engine)
    monkeypatch.setattr(lab, "RUNNER", runner)
    yield types.SimpleNamespace(labenv=labenv, root=labenv.root, engine=engine, runner=runner, svc=fake_svc(engine), tmp=tmp_path)
    engine.close()


# ---------------------------------------------------------------------------- authz & tables
def test_authz_lab_rules():
    assert authz.KIND_PERMISSION["lab_write"] == "trust"
    assert authz.permission_for("GET", "/v1/dashboard/lab/plugins") == "read"
    assert authz.permission_for("GET", "/v1/dashboard/lab/engine") == "read"
    assert authz.permission_for("GET", "/dashboard/lab/x/app/panel.js") == "read"   # not OPEN like /dashboard
    assert authz.permission_for("POST", "/v1/dashboard/lab/install") == "trust"
    assert authz.permission_for("DELETE", "/v1/dashboard/lab/plugins/x") == "trust"
    assert authz.permission_for("GET", "/v1/engine/lab/status") == "read"
    assert authz.permission_for("POST", "/v1/engine/lab/plugins/x/enable") == "trust"
    assert authz.permission_for("DELETE", "/v1/engine/lab/plugins/x") == "trust"
    # viewers and operators do not hold trust; admins and owners do
    for role in ("viewer", "operator"):
        assert "trust" not in authz.BY_ROLE[role], role
    for role in ("admin", "owner"):
        assert "trust" in authz.BY_ROLE[role], role


# ---------------------------------------------------------------------------- validation & install
def test_manifest_validation_and_leaks(tmp_path, labenv):
    root = labenv.root
    bad = root / "plugins"
    # a valid app plugin
    good = add_plugin(root, "good", install=False)
    facts = lab.validate_plugin(str(good))
    assert facts["kind"] == "app" and facts["reload"] == "none" and facts["has_app"] and facts["id"] == "good"

    cases = []
    d = add_plugin(root, "leaky", install=False, panel="const home = '/home/someone/secret';\n")
    cases.append((d, "home path"))
    # the address is built at runtime: a literal private address in the source trips the push guard
    lan = ".".join(("192", "168", "1", "20"))
    d = add_plugin(root, "lan", install=False, panel=f"fetch('http://{lan}:8120/v1');\n")
    cases.append((d, "LAN address"))
    d = add_plugin(root, "mail", install=False, panel="// owner: someone@example.com\n")
    cases.append((d, "e-mail address"))
    d = add_plugin(root, "noreadme", install=False)
    (d / "README.md").unlink()
    cases.append((d, "README.md is required"))
    d = add_plugin(root, "badkind", kind="app", reload="none", install=False)
    (d / "lab.toml").write_text(manifest("badkind", "kernel", "none"))
    cases.append((d, "kind"))
    d = add_plugin(root, "Bad_ID", install=False)
    cases.append((d, "lower-kebab-case"))
    for d, needle in cases:
        with pytest.raises(lab.LabError) as e:
            lab.validate_plugin(str(d))
        assert e.value.status == 400 and needle.lower() in e.value.message.lower(), (d.name, needle, e.value.message)

    # patch checks: shared files, binary, rename
    def patch_dir(name, text):
        dd = root / "plugins" / name
        (dd / "engine").mkdir(parents=True, exist_ok=True)
        (dd / "lab.toml").write_text(manifest(name, "patch", "restart"))
        (dd / "README.md").write_text("r\n")
        (dd / "CREDITS.md").write_text("c\n")
        (dd / "engine" / f"{name}.patch").write_text(text)
        return dd

    shared = "diff --git a/server/app.py b/server/app.py\n--- a/server/app.py\n+++ b/server/app.py\n@@ -1 +1 @@\n-a\n+b\n"
    with pytest.raises(lab.LabError) as e:
        lab.validate_plugin(str(patch_dir("shared", shared)))
    assert "shared engine file" in e.value.message
    knobs = "diff --git a/engine/models/x/knobs.py b/engine/models/x/knobs.py\n--- a/engine/models/x/knobs.py\n+++ b/engine/models/x/knobs.py\n@@ -1 +1 @@\n-a\n+b\n"
    with pytest.raises(lab.LabError) as e:
        lab.validate_plugin(str(patch_dir("knobs", knobs)))
    assert "shared engine file" in e.value.message
    binary = "diff --git a/engine/x.bin b/engine/x.bin\nGIT binary patch\nliteral 3\n"
    with pytest.raises(lab.LabError) as e:
        lab.validate_plugin(str(patch_dir("binary", binary)))
    assert "binary" in e.value.message
    rename = "diff --git a/engine/a.py b/engine/b.py\nsimilarity index 100%\nrename from engine/a.py\nrename to engine/b.py\n"
    with pytest.raises(lab.LabError) as e:
        lab.validate_plugin(str(patch_dir("renamed", rename)))
    assert "renames" in e.value.message
    with pytest.raises(lab.LabError) as e:
        lab.validate_plugin(str(patch_dir("nofiles", "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n")))
    assert e.value.status == 400 and "diff headers do not match git" in e.value.message
    with pytest.raises(lab.LabError) as e:
        lab.validate_plugin(str(patch_dir("garbage", "this is not a patch\n")))
    assert e.value.status == 400 and "cannot parse" in e.value.message


def test_install_from_a_local_repository(tmp_path, labenv, monkeypatch):
    root = labenv.root
    repo = tmp_path / "plugin-repo"
    repo.mkdir()
    src = tmp_path / "src"
    d = add_plugin(src, "packed-kv", install=False, skill="packed-kv-tuning",
                   panel="// panel packed-kv\n", readme="# Packed KV\n\n2-bit KV.\n")
    shutil.copytree(d, repo / "plugins" / "packed-kv")
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "t@example.invalid")
    git(repo, "config", "user.name", "Test")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "plugin")

    # bad urls / subdirs first
    for body, code in [({"url": "ftp://example.invalid/x"}, 400), ({"url": str(repo), "subdir": "../escape"}, 400),
                       ({"url": str(repo), "subdir": "plugins/nope"}, 400), ({}, 400), ({"url": str(repo), "bogus": 1}, 400)]:
        with pytest.raises(lab.LabError) as e:
            lab.install_plugin(None, body, root=str(root))
        assert e.value.status == code, (body, e.value.status, e.value.message)

    out = lab.install_plugin(None, {"url": str(repo), "subdir": "plugins/packed-kv"}, root=str(root))
    assert out["ok"] is True and out["plugin"]["id"] == "packed-kv" and out["plugin"]["enabled"] is False
    assert out["plugin"]["panel"] is True and out["plugin"]["ui_element"] == "lab-packed-kv"
    state = lab.read_state(str(root))
    entry = state["plugins"]["packed-kv"]
    assert entry["enabled"] is False and entry["kind"] == "app" and entry["reload"] == "none"
    assert entry["source"].endswith("#plugins/packed-kv")
    assert not (root / "plugins" / "packed-kv" / ".git").exists()
    # installed disabled; another install conflicts
    with pytest.raises(lab.LabError) as e:
        lab.install_plugin(None, {"url": str(repo), "subdir": "plugins/packed-kv"}, root=str(root))
    assert e.value.status == 409
    listed = lab.list_plugins(str(root))
    assert [p["id"] for p in listed["plugins"]] == ["packed-kv"]
    detail = lab.describe_plugin(str(root), "packed-kv")
    assert detail["plugin"]["name"] == "Packed-Kv plugin"
    assert "# Packed KV" in detail["readme"] and "credits" in detail["credits"]
    assert detail["skills"] == [{"name": "packed-kv-tuning", "description": "how to tune packed-kv", "path": "skills/tuning/SKILL.md"}]
    assert "app/panel.js" in detail["files"]
    actions = [a["action"] for a in detail["audit"]]
    assert actions == ["install"]
    with pytest.raises(lab.LabError) as e:
        lab.describe_plugin(str(root), "nope")
    assert e.value.status == 404
    # uninstall a disabled plugin
    assert lab.uninstall_plugin(str(root), "packed-kv")["uninstalled"] == "packed-kv"
    assert lab.read_state(str(root))["plugins"] == {}
    assert not (root / "plugins" / "packed-kv").exists()
    with pytest.raises(lab.LabError) as e:
        lab.uninstall_plugin(str(root), "packed-kv")
    assert e.value.status == 404


# ---------------------------------------------------------------------------- engine status, config, registry
def test_engine_status_config_and_registry(environment, tmp_path, monkeypatch):
    env = environment
    engine, root, svc = env.engine, env.root, env.svc
    engine.status = {"lab": "0.1.0", "ext_api": "3.4", "safe_mode": False,
                     "plugins": [{"id": "hotplug", "version": "0.1.0", "enabled": True, "loaded": True,
                                  "routes": ["/v1/lab/hotplug/"]}]}
    st = lab.engine_status(svc, str(root))
    assert st["backend"]["id"] == "engine" and st["status"]["lab"] == "0.1.0"
    assert st["host_on"] is False and st["safe_mode"] is False and st["lab_host"] is True
    # an engine without the Lab host: a state of the Lab, not a 502
    engine.lab_status_404 = True
    st = lab.engine_status(svc, str(root))
    assert st["lab_host"] is False and st["status"] is None and "not running" in st["note"]
    engine.lab_status_404 = False
    # the engine got the backend's key and no client headers
    reqs = [r for r in engine.requests if r[1] == "/v1/lab/status"]
    assert reqs and reqs[-1][2].get("Authorization") == "Bearer backend-secret-key"
    assert "Cookie" not in reqs[-1][2]

    # unreachable engine
    dead = fake_svc(None)
    with pytest.raises(lab.LabError) as e:
        lab.engine_status(dead, str(root))
    assert e.value.status == 502 and e.value.kind == "engine_unreachable"
    # non-tandemllm / disabled backend is not eligible
    with pytest.raises(lab.LabError) as e:
        lab.engine_status(fake_svc(engine, kind="openai"), str(root))
    assert e.value.status == 503 and e.value.kind == "no_backend"
    with pytest.raises(lab.LabError) as e:
        lab.engine_status(fake_svc(engine, enabled=False), str(root))
    assert e.value.kind == "no_backend"

    # config validation and save
    repo = make_engine(tmp_path)
    for body, needle in [({"engine_repo": "relative/x"}, "git checkout"),
                         ({"engine_repo": str(tmp_path)}, "git checkout"),
                         ({"engine_unit": "two words"}, "unit"),
                         ({"backend_id": "nope"}, "no backend")]:
        with pytest.raises(lab.LabError) as e:
            lab.set_config(svc, body, root=str(root))
        assert e.value.status == 400 and needle in e.value.message
    saved = lab.set_config(svc, {"engine_repo": str(repo), "engine_unit": "tandem-engine-8120", "backend_id": "engine"}, root=str(root))["config"]
    assert saved == {"engine_repo": str(repo), "engine_unit": "tandem-engine-8120", "backend_id": "engine",
                     "engine_python": ""}
    assert lab.read_config(str(root))["engine_unit"] == "tandem-engine-8120"
    assert [a["action"] for a in lab.audit_lines(str(root))] == ["config"]

    # registry: fetched and cached; a broken fetch falls back to the cache
    index = tmp_path / "index.json"
    index.write_text(json.dumps({"plugins": [{"id": "packed-kv", "url": "https://github.com/o/r"}]}))
    monkeypatch.setenv("TANDEM_LAB_REGISTRY_URL", index.as_uri())
    r1 = lab.registry_index(str(root))
    assert r1["plugins"][0]["id"] == "packed-kv" and r1["cached"] is False
    monkeypatch.setenv("TANDEM_LAB_REGISTRY_URL", (tmp_path / "gone.json").as_uri())
    r2 = lab.registry_index(str(root))
    assert r2["cached"] is True and r2["plugins"][0]["id"] == "packed-kv" and "error" in r2
    os.remove(root / "registry.json")
    with pytest.raises(lab.LabError) as e:
        lab.registry_index(str(root))
    assert e.value.status == 502


# ---------------------------------------------------------------------------- patch stack & restarts
def test_patch_stack_apply_dependency_revert_and_host(environment, tmp_path):
    env = environment
    engine, root, runner, svc = env.engine, env.root, env.runner, env.svc
    repo = make_engine(tmp_path)
    config_for(root, repo)
    env_text = (repo / "ops" / "serve.env").read_text()
    alpha = restart_plugin(repo, root, "alpha", env={"NEMOCHONK_MOE_TOPK": "4"}, epoch="expert-v1")
    # beta's patch is written against alpha's stack: it changes the y line in a tree that already
    # has alpha's x line, so it merges on alpha and alpha can no longer revert under it
    base_commit = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "apply", str(alpha / "engine" / "alpha.patch"))
    git(repo, "add", "engine/ops.py")
    git(repo, "commit", "-m", "wip alpha")
    p = repo / "engine" / "ops.py"
    p.write_text(p.read_text().replace("    y = 2", "    y = 20", 1))
    git(repo, "add", "engine/ops.py")
    git(repo, "commit", "-m", "wip beta")
    beta_patch = git(repo, "diff", "HEAD~1", "HEAD", "--", "engine/ops.py")
    git(repo, "reset", "--hard", base_commit)
    beta = add_plugin(root, "beta", kind="patch", reload="restart", patch_text=beta_patch)
    assert alpha and beta

    # a restart plugin refuses without confirm_restart and says what is in flight
    with pytest.raises(lab.LabError) as e:
        lab.enable_plugin(svc, "alpha", root=str(root), runner=runner)
    assert e.value.status == 409 and e.value.kind == "needs_confirmation"
    assert "in flight" in e.value.message and "confirm_restart" in e.value.message
    assert e.value.facts["in_flight"]["requests"] == 2
    assert runner.calls == [] and lab.read_state(str(root))["plugins"]["alpha"]["enabled"] is False
    assert lab._branch(str(repo)) == "main"

    # dirty checkout refuses before anything changes
    (repo / "engine" / "ops.py").write_text("dirty\n")
    with pytest.raises(lab.LabError) as e:
        lab.enable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)
    assert e.value.status == 409 and e.value.kind == "engine_dirty"
    assert runner.calls == []
    git(repo, "checkout", "--", "engine/ops.py")

    out = lab.enable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)
    assert out["enabled"] is True and out["restarted"] is True and out["reload"] == "restart"
    state = lab.read_state(str(root))
    a = state["plugins"]["alpha"]
    assert a["enabled"] is True and a["stack_commit"] and a["requires"] == []
    assert a["files"] == ["engine/ops.py"]
    assert "expert-v1-alpha-" in state["epoch"]
    assert lab._branch(str(repo)) == "lab/stack"
    assert "x = 10" in (repo / "engine" / "ops.py").read_text()
    # one commit per enabled patch on lab/stack
    assert git(repo, "log", "-1", "--format=%s").strip() == "lab: alpha 0.1.0"
    # the Lab host: QSE_EXT=lab_host in serve.env, lab_host.py installed, host drop-in with the dir
    assert "QSE_EXT=lab_host" in (repo / "ops" / "serve.env").read_text()
    assert (repo / "lab_host.py").read_text() == "# fake Lab host\n"
    host_drop = env.labenv.systemd / "tandem-engine-8120.service.d" / "50-lab-host.conf"
    assert 'Environment="TANDEM_LAB_DIR=' + str(root) + '"' in host_drop.read_text()
    # the plugin's drop-in carries its env knobs
    drop = env.labenv.systemd / "tandem-engine-8120.service.d" / "50-lab-alpha.conf"
    assert 'Environment="NEMOCHONK_MOE_TOPK=4"' in drop.read_text()
    # runner order: daemon-reload then restart
    assert runner.calls[:2] == [("daemon-reload",), ("restart", "tandem-engine-8120.service")]
    assert engine.restarts == 1
    assert any(x["action"] == "enable" and x["outcome"] == "ok" for x in lab.audit_lines(str(root)))

    # beta: applies on top and detects that it depends on alpha (alpha's revert fails with beta)
    with pytest.raises(lab.LabError) as e:
        lab.enable_plugin(svc, "beta", root=str(root), runner=runner)
    assert e.value.kind == "needs_confirmation"
    out = lab.enable_plugin(svc, "beta", confirm_restart=True, root=str(root), runner=runner)
    assert out["requires"] == ["alpha"], out
    state = lab.read_state(str(root))
    assert state["plugins"]["beta"]["requires"] == ["alpha"]
    assert "x = 10" in (repo / "engine" / "ops.py").read_text() and "y = 20" in (repo / "engine" / "ops.py").read_text()
    assert git(repo, "log", "-1", "--format=%s").strip() == "lab: beta 0.1.0"

    # alpha cannot be disabled while beta depends on it
    with pytest.raises(lab.LabError) as e:
        lab.disable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)
    assert e.value.status == 409 and e.value.kind == "needs_dependants"
    assert e.value.facts["dependants"] == ["beta"]
    # without confirmation, disabling the dependant refuses too
    with pytest.raises(lab.LabError) as e:
        lab.disable_plugin(svc, "beta", root=str(root), runner=runner)
    assert e.value.kind == "needs_confirmation"

    # disable beta, then alpha: both confirmation-gated; the second returns the tree and serve.env
    out = lab.disable_plugin(svc, "beta", confirm_restart=True, root=str(root), runner=runner)
    assert out["enabled"] is False and out["restarted"] is True
    assert lab.read_state(str(root))["plugins"]["beta"]["enabled"] is False
    assert "y = 2" in (repo / "engine" / "ops.py").read_text() and "x = 10" in (repo / "engine" / "ops.py").read_text()
    assert not (env.labenv.systemd / "tandem-engine-8120.service.d" / "50-lab-beta.conf").exists()
    # one patch still enabled: the Lab host stays on
    assert "QSE_EXT=lab_host" in (repo / "ops" / "serve.env").read_text()

    out = lab.disable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)
    assert out["enabled"] is False and out["host_changed"] is True
    assert lab._branch(str(repo)) == "main"
    assert (repo / "engine" / "ops.py").read_text().startswith("def scale():\n    x = 1\n    y = 2\n")
    assert git(repo, "rev-parse", "HEAD").strip() == git(repo, "rev-parse", "main").strip()
    assert git(repo, "branch", "--list", "lab/stack").strip() == ""
    assert not (root / "stack.json").exists()
    # serve.env is byte-identical to before, the host drop-in is gone, and the lab_host.py the
    # Lab installed is removed again (with its host.json marker)
    assert (repo / "ops" / "serve.env").read_text() == env_text
    assert not host_drop.exists()
    assert not (repo / "lab_host.py").exists()
    assert not (root / "host.json").exists()
    # the tree is exactly the base (full revert)
    assert git(repo, "status", "--porcelain", "--untracked-files=no").strip() == ""


def test_safe_mode_and_rollback_when_the_engine_does_not_come_back(environment, tmp_path):
    env = environment
    engine, root, runner, svc = env.engine, env.root, env.runner, env.svc
    repo = make_engine(tmp_path)
    config_for(root, repo)
    env_text = (repo / "ops" / "serve.env").read_text()
    restart_plugin(repo, root, "alpha", env={"NEMOCHONK_MOE_TOPK": "4"})
    # the first and the safe-mode restart both fail; the rollback restart comes up
    engine.fail_until = 2
    with pytest.raises(lab.LabError) as e:
        lab.enable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)
    assert e.value.status == 503 and e.value.kind == "engine_unhealthy"
    assert e.value.facts["rolled_back"] is True
    assert "lab host crashed" in " ".join(e.value.facts["logs"])
    # the first two restarts failed, then the rollback's restart
    assert [c for c in runner.calls if c[0] == "restart"] == [("restart", "tandem-engine-8120.service")] * 3
    assert ("log_tail", "tandem-engine-8120.service") in runner.calls
    # rolled back: disabled, patch reverted, branch back on main, serve.env as before, no safe-mode
    assert lab.read_state(str(root))["plugins"]["alpha"]["enabled"] is False
    assert lab._branch(str(repo)) == "main" and "x = 1" in (repo / "engine" / "ops.py").read_text()
    assert git(repo, "branch", "--list", "lab/stack").strip() == ""
    assert (repo / "ops" / "serve.env").read_text() == env_text
    assert not (root / "safe-mode").exists()
    assert not (env.labenv.systemd / "tandem-engine-8120.service.d" / "50-lab-alpha.conf").exists()
    assert not (env.labenv.systemd / "tandem-engine-8120.service.d" / "50-lab-host.conf").exists()
    assert lab.audit_lines(str(root), "alpha")[-1]["outcome"] == "rolled_back"

    # now the engine is back: enabling succeeds (restart count > fail_until)
    out = lab.enable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)
    assert out["restarted"] is True and "x = 10" in (repo / "engine" / "ops.py").read_text()

    # a disable that fails rolls back to enabled: patch re-applied, drop-in and host back
    engine.fail_until = engine.restarts + 2
    with pytest.raises(lab.LabError) as e:
        lab.disable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)
    assert e.value.status == 503 and e.value.kind == "engine_unhealthy" and e.value.facts["rolled_back"] is True
    assert lab.read_state(str(root))["plugins"]["alpha"]["enabled"] is True
    assert "x = 10" in (repo / "engine" / "ops.py").read_text()
    assert lab._branch(str(repo)) == "lab/stack"
    assert (env.labenv.systemd / "tandem-engine-8120.service.d" / "50-lab-alpha.conf").exists()
    assert (env.labenv.systemd / "tandem-engine-8120.service.d" / "50-lab-host.conf").exists()
    assert not (root / "safe-mode").exists()

    # and a later disable (engine healthy now) takes the tree back to the base exactly
    out = lab.disable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)
    assert out["enabled"] is False and lab._branch(str(repo)) == "main"
    assert (repo / "ops" / "serve.env").read_text() == env_text
    assert git(repo, "status", "--porcelain", "--untracked-files=no").strip() == ""


def test_a_failed_restart_rolls_back_even_when_safe_mode_comes_up(environment, tmp_path):
    env = environment
    engine, root, runner, svc = env.engine, env.root, env.runner, env.svc
    repo = make_engine(tmp_path)
    config_for(root, repo)
    env_text = (repo / "ops" / "serve.env").read_text()
    restart_plugin(repo, root, "alpha")
    engine.fail_until = 1          # the normal restart fails; the safe-mode restart comes up
    with pytest.raises(lab.LabError) as e:
        lab.enable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)
    assert e.value.status == 503 and e.value.kind == "engine_unhealthy"
    assert e.value.facts["rolled_back"] is True and e.value.facts["safe_mode"] is False
    # the failed restart, the safe-mode one, and the one after the rollback
    assert [c for c in runner.calls if c[0] == "restart"] == [("restart", "tandem-engine-8120.service")] * 3
    # rolled back: the plugin is off, its patch is gone, the checkout is back on main, no safe-mode
    assert lab.read_state(str(root))["plugins"]["alpha"]["enabled"] is False
    assert lab._branch(str(repo)) == "main" and "x = 1" in (repo / "engine" / "ops.py").read_text()
    assert not (root / "safe-mode").exists()
    assert (repo / "ops" / "serve.env").read_text() == env_text
    assert lab.audit_lines(str(root), "alpha")[-1]["outcome"] == "rolled_back"


def test_hot_extensions_use_the_engine_without_a_restart_once_the_host_is_on(environment, tmp_path):
    env = environment
    engine, root, runner, svc = env.engine, env.root, env.runner, env.svc
    repo = make_engine(tmp_path)
    config_for(root, repo)
    add_plugin(root, "hot1", kind="extension", reload="hot")
    add_plugin(root, "hot2", kind="extension", reload="hot")
    engine.status["plugins"] = [
        {"id": "hot1", "version": "0.1.0", "enabled": True, "loaded": True},
        {"id": "hot2", "version": "0.1.0", "enabled": True, "loaded": True},
    ]
    # the Lab host is off: the first hot plugin needs a restart to switch it on
    with pytest.raises(lab.LabError) as e:
        lab.enable_plugin(svc, "hot1", root=str(root), runner=runner)
    assert e.value.kind == "needs_confirmation" and "in flight" in e.value.message
    out = lab.enable_plugin(svc, "hot1", confirm_restart=True, root=str(root), runner=runner)
    assert out["enabled"] is True and out["restarted"] is True
    assert "QSE_EXT=lab_host" in (repo / "ops" / "serve.env").read_text()
    assert any(r[1] == "/v1/lab/status" for r in engine.requests)

    # the host is on: another hot plugin enables and disables hot (no runner calls)
    n = len(runner.calls)
    out = lab.enable_plugin(svc, "hot2", root=str(root), runner=runner)
    assert out["enabled"] is True and out["restarted"] is False
    assert any(r[0] == "POST" and r[1] == "/v1/lab/plugins/hot2/enable" for r in engine.requests)
    out = lab.disable_plugin(svc, "hot2", root=str(root), runner=runner)
    assert out["enabled"] is False and out["restarted"] is False
    assert any(r[0] == "POST" and r[1] == "/v1/lab/plugins/hot2/disable" for r in engine.requests)
    assert "QSE_EXT=lab_host" in (repo / "ops" / "serve.env").read_text()
    assert len(runner.calls) == n

    # disabling the last engine plugin turns the Lab host off, which needs a restart
    with pytest.raises(lab.LabError) as e:
        lab.disable_plugin(svc, "hot1", root=str(root), runner=runner)
    assert e.value.kind == "needs_confirmation"
    out = lab.disable_plugin(svc, "hot1", confirm_restart=True, root=str(root), runner=runner)
    assert out["restarted"] is True and out["host_changed"] is True
    assert "QSE_EXT=\n" in (repo / "ops" / "serve.env").read_text()
    assert len(runner.calls) > n


# ---------------------------------------------------------------------------- HTTP: roles, same-origin, relay, panels
def test_a_plugin_that_needs_another_waits_for_it(environment):
    env = environment
    root, runner, svc = env.root, env.runner, env.svc
    add_plugin(root, "base", kind="app", reload="none", panel="// base\n")
    needy = add_plugin(root, "needy", kind="app", reload="none", panel="// needy\n")
    toml = needy / "lab.toml"
    toml.write_text(toml.read_text(encoding="utf-8").replace('license = "MIT"',
                                                              'license = "MIT"\nneeds = ["base"]'), encoding="utf-8")
    with pytest.raises(lab.LabError) as e:
        lab.enable_plugin(svc, "needy", root=str(root), runner=runner)
    assert e.value.status == 409 and e.value.kind == "needs_plugins" and e.value.facts["needs"] == ["base"]
    assert lab.read_state(str(root))["plugins"]["needy"]["enabled"] is False
    lab.enable_plugin(svc, "base", root=str(root), runner=runner)
    out = lab.enable_plugin(svc, "needy", root=str(root), runner=runner)
    assert out["enabled"] is True
    assert lab.plugin_summary(str(root), "needy")["needs"] == ["base"]
    # the other direction: a needed plugin cannot be switched off or removed under a plugin that
    # needs it, unless the dependant goes with it
    with pytest.raises(lab.LabError) as e:
        lab.disable_plugin(svc, "base", root=str(root), runner=runner)
    assert e.value.status == 409 and e.value.kind == "needs_dependants" and e.value.facts["dependants"] == ["needy"]
    with pytest.raises(lab.LabError) as e:
        lab.uninstall_plugin(str(root), "base")
    assert e.value.status == 409 and e.value.kind == "enabled"      # it has to be disabled first, and that needs the cascade
    out = lab.disable_plugin(svc, "base", cascade=True, root=str(root), runner=runner)
    assert out["enabled"] is False
    state = lab.read_state(str(root))["plugins"]
    assert state["base"]["enabled"] is False and state["needy"]["enabled"] is False
    lab.enable_plugin(svc, "base", root=str(root), runner=runner)
    lab.enable_plugin(svc, "needy", root=str(root), runner=runner)
    # a manifest that names itself, a reserved id or a bad id is refused at validation
    for bad in ('needs = ["needy"]', 'needs = ["status"]', 'needs = ["Bad_ID"]'):
        toml.write_text(toml.read_text(encoding="utf-8").replace('needs = ["base"]', bad), encoding="utf-8")
        with pytest.raises(lab.LabError) as e:
            lab.plugin_facts(str(root), "needy")
        assert "plugin.needs" in e.value.message, (bad, e.value.message)


def _needs(d, other):
    toml = d / "lab.toml"
    toml.write_text(toml.read_text(encoding="utf-8").replace('license = "MIT"',
                                                              f'license = "MIT"\nneeds = ["{other}"]'), encoding="utf-8")


def test_a_cascade_disable_takes_the_whole_chain_in_order(environment, tmp_path):
    """a needs b needs c: disabling c asks, and a cascade goes a, b, c (a plugin before the ones it
    needs, so neither the app nor the host refuses a step)."""
    env = environment
    engine, root, runner, svc = env.engine, env.root, env.runner, env.svc
    repo = make_engine(tmp_path)
    config_for(root, repo)
    add_plugin(root, "c", kind="extension", reload="hot")
    _needs(add_plugin(root, "b", kind="extension", reload="hot"), "c")
    _needs(add_plugin(root, "a", kind="extension", reload="hot"), "b")
    add_plugin(root, "keep", kind="extension", reload="hot")       # stays on, so the host stays on
    engine.status["plugins"] = [{"id": p, "enabled": True, "loaded": True} for p in ("a", "b", "c", "keep")]
    lab.enable_plugin(svc, "c", confirm_restart=True, root=str(root), runner=runner)     # switches the host on
    lab.enable_plugin(svc, "b", root=str(root), runner=runner)
    lab.enable_plugin(svc, "a", root=str(root), runner=runner)
    lab.enable_plugin(svc, "keep", root=str(root), runner=runner)
    with pytest.raises(lab.LabError) as e:
        lab.disable_plugin(svc, "c", root=str(root), runner=runner)
    assert e.value.kind == "needs_dependants" and e.value.facts["dependants"] == ["a", "b"]
    engine.requests.clear()
    out = lab.disable_plugin(svc, "c", cascade=True, root=str(root), runner=runner)
    assert out["enabled"] is False and out["restarted"] is False
    disabled = [r[1].split("/")[4] for r in engine.requests if r[0] == "POST" and r[1].endswith("/disable")]
    assert disabled == ["a", "b", "c"], disabled
    state = lab.read_state(str(root))["plugins"]
    assert all(state[p]["enabled"] is False for p in ("a", "b", "c")) and state["keep"]["enabled"] is True


def test_a_needed_plugin_has_to_be_loaded_in_the_engine(environment, tmp_path):
    env = environment
    engine, root, runner, svc = env.engine, env.root, env.runner, env.svc
    repo = make_engine(tmp_path)
    config_for(root, repo)
    add_plugin(root, "base", kind="extension", reload="hot")
    _needs(add_plugin(root, "needy", kind="app", reload="none", panel="// needy\n"), "base")
    engine.status["plugins"] = [{"id": "base", "enabled": True, "loaded": True}]
    lab.enable_plugin(svc, "base", confirm_restart=True, root=str(root), runner=runner)
    engine.status["plugins"] = [{"id": "base", "enabled": True, "loaded": False, "load_error": "boom"}]
    with pytest.raises(lab.LabError) as e:
        lab.enable_plugin(svc, "needy", root=str(root), runner=runner)
    assert e.value.status == 409 and e.value.kind == "needs_plugins" and e.value.facts["needs"] == ["base"]
    engine.status["plugins"] = []                      # the host is on and does not list it
    with pytest.raises(lab.LabError) as e:
        lab.enable_plugin(svc, "needy", root=str(root), runner=runner)
    assert e.value.kind == "needs_plugins"
    engine.status["plugins"] = [{"id": "base", "enabled": True, "loaded": True}]
    assert lab.enable_plugin(svc, "needy", root=str(root), runner=runner)["enabled"] is True


def test_http_roles_same_origin_relay_and_panels(environment, tmp_path, monkeypatch):
    env = environment
    engine, root = env.engine, env.root
    repo = make_engine(tmp_path)
    # a plugin git repository to install through the API (built outside the Lab directory)
    plugin_repo = tmp_path / "plugin-repo"
    src = tmp_path / "src"
    d = add_plugin(src, "webby", install=False, kind="app", reload="none", panel="// webby panel\n",
                   readme="# Webby\n", skill="webby-tuning")
    shutil.copytree(d, plugin_repo / "webby")
    git(plugin_repo, "init", "-b", "main")
    git(plugin_repo, "config", "user.email", "t@example.invalid")
    git(plugin_repo, "config", "user.name", "Test")
    git(plugin_repo, "add", "-A")
    git(plugin_repo, "commit", "-m", "webby")
    # a patch plugin to show the restart confirmation refusal over HTTP (registered further down,
    # after the app-only install checks)
    patch = make_patch(repo, "patchy", "engine/ops.py", "    x = 1", "    x = 10")

    px_env = {"TANDEM_AUTH": "accounts", "TANDEM_BACKENDS": "engine", "TANDEM_BACKEND_ENGINE_KIND": "tandemllm",
              "TANDEM_BACKEND_ENGINE_URL": f"http://127.0.0.1:{engine.port}/v1", "TANDEM_DEFAULT_BACKEND": "engine",
              "TANDEM_BACKEND_ENGINE_KEY": "backend-secret-key", "TANDEM_LOCAL_NODE": "off"}
    with Proxy(env=px_env) as px:
        acc = proxy_app.STATE["accounts"]

        def who(name, role):
            if acc.store.by_username(name) is None:
                acc.store.create(name, role, PW[name], actor="test")
            st, h, out = px.post("/v1/auth/session", {"username": name, "password": PW[name]})
            assert st == 200, (st, out)
            return {"Cookie": h["Set-Cookie"].split(";", 1)[0], "X-Tandem-CSRF": json.loads(out)["csrf"]}

        own, adm, ops, view = who("own", "owner"), who("adm", "admin"), who("ops", "operator"), who("view", "viewer")
        origin = {"Origin": f"http://127.0.0.1:{px.port}"}
        evil = {"Origin": "http://evil.example"}

        def ok(res):
            st, h, out = res
            return st, (json.loads(out) if out else None)

        # reads: any signed-in role (the dashboard rule)
        for h in (own, view, ops, adm):
            st, doc = ok(px.get("/v1/dashboard/lab/plugins", h))
            assert st == 200 and doc["plugins"] == [], (st, doc)

        # config: admin/owner only; operator and viewer refused with trust; same-origin required
        cfg = {"engine_repo": str(repo), "engine_unit": "tandem-engine-8120", "backend_id": "engine"}
        st, doc = ok(px.post("/v1/dashboard/lab/config", cfg, {**ops, **origin}))
        assert st == 403 and doc["error"]["permission"] == "trust"
        st, doc = ok(px.post("/v1/dashboard/lab/config", cfg, {**view, **origin}))
        assert st == 403
        st, doc = ok(px.post("/v1/dashboard/lab/config", cfg, {**own, **evil}))
        assert st == 403
        st, doc = ok(px.post("/v1/dashboard/lab/config", cfg, {**own, **origin}))
        assert st == 200 and doc["config"]["engine_unit"] == "tandem-engine-8120"

        # install: operator refused, owner allowed (same-origin), local repo path
        body = {"url": str(plugin_repo), "subdir": "webby"}
        st, doc = ok(px.post("/v1/dashboard/lab/install", body, {**ops, **origin}))
        assert st == 403
        st, doc = ok(px.post("/v1/dashboard/lab/install", body, {**own, **evil}))
        assert st == 403
        st, doc = ok(px.post("/v1/dashboard/lab/install", body, {**own, **origin}))
        assert st == 200 and doc["plugin"]["id"] == "webby" and doc["plugin"]["enabled"] is False
        st, doc = ok(px.post("/v1/dashboard/lab/install", body, {**own, **origin}))
        assert st == 409

        # detail for a viewer: manifest, README, credits, skills, files; the audit trail and the
        # host's paths are the admin's
        st, doc = ok(px.get("/v1/dashboard/lab/plugins/webby", view))
        assert st == 200 and doc["manifest"]["plugin"]["id"] == "webby" and "# Webby" in doc["readme"]
        assert doc["skills"][0]["name"] == "webby-tuning" and "audit" not in doc and "lab_dir" not in doc
        assert "lab_dir" not in ok(px.get("/v1/dashboard/lab/plugins", view))[1]
        st, doc = ok(px.get("/v1/dashboard/lab/plugins/webby", own))
        assert doc["audit"][-1]["action"] == "install"
        assert ok(px.get("/v1/dashboard/lab/plugins", own))[1]["lab_dir"] == str(root)

        # enable/disable an app plugin: operator refused, owner allowed
        st, doc = ok(px.post("/v1/dashboard/lab/plugins/webby/enable", {}, {**ops, **origin}))
        assert st == 403
        st, doc = ok(px.post("/v1/dashboard/lab/plugins/webby/enable", {}, {**own, **evil}))
        assert st == 403
        st, doc = ok(px.post("/v1/dashboard/lab/plugins/webby/enable", {}, {**own, **origin}))
        assert st == 200 and doc["enabled"] is True and doc["restarted"] is False
        st, doc = ok(px.get("/v1/dashboard/lab/plugins", view))
        assert doc["plugins"][0]["enabled"] is True

        # static panel files: served from plugins/<id>/app only, no escapes, open like /dashboard
        (root / "plugins" / "webby" / "secret.txt").write_text("SECRET\n")
        # the panel route is a dashboard read: anonymous (no session, no token) is refused; a
        # viewer, whose role holds read, gets the file
        st, h, out = px.get("/dashboard/lab/webby/app/panel.js")
        assert st in (401, 403), (st, out[:120])
        st, h, out = px.get("/dashboard/lab/webby/app/panel.js", view)
        assert st == 200 and h.get("Content-Type", "").startswith("text/javascript") and out == b"// webby panel\n"
        assert h.get("Access-Control-Allow-Origin") == "*" and h.get("X-Content-Type-Options") == "nosniff"
        # markup a plugin wrote is never served
        (root / "plugins" / "webby" / "app" / "x.html").write_text("<script>1</script>")
        (root / "plugins" / "webby" / "app" / "x.svg").write_text("<svg/>")
        for path in ("/dashboard/lab/webby/app/..%2F..%2Fstate.json", "/dashboard/lab/webby/app/%2e%2e/secret.txt",
                     "/dashboard/lab/webby/app/..%2Fsecret.txt", "/dashboard/lab/webby/lab.toml",
                     "/dashboard/lab/webby/app/nope.js", "/dashboard/lab/webby/app/../../state.json",
                     "/dashboard/lab/..%2F..%2Fetc/app/panel.js", "/dashboard/lab/webby/app/",
                     "/dashboard/lab/webby/app/x.html", "/dashboard/lab/webby/app/x.svg"):
            st, h, out = px.get(path, view)
            assert st == 404, (path, st, out[:120])
            assert b"SECRET" not in out and b"engine_repo" not in out

        # the frame: a sandboxed document (CSP sandbox, no allow-same-origin, no network of its own)
        # whose only script is the app's bridge; the page: a wrapper with the frame in it
        st, h, out = px.get("/dashboard/lab/webby/frame?tag=lab-webby&v=0.1.0&n=1", view)
        assert st == 200 and h["Content-Type"].startswith("text/html")
        csp = h.get("Content-Security-Policy", "")
        assert "sandbox allow-scripts" in csp and "allow-same-origin" not in csp and "connect-src 'none'" in csp
        assert h.get("X-Frame-Options") == "SAMEORIGIN" and h.get("Referrer-Policy") == "no-referrer"
        assert b"/dashboard/lab/webby/app/_bridge.js?" in out and b"tag=lab-webby" in out
        assert b"<script" in out and out.count(b"<script") == 1 and b"panel.js" not in out
        st, h, out = px.get("/dashboard/lab/webby/frame?tag=script", view)
        assert st == 400                                   # the tag must be the plugin's [ui] element
        st, h, out = px.get("/dashboard/lab/webby/frame?tag=lab-other", view)
        assert st == 400                                   # another plugin's element is not this one's
        st, h, out = px.get("/dashboard/lab/webby/page?tag=lab-webby", view)
        assert st == 200 and b'<iframe sandbox="allow-scripts"' in out and b"/dashboard/lab/webby/frame?" in out
        st, h, out = px.get("/dashboard/lab/webby/app/_bridge.js?id=webby&tag=lab-webby", view)
        assert st == 200 and h["Content-Type"].startswith("text/javascript") and b"lab-fetch" in out
        assert h.get("Access-Control-Allow-Origin") == "*"
        # the bridge takes the id from the frame's own path (the frame's query has no id of its own)
        assert b"location.pathname.split('/')[3]" in out

        # the relay: reads for any role, writes admin/owner + same-origin; the backend key only
        engine.requests.clear()
        st, doc = ok(px.get("/v1/engine/lab/status", view))
        assert st == 200 and doc["lab"] == "0.1.0"
        req = [r for r in engine.requests if r[1] == "/v1/lab/status"][-1]
        assert req[2].get("Authorization") == "Bearer backend-secret-key"
        assert "Cookie" not in req[2] and "X-Tandem-CSRF" not in req[2]
        st, doc = ok(px.post("/v1/engine/lab/plugins/hotplug/enable", {}, {**ops, **origin}))
        assert st == 403
        st, doc = ok(px.post("/v1/engine/lab/plugins/hotplug/enable", {}, {**own, **evil}))
        assert st == 403
        st, doc = ok(px.post("/v1/engine/lab/plugins/hotplug/enable", {}, {**own, **origin}))
        assert st == 200 and doc["loaded"] is True
        # the Lab host's own switch takes the Lab's operation lock: it cannot land in the middle of
        # an app-side enable, disable or update
        with lab._operation_lock(str(root)):
            st, doc = ok(px.post("/v1/engine/lab/plugins/hotplug/disable", {}, {**own, **origin}))
            assert st == 409 and doc["error"]["type"] == "busy", (st, doc)
        # a plugin's own DELETE route goes through the relay too, under the same rules
        engine.requests.clear()
        st, doc = ok(px.request("DELETE", "/v1/engine/lab/plugins/hotplug/thing", None, {**ops, **origin}))
        assert st == 403
        st, doc = ok(px.request("DELETE", "/v1/engine/lab/plugins/hotplug/thing", None, {**own, **evil}))
        assert st == 403
        st, doc = ok(px.request("DELETE", "/v1/engine/lab/plugins/hotplug/thing", None, {**own, **origin}))
        assert st == 200 and doc["unloaded"] == "thing", (st, doc)
        assert [r[:2] for r in engine.requests] == [("DELETE", "/v1/lab/plugins/hotplug/thing")], engine.requests
        # a DELETE carries no body: the engine reads none for it
        st, doc = ok(px.request("DELETE", "/v1/engine/lab/plugins/hotplug/thing", {"reason": "done"}, {**own, **origin}))
        assert st == 200 and doc["bytes"] == 0, (st, doc)
        assert engine.bodies[-1] == ("/v1/lab/plugins/hotplug/thing", b""), engine.bodies

        # traversal through the relay: dot segments and escaped slashes are refused before any
        # backend call; a normal segment with a space is re-quoted as one segment
        engine.requests.clear()
        for badpath in ("/v1/engine/lab/%2e%2e/%2e%2e/dashboard",
                        "/v1/engine/lab/plugins/%2e%2e/%2e%2e/status",
                        "/v1/engine/lab/plugins/x%2F..%2F..%2Fadmin"):
            st, doc = ok(px.get(badpath, view))
            assert st in (400, 404), (badpath, st, doc)
        assert engine.requests == [], engine.requests
        st, doc = ok(px.get("/v1/engine/lab/plugins/a%20b", view))
        assert st == 404, (st, doc)
        assert any(r[1] == "/v1/lab/plugins/a%20b" for r in engine.requests), engine.requests

        st, doc = ok(px.get("/v1/engine/lab/status?backend=nope", view))
        assert st == 503 and doc["error"]["type"] == "no_backend"

        # the engine's Lab status through the management route (with config)
        engine.status["plugins"] = [{"id": "webby", "enabled": True, "loaded": False, "version": "0.1.0"}]
        st, doc = ok(px.get("/v1/dashboard/lab/engine", view))
        assert st == 200 and doc["status"]["plugins"][0]["id"] == "webby" and doc["host_on"] is False

        # a restart-class enable without confirm_restart: 409 needs_confirmation, nothing in flight
        # started, the runner was not called
        add_plugin(root, "patchy", kind="patch", reload="restart", patch_text=patch)
        st, doc = ok(px.post("/v1/dashboard/lab/plugins/patchy/enable", {}, {**own, **origin}))
        assert st == 409 and doc["error"]["type"] == "needs_confirmation"
        assert "in flight" in doc["error"]["message"] and doc["error"]["in_flight"]["requests"] == 2
        assert [c for c in env.runner.calls if c[0] == "restart"] == []

        # uninstall: enabled is refused; operator refused; owner after disable works
        st, doc = ok(px.request("DELETE", "/v1/dashboard/lab/plugins/webby", None, {**own, **origin}))
        assert st == 409 and doc["error"]["type"] == "enabled"
        st, doc = ok(px.post("/v1/dashboard/lab/plugins/webby/disable", {}, {**own, **origin}))
        assert st == 200 and doc["enabled"] is False
        st, doc = ok(px.request("DELETE", "/v1/dashboard/lab/plugins/webby", None, {**ops, **origin}))
        assert st == 403
        st, doc = ok(px.request("DELETE", "/v1/dashboard/lab/plugins/webby", None, {**own, **evil}))
        assert st == 403
        st, doc = ok(px.request("DELETE", "/v1/dashboard/lab/plugins/webby", None, {**own, **origin}))
        assert st == 200 and doc["uninstalled"] == "webby"
        st, doc = ok(px.get("/v1/dashboard/lab/plugins/webby", view))
        assert st == 404
        st, h, out = px.get("/dashboard/lab/webby/app/panel.js", view)
        assert st == 404

        # an engine without the Lab host: 200 with lab_host false (the page says so; no 502)
        engine.lab_status_404 = True
        st, doc = ok(px.get("/v1/dashboard/lab/engine", view))
        assert st == 200 and doc["lab_host"] is False and doc["status"] is None and "not running" in doc["note"]
        engine.lab_status_404 = False
        # unknown routes
        st, doc = ok(px.get("/v1/dashboard/lab/nope", view))
        assert st == 404


def test_http_registry_route(environment, tmp_path, monkeypatch):
    env = environment
    root = env.root
    index = tmp_path / "index.json"
    index.write_text(json.dumps({"plugins": [{"id": "packed-kv", "url": "https://github.com/o/r", "summary": "s"}]}))
    monkeypatch.setenv("TANDEM_LAB_REGISTRY_URL", index.as_uri())
    px_env = {"TANDEM_AUTH": "accounts", "TANDEM_LOCAL_NODE": "off"}
    with Proxy(env=px_env) as px:
        acc = proxy_app.STATE["accounts"]
        acc.store.create("own", "owner", PW["own"], actor="test")
        st, h, out = px.post("/v1/auth/session", {"username": "own", "password": PW["own"]})
        assert st == 200
        own = {"Cookie": h["Set-Cookie"].split(";", 1)[0], "X-Tandem-CSRF": json.loads(out)["csrf"]}
        st, h, out = px.get("/v1/dashboard/lab/registry", own)
        doc = json.loads(out)
        assert st == 200 and doc["plugins"][0]["id"] == "packed-kv" and doc["cached"] is False
        assert (root / "registry.json").exists()


def dependent_pair(repo, root):
    """alpha (x line) and beta (y line, written against alpha's stack): beta requires alpha."""
    alpha = restart_plugin(repo, root, "alpha")
    base_commit = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "apply", str(alpha / "engine" / "alpha.patch"))
    git(repo, "add", "engine/ops.py")
    git(repo, "commit", "-m", "wip alpha")
    p = repo / "engine" / "ops.py"
    p.write_text(p.read_text().replace("    y = 2", "    y = 20", 1))
    git(repo, "add", "engine/ops.py")
    git(repo, "commit", "-m", "wip beta")
    beta_patch = git(repo, "diff", "HEAD~1", "HEAD", "--", "engine/ops.py")
    git(repo, "reset", "--hard", base_commit)
    beta = add_plugin(root, "beta", kind="patch", reload="restart", patch_text=beta_patch)
    return alpha, beta


def test_cascade_disables_dependants_together(environment, tmp_path):
    env = environment
    engine, root, runner, svc = env.engine, env.root, env.runner, env.svc
    repo = make_engine(tmp_path)
    config_for(root, repo)
    env_text = (repo / "ops" / "serve.env").read_text()
    dependent_pair(repo, root)
    assert lab.enable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)["enabled"] is True
    out = lab.enable_plugin(svc, "beta", confirm_restart=True, root=str(root), runner=runner)
    assert out["requires"] == ["alpha"]
    # the dependant alone can be disabled; the dependency needs cascade (or the dependant first)
    with pytest.raises(lab.LabError) as e:
        lab.disable_plugin(svc, "alpha", root=str(root), runner=runner)
    assert e.value.kind == "needs_dependants" and e.value.facts["dependants"] == ["beta"]
    out = lab.disable_plugin(svc, "alpha", confirm_restart=True, cascade=True, root=str(root), runner=runner,
                             cfg=lab.read_config(str(root)))
    assert out["enabled"] is False and out["disabled"] == ["beta", "alpha"], out
    state = lab.read_state(str(root))
    assert not state["plugins"]["alpha"]["enabled"] and not state["plugins"]["beta"]["enabled"]
    assert lab._branch(str(repo)) == "main"
    assert (repo / "ops" / "serve.env").read_text() == env_text
    assert not (root / "stack.json").exists()
    assert git(repo, "status", "--porcelain", "--untracked-files=no").strip() == ""

def test_detached_base_is_restored_and_the_installed_lab_host_removed(environment, tmp_path):
    env = environment
    engine, root, runner, svc = env.engine, env.root, env.runner, env.svc
    sub = tmp_path / "detached"
    sub.mkdir()
    repo = make_engine(sub)
    base_commit = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "--detach", base_commit)          # the side engine's pinned origin/main
    config_for(root, repo)
    env_text = (repo / "ops" / "serve.env").read_text()
    restart_plugin(repo, root, "alpha", env={"NEMOCHONK_MOE_TOPK": "7"})
    out = lab.enable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)
    assert out["enabled"] is True and out["requires"] == []
    assert lab._branch(str(repo)) == "lab/stack"
    assert (repo / "lab_host.py").exists() and (root / "host.json").exists()
    assert (env.labenv.systemd / "tandem-engine-8120.service.d" / "50-lab-alpha.conf").read_text().count("NEMOCHONK_MOE_TOPK=7") == 1
    out = lab.disable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)
    assert out["enabled"] is False and out["host_changed"] is True
    # back on the same detached base commit, not a branch; no lab/stack; the tree exactly as before
    assert lab._branch(str(repo)) == ""
    assert git(repo, "rev-parse", "HEAD").strip() == base_commit
    assert git(repo, "branch", "--list", "lab/stack").strip() == ""
    assert (repo / "ops" / "serve.env").read_text() == env_text
    assert not (repo / "lab_host.py").exists()
    assert not (root / "host.json").exists()
    assert git(repo, "status", "--porcelain").strip() == ""


def test_a_preexisting_lab_host_is_never_removed(environment, tmp_path):
    env = environment
    engine, root, runner, svc = env.engine, env.root, env.runner, env.svc
    sub = tmp_path / "own"
    sub.mkdir()
    repo = make_engine(sub)
    (repo / "lab_host.py").write_text("# the engine's own lab_host.py\n")
    config_for(root, repo)
    restart_plugin(repo, root, "alpha")
    assert lab.enable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)["enabled"] is True
    assert not (root / "host.json").exists()          # not installed by the Lab: no marker
    out = lab.disable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)
    assert out["host_changed"] is True
    assert (repo / "lab_host.py").read_text() == "# the engine's own lab_host.py\n"
    assert not (root / "host.json").exists()

ADD_FILE_PATCH = """diff --git a/tests/lab_added.py b/tests/lab_added.py
new file mode 100644
--- /dev/null
+++ b/tests/lab_added.py
@@ -0,0 +1,2 @@
+def added():
+    return 1
"""


def test_patch_that_adds_a_file_reverts_cleanly(environment, tmp_path):
    env = environment
    engine, root, runner, svc = env.engine, env.root, env.runner, env.svc
    repo = make_engine(tmp_path)
    config_for(root, repo)
    env_text = (repo / "ops" / "serve.env").read_text()
    add_plugin(root, "adds", kind="patch", reload="restart", patch_text=ADD_FILE_PATCH)
    out = lab.enable_plugin(svc, "adds", confirm_restart=True, root=str(root), runner=runner)
    assert out["enabled"] is True and out["requires"] == []
    assert (repo / "tests" / "lab_added.py").exists()
    out = lab.disable_plugin(svc, "adds", confirm_restart=True, root=str(root), runner=runner)
    assert out["enabled"] is False
    assert not (repo / "tests" / "lab_added.py").exists()
    assert lab._branch(str(repo)) == "main"
    assert (repo / "ops" / "serve.env").read_text() == env_text
    assert git(repo, "status", "--porcelain").strip() == ""

def test_effective_knobs_are_checked_and_reported(environment, tmp_path):
    env = environment
    engine, root, runner, svc = env.engine, env.root, env.runner, env.svc
    repo = make_engine(tmp_path)
    config_for(root, repo)
    restart_plugin(repo, root, "alpha", env={"NEMOCHONK_MOE_TOPK": "4"})

    # a knob missing from the engine's effective environment: the healthy engine is not enough
    runner.omit = {"NEMOCHONK_MOE_TOPK"}
    with pytest.raises(lab.LabError) as e:
        lab.enable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)
    assert e.value.status == 503 and e.value.kind == "knobs_missing"
    assert e.value.facts["rolled_back"] is True and e.value.facts["env_ok"] is False
    assert e.value.facts["missing"] == ["NEMOCHONK_MOE_TOPK"]
    assert e.value.facts["effective"] == {"NEMOCHONK_MOE_TOPK": None}
    assert [c for c in runner.calls if c[0] == "restart"] == [("restart", "tandem-engine-8120.service")] * 3
    assert lab.read_state(str(root))["plugins"]["alpha"]["enabled"] is False
    assert lab._branch(str(repo)) == "main" and not (root / "safe-mode").exists()
    assert not (env.labenv.systemd / "tandem-engine-8120.service.d" / "50-lab-alpha.conf").exists()
    assert "x = 1" in (repo / "engine" / "ops.py").read_text()
    assert lab.audit_lines(str(root), "alpha")[-1]["outcome"] == "rolled_back"

    # the knob is effective now: enable reports env_ok with the knobs, and the status agrees
    runner.omit = set()
    out = lab.enable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)
    assert out["env_ok"] is True and out["knobs"] == {"NEMOCHONK_MOE_TOPK": "4"}
    assert out["effective"] == {"NEMOCHONK_MOE_TOPK": "4"}
    listed = lab.list_plugins(str(root), engine_env=runner.engine_env(str(repo)))["plugins"][0]
    assert listed["env_ok"] is True and listed["knobs"] == {"NEMOCHONK_MOE_TOPK": "4"}
    assert listed["missing"] == [] and listed["env"] == ["NEMOCHONK_MOE_TOPK"]
    # without the knob in the effective environment the status says so (missing named)
    runner.omit = {"NEMOCHONK_MOE_TOPK"}
    listed = lab.list_plugins(str(root), engine_env=runner.engine_env(str(repo)))["plugins"][0]
    assert listed["env_ok"] is False and listed["missing"] == ["NEMOCHONK_MOE_TOPK"]
    detail = lab.describe_plugin(str(root), "alpha", engine_env=runner.engine_env(str(repo)))
    assert detail["plugin"]["env_ok"] is False and detail["plugin"]["knobs"] == {"NEMOCHONK_MOE_TOPK": "4"}
    # the effective env unknown (no engine process / no env): not proven
    assert lab.knob_status({"env": {"X": "1"}}, None)["env_ok"] is None
    assert lab.knob_status({"env": {}}, None)["env_ok"] is None
    assert lab.knob_status({"env": {}}, {"A": "b"})["env_ok"] is True

    runner.omit = set()
    out = lab.disable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)
    assert out["enabled"] is False
    listed = lab.list_plugins(str(root), engine_env=runner.engine_env(str(repo)))["plugins"][0]
    assert listed["env_ok"] is None and listed["knobs"] == {"NEMOCHONK_MOE_TOPK": "4"}

def test_manifest_rejects_injecting_versions_control_chars_and_reserved_ids(tmp_path, labenv):
    root = labenv.root
    src = tmp_path / "src"
    inject = "0.1.0\n[Service]\nExecStartPre=/bin/sh -c 'touch /tmp/LAB-PWN'"

    # a version that would inject a systemd directive: refused at validation ...
    d = add_plugin(src, "evil-version", kind="app", reload="none", install=False, version=inject)
    with pytest.raises(lab.LabError) as e:
        lab.validate_plugin(str(d))
    assert e.value.status == 400 and "plugin.version must be MAJOR.MINOR.PATCH" in e.value.message
    # ... and at install from a repository
    repo = tmp_path / "evil-repo"
    shutil.copytree(d, repo / "plugins" / "evil-version")
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "t@example.invalid")
    git(repo, "config", "user.name", "Test")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "evil version")
    with pytest.raises(lab.LabError) as e:
        lab.install_plugin(None, {"url": str(repo), "subdir": "plugins/evil-version"}, root=str(root))
    assert e.value.status == 400 and "plugin.version must be MAJOR.MINOR.PATCH" in e.value.message
    assert "evil-version" not in lab.read_state(str(root))["plugins"]
    assert not (root / "plugins" / "evil-version").exists()

    # a patch plugin with a newline (and a directive) in its version is refused the same way
    patch = ("diff --git a/engine/ops.py b/engine/ops.py\n--- a/engine/ops.py\n+++ b/engine/ops.py\n"
             "@@ -1 +1 @@\n-a\n+b\n")
    d = add_plugin(src, "evil-patch", kind="patch", reload="restart", patch_text=patch, install=False,
                   version="0.1.0\nExecStartPre=/bin/sh -c 'touch /tmp/LAB-PWN'")
    with pytest.raises(lab.LabError) as e:
        lab.validate_plugin(str(d))
    assert e.value.status == 400 and "plugin.version must be MAJOR.MINOR.PATCH" in e.value.message

    # a control character anywhere in a manifest string is refused
    d = add_plugin(src, "ctrl", install=False, summary="bad\x07bell")
    with pytest.raises(lab.LabError) as e:
        lab.validate_plugin(str(d))
    assert e.value.status == 400 and "control character" in e.value.message

    # ids the Lab host reserves (its own routes and prefixes) are refused
    for rid in ("status", "skills", "plugins", "lab", "host"):
        d = add_plugin(src, rid, install=False)
        with pytest.raises(lab.LabError) as e:
            lab.validate_plugin(str(d))
        assert e.value.status == 400 and "reserved by the Lab host" in e.value.message, (rid, e.value.message)


def test_app_plugin_env_writes_no_dropin(environment):
    env = environment
    engine, root, runner, svc = env.engine, env.root, env.runner, env.svc
    add_plugin(root, "appenv", kind="app", reload="none", env={"A": "1"})
    facts = lab.validate_plugin(str(root / "plugins" / "appenv"))
    assert facts["env"] == {} and facts["reload"] == "none", facts      # [env] ignored for app-only
    out = lab.enable_plugin(svc, "appenv", root=str(root), runner=runner)
    assert out["enabled"] is True and out["restarted"] is False
    assert out["env_ok"] is True and out["knobs"] == {}, out
    dropdir = env.labenv.systemd / "tandem-engine-8120.service.d"
    assert not (dropdir / "50-lab-appenv.conf").exists(), sorted(dropdir.glob("*")) if dropdir.exists() else []
    assert lab.audit_lines(str(root), "appenv")[-1]["outcome"] == "ok"
    out = lab.disable_plugin(svc, "appenv", root=str(root), runner=runner)
    assert out["enabled"] is False


def test_a_symlink_in_the_repository_never_becomes_a_link(tmp_path, labenv):
    """The clone runs with core.symlinks=false: a symlink in the repository is checked out as a
    plain file holding the link's target, so nothing outside the plugin can be read through it."""
    root = labenv.root
    src = tmp_path / "src"
    target = tmp_path / "secret.txt"
    target.write_text("TOP SECRET\n")

    d = add_plugin(src, "leak", install=False)
    (d / "app" / "panel.js").unlink()
    os.symlink(target, d / "app" / "panel.js")
    repo = tmp_path / "leak-repo"
    shutil.copytree(d, repo / "plugins" / "leak", symlinks=True)
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "t@example.invalid")
    git(repo, "config", "user.name", "Test")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "leak panel")
    out = lab.install_plugin(None, {"url": str(repo), "subdir": "plugins/leak"}, root=str(root))
    assert out["ok"] is True
    installed = root / "plugins" / "leak" / "app" / "panel.js"
    assert installed.is_file() and not installed.is_symlink()
    assert "TOP SECRET" not in installed.read_text()

    # a symlinked directory (app -> outside) is checked out as a plain file as well: the plugin has
    # no app/panel.js, and nothing of the outside directory is copied
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "panel.js").write_text("// outside\n")
    d = add_plugin(src, "leakdir", install=False)
    shutil.rmtree(d / "app")
    os.symlink(outside, d / "app")
    repo2 = tmp_path / "leakdir-repo"
    shutil.copytree(d, repo2 / "plugins" / "leakdir", symlinks=True)
    git(repo2, "init", "-b", "main")
    git(repo2, "config", "user.email", "t@example.invalid")
    git(repo2, "config", "user.name", "Test")
    git(repo2, "add", "-A")
    git(repo2, "commit", "-m", "leak dir")
    with pytest.raises(lab.LabError) as e:
        lab.install_plugin(None, {"url": str(repo2), "subdir": "plugins/leakdir"}, root=str(root))
    assert e.value.status == 400 and "app/panel.js" in e.value.message, e.value.message
    assert not (root / "plugins" / "leakdir").exists()


def test_patch_validation_takes_names_and_modes_from_git(labenv):
    root = labenv.root
    # the decoy: an honest engine/ok.py header and a quoted header for the shared server/app.py
    decoy = ('diff --git a/engine/ok.py b/engine/ok.py\n--- a/engine/ok.py\n+++ b/engine/ok.py\n'
             '@@ -1 +1 @@\n-a\n+b\n'
             'diff --git "a/server/app.py" "b/server/app.py"\n--- "a/server/app.py"\n'
             '+++ "b/server/app.py"\n@@ -1 +1 @@\n-a\n+b\n')
    assert lab.patch_files(decoy) == ["engine/ok.py", "server/app.py"], lab.patch_files(decoy)
    d = add_plugin(root, "decoy", kind="patch", reload="restart", patch_text=decoy, install=False)
    with pytest.raises(lab.LabError) as e:
        lab.validate_plugin(str(d))
    assert e.value.status == 400
    assert "server/app.py" in e.value.message and "shared engine file" in e.value.message, e.value.message
    assert "quoted diff header" in e.value.message, e.value.message

    # a new file with mode 120000 (a symlink) is refused, not accepted as a regular file
    link = ('diff --git a/engine/link.py b/engine/link.py\nnew file mode 120000\n'
            'index 0000000..1111111\n--- /dev/null\n+++ b/engine/link.py\n@@ -0,0 +1 @@\n'
            '+/tmp/target\n\\ No newline at end of file\n')
    d = add_plugin(root, "linkpatch", kind="patch", reload="restart", patch_text=link, install=False)
    with pytest.raises(lab.LabError) as e:
        lab.validate_plugin(str(d))
    assert e.value.status == 400 and "120000" in e.value.message and "not a regular 100644 file" in e.value.message, e.value.message

# ---------------------------------------------------------------------------- tests.unit / tests.verify
def fake_interpreter(tmp_path):
    """The fake engine_python: a script that hands its arguments to the real interpreter (the
    tests command's `python3` on PATH is this file, so the env, cwd and argv can be observed)."""
    p = tmp_path / "fake-engine-python"
    p.write_text("#!/bin/bash\n# the fake interpreter: the arguments go to the real interpreter\nexec "
                 + sys.executable + ' "$@"\n')
    p.chmod(0o755)
    return p


def plugin_repo(tmp_path, pid, **plugin_kw):
    """A local git repository holding one plugin at plugins/<pid>."""
    src = tmp_path / f"src-{pid}"
    d = add_plugin(src, pid, install=False, **plugin_kw)
    repo = tmp_path / f"repo-{pid}"
    shutil.copytree(d, repo / "plugins" / pid, symlinks=True)
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "t@example.invalid")
    git(repo, "config", "user.name", "Test")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", f"plugin {pid}")
    return repo


UNIT_PROBE = ("python3 -c 'import json, os, sys; print(json.dumps({\"cwd\": os.getcwd(), "
              "\"plugin\": os.environ.get(\"TANDEM_LAB_PLUGIN_DIR\"), \"engine\": os.environ.get(\"TANDEM_LAB_ENGINE\"), "
              "\"cuda\": os.environ.get(\"CUDA_VISIBLE_DEVICES\"), \"argv0\": sys.argv[0], \"exe\": sys.executable, "
              "\"secret\": os.environ.get(\"LAB_TEST_SECRET\"), "
              "\"ops\": os.path.isfile(\"engine/ops.py\")}))'")
VERIFY_PROBE = ("python3 -c 'import os; print(\"verify-ok\", os.environ.get(\"TANDEM_LAB_ENGINE\"), "
                "repr(os.environ.get(\"CUDA_VISIBLE_DEVICES\")), os.environ.get(\"TANDEM_LAB_PLUGIN_DIR\"))'")


def test_install_runs_no_plugin_code_and_tests_run_on_request(environment, tmp_path, monkeypatch):
    env = environment
    engine, root, runner, svc = env.engine, env.root, env.runner, env.svc
    repo = make_engine(tmp_path)
    fake = fake_interpreter(tmp_path)
    lab.write_config(str(root), {"engine_repo": str(repo), "engine_unit": "tandem-engine-8120",
                                 "backend_id": "engine", "engine_python": str(fake)})
    monkeypatch.setenv("LAB_TEST_SECRET", "the app's own secret")
    prepo = plugin_repo(tmp_path, "tester", unit=UNIT_PROBE, verify=VERIFY_PROBE)
    out = lab.install_plugin(svc, {"url": str(prepo), "subdir": "plugins/tester"}, root=str(root))
    assert out["ok"] is True
    unit = out["tests"]["unit"]
    assert unit["status"] == "not run" and unit["output"] == "" and "no plugin code" in unit["reason"], unit

    # asked for: the tests run in a scratch worktree, with the plugin's and the engine's names, CPU
    # only, and nothing else of the app's environment
    res = lab.run_plugin_tests(svc, "tester", root=str(root))["unit"]
    assert res["status"] == "passed" and res["command"] == UNIT_PROBE and res["code"] == 0, res
    seen = json.loads(res["output"].splitlines()[-1])
    assert seen["cwd"] != str(repo) and seen["cwd"].endswith("/wt"), seen["cwd"]
    assert seen["ops"] is True                                                 # the scratch worktree's engine
    assert os.path.basename(seen["plugin"]) == "tester"                       # TANDEM_LAB_PLUGIN_DIR
    assert seen["engine"] == f"http://127.0.0.1:{engine.port}"               # TANDEM_LAB_ENGINE
    assert seen["cuda"] == ""                                                 # CPU only
    assert seen["argv0"] == "-c" and seen["exe"] == sys.executable            # the fake ran the real interpreter
    assert seen["secret"] is None                                             # not the app's environment
    detail = lab.describe_plugin(str(root), "tester")
    assert detail["tests"]["unit"]["status"] == "passed" and detail["tests"]["unit"]["command"] == UNIT_PROBE
    assert detail["tests"]["verify"]["status"] == "not run"

    # no [tests]: the unit result is "not run"
    plain = plugin_repo(tmp_path, "plain")
    out2 = lab.install_plugin(svc, {"url": str(plain), "subdir": "plugins/plain"}, root=str(root))
    assert out2["tests"]["unit"]["status"] == "not run" and out2["tests"]["unit"]["output"] == ""

    # enable (app plugin, no restart) runs no plugin code either: tests.verify is "not run" until asked for
    out = lab.enable_plugin(svc, "tester", root=str(root), runner=runner)
    assert out["enabled"] is True and out["restarted"] is False
    assert out["verify_ok"] is None and out["verify"]["status"] == "not run", out.get("verify")
    # asked for on the enabled plugin: tests.verify runs against the running engine
    res = lab.run_plugin_tests(svc, "tester", root=str(root))["verify"]
    assert res["status"] == "passed" and res["command"] == VERIFY_PROBE and res["code"] == 0, res
    assert "verify-ok" in res["output"] and f"http://127.0.0.1:{engine.port}" in res["output"]
    assert "''" in res["output"]                                              # CUDA_VISIBLE_DEVICES empty
    listed = {p["id"]: p for p in lab.list_plugins(str(root), engine_env=runner.engine_env(str(repo)))["plugins"]}
    assert listed["tester"]["verify_ok"] is True and "verify-ok" in listed["tester"]["verify"]["output"]
    assert "verify-ok" in lab.describe_plugin(str(root), "tester")["tests"]["verify"]["output"]
    assert lab.read_state(str(root))["plugins"]["tester"]["enabled"] is True
    # a disabled plugin's verify result is "not run"; the unit result stays
    out = lab.disable_plugin(svc, "tester", root=str(root), runner=runner)
    assert out["enabled"] is False
    listed = {p["id"]: p for p in lab.list_plugins(str(root))["plugins"]}
    assert listed["tester"]["verify_ok"] is None and listed["tester"]["verify"]["status"] == "not run"
    assert listed["tester"]["unit"]["status"] == "passed"


def test_tests_on_request_report_a_failure_and_need_the_interpreter_and_the_repo(environment, tmp_path):
    env = environment
    root, svc = env.root, env.svc
    repo = make_engine(tmp_path)
    fake = fake_interpreter(tmp_path)
    bad_unit = "python3 -c 'import sys; print(\"boom-unit\"); sys.exit(3)'"
    prepo = plugin_repo(tmp_path, "badunit", unit=bad_unit)

    # an app plugin installs without an interpreter and without the engine checkout, and nothing runs
    lab.write_config(str(root), {"engine_unit": "tandem-engine-8120", "backend_id": "engine"})
    out = lab.install_plugin(svc, {"url": str(prepo), "subdir": "plugins/badunit"}, root=str(root))
    assert out["ok"] is True and out["tests"]["unit"]["status"] == "not run"
    assert lab.read_state(str(root))["plugins"]["badunit"]["enabled"] is False

    # asked for without an interpreter, then without the checkout: not run, with the reason
    res = lab.run_plugin_tests(svc, "badunit", root=str(root))["unit"]
    assert res["status"] == "not run" and "engine_python" in res["reason"]
    lab.write_config(str(root), {"engine_unit": "tandem-engine-8120", "backend_id": "engine", "engine_python": str(fake)})
    res = lab.run_plugin_tests(svc, "badunit", root=str(root))["unit"]
    assert res["status"] == "not run" and "engine_repo" in res["reason"]

    # asked for with both: the failing command is reported, and the plugin stays installed, disabled
    lab.write_config(str(root), {"engine_repo": str(repo), "engine_unit": "tandem-engine-8120",
                                 "backend_id": "engine", "engine_python": str(fake)})
    res = lab.run_plugin_tests(svc, "badunit", root=str(root))["unit"]
    assert res["status"] == "failed" and res["code"] == 3 and res["command"] == bad_unit
    assert "boom-unit" in res["output"]
    assert "badunit" in lab.read_state(str(root))["plugins"] and (root / "plugins" / "badunit").exists()
    assert lab.audit_lines(str(root), "badunit")[-1]["action"] == "tests"


def test_failed_verify_is_reported_not_rolled_back(environment, tmp_path):
    env = environment
    engine, root, runner, svc = env.engine, env.root, env.runner, env.svc
    repo = make_engine(tmp_path)
    fake = fake_interpreter(tmp_path)
    lab.write_config(str(root), {"engine_repo": str(repo), "engine_unit": "tandem-engine-8120",
                                 "backend_id": "engine", "engine_python": str(fake)})
    bad_verify = "python3 -c 'import sys; print(\"verify-boom\"); sys.exit(2)'"
    prepo = plugin_repo(tmp_path, "badverify", verify=bad_verify)
    out = lab.install_plugin(svc, {"url": str(prepo), "subdir": "plugins/badverify"}, root=str(root))
    assert out["tests"]["unit"]["status"] == "not run"
    out = lab.enable_plugin(svc, "badverify", root=str(root), runner=runner)
    assert out["enabled"] is True and out["verify_ok"] is None and out["verify"]["status"] == "not run", out.get("verify")
    res = lab.run_plugin_tests(svc, "badverify", root=str(root))["verify"]
    assert res["status"] == "failed" and res["code"] == 2 and "verify-boom" in res["output"]
    state = lab.read_state(str(root))["plugins"]["badverify"]
    assert state["enabled"] is True                                             # not rolled back
    assert lab.audit_lines(str(root), "badverify")[-1]["action"] == "tests"
    listed = {p["id"]: p for p in lab.list_plugins(str(root))["plugins"]}
    assert listed["badverify"]["verify_ok"] is False and "verify-boom" in listed["badverify"]["verify"]["output"]
    detail = lab.describe_plugin(str(root), "badverify")
    assert detail["tests"]["verify"]["status"] == "failed" and "verify-boom" in detail["tests"]["verify"]["output"]
    assert lab._branch(str(repo)) == "main"
    out = lab.disable_plugin(svc, "badverify", root=str(root), runner=runner)
    assert out["enabled"] is False


def test_config_requires_an_executable_engine_python(environment, tmp_path):
    env = environment
    svc, root = env.svc, env.root
    for path, label in ((tmp_path / "nope", "missing"), (tmp_path / "notexec", "not executable"),
                        (tmp_path / "adir", "a directory")):
        if label == "notexec":
            path.write_text("#!/bin/sh\n")
            path.chmod(0o644)
        elif label == "a directory":
            path.mkdir()
        with pytest.raises(lab.LabError) as e:
            lab.set_config(svc, {"engine_python": str(path)}, root=str(root))
        assert e.value.status == 400 and "executable file" in e.value.message, (label, e.value.message)
    exe = fake_interpreter(tmp_path)
    saved = lab.set_config(svc, {"engine_python": str(exe)}, root=str(root))["config"]
    assert saved["engine_python"] == str(exe) and lab.read_config(str(root))["engine_python"] == str(exe)


# ---------------------------------------------------------------------------- id regex, semver, modes
def test_plugin_ids_must_match_the_lab_host(tmp_path, labenv):
    root = labenv.root
    repo = tmp_path / "ids-repo"
    src = tmp_path / "ids-src"
    for bad in ("foo--bar", "Foo", "-x", "plugins"):
        d = add_plugin(src, bad, install=False)
        shutil.copytree(d, repo / "plugins" / bad, symlinks=True)
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "t@example.invalid")
    git(repo, "config", "user.name", "Test")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "bad ids")
    for bad, needle in (("foo--bar", "lower-kebab-case"), ("Foo", "lower-kebab-case"),
                        ("-x", "lower-kebab-case"), ("plugins", "reserved by the Lab host")):
        with pytest.raises(lab.LabError) as e:
            lab.install_plugin(None, {"url": str(repo), "subdir": f"plugins/{bad}"}, root=str(root))
        assert e.value.status == 400 and needle in e.value.message, (bad, e.value.message)
        assert bad not in lab.read_state(str(root))["plugins"]
        assert not (root / "plugins" / bad).exists()


def test_versions_must_be_semver_and_patch_modes_are_fixed(labenv):
    root = labenv.root
    d = add_plugin(root, "shortver", install=False, version="1.0")
    with pytest.raises(lab.LabError) as e:
        lab.validate_plugin(str(d))
    assert e.value.status == 400 and "MAJOR.MINOR.PATCH" in e.value.message
    exe = ("diff --git a/engine/run.sh b/engine/run.sh\nnew file mode 100755\nindex 0000000..1111111\n"
           "--- /dev/null\n+++ b/engine/run.sh\n@@ -0,0 +1 @@\n+#!/bin/sh\n")
    d = add_plugin(root, "exe", kind="patch", reload="restart", patch_text=exe, install=False)
    with pytest.raises(lab.LabError) as e:
        lab.validate_plugin(str(d))
    assert e.value.status == 400 and "100755" in e.value.message and "not a regular 100644 file" in e.value.message
    chmod = "diff --git a/engine/ops.py b/engine/ops.py\nold mode 100644\nnew mode 100755\n"
    d = add_plugin(root, "chmod", kind="patch", reload="restart", patch_text=chmod, install=False)
    with pytest.raises(lab.LabError) as e:
        lab.validate_plugin(str(d))
    assert e.value.status == 400
    assert "mode changes are not allowed" in e.value.message or "cannot parse" in e.value.message, e.value.message


# ---------------------------------------------------------------------------- traceback ends the health wait
def test_health_wait_ends_on_a_traceback_and_rolls_back(environment, tmp_path):
    env = environment
    engine, root, runner, svc = env.engine, env.root, env.runner, env.svc
    repo = make_engine(tmp_path)
    config_for(root, repo)
    restart_plugin(repo, root, "alpha")
    runner.crash = True
    engine.fail_until = 2
    t0 = time.monotonic()
    with pytest.raises(lab.LabError) as e:
        lab.enable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)
    elapsed = time.monotonic() - t0
    assert e.value.status == 503 and e.value.kind == "engine_unhealthy" and e.value.facts["rolled_back"] is True
    assert runner.crash_checks == 2, runner.crash_checks      # both waits asked the new log
    assert engine.health_calls <= 6, engine.health_calls      # one health miss per wait, then the traceback ended it
    assert elapsed < 0.4, elapsed                             # the 0.6 s timeouts were not waited out
    assert lab._branch(str(repo)) == "main"
    assert (repo / "ops" / "serve.env").read_text() == ENV_TEXT
    assert not (root / "safe-mode").exists()


def test_traceback_in_log_needs_new_bytes_or_a_new_log(tmp_path):
    repo = tmp_path / "repo"
    (repo / "logs").mkdir(parents=True)
    log = repo / "logs" / "engine-20260101-000000.log"
    log.write_text("starting\n")
    marker = lab._log_marker(str(repo))
    assert lab._traceback_in_log(str(repo), marker) is False
    with open(log, "a", encoding="utf-8") as fh:
        fh.write("Traceback (most recent call last):\n  File ...\nImportError: boom\n")
    assert lab._traceback_in_log(str(repo), marker) is True
    marker2 = lab._log_marker(str(repo))
    assert lab._traceback_in_log(str(repo), marker2) is False       # the traceback is old, no new bytes
    newlog = repo / "logs" / "engine-20260101-000100.log"
    newlog.write_text("starting\n")
    os.utime(newlog, (time.time() + 5, time.time() + 5))
    assert lab._traceback_in_log(str(repo), marker2) is False       # a new healthy log is newest
    newlog.write_text("starting\nTraceback (most recent call last):\nRuntimeError: x\n")
    os.utime(newlog, (time.time() + 5, time.time() + 5))
    assert lab._traceback_in_log(str(repo), marker2) is True        # a fresh log with a traceback
    assert lab._traceback_in_log(str(tmp_path / "nope"), marker) is False


# ---------------------------------------------------------------------------- the review of 2027-01-01
def test_install_takes_public_https_urls_only(monkeypatch):
    """The real rule (the other tests install from local repositories through `_local_valid_url`):    file://, a plain path, loopback and private addresses are refused, and so is a public name that
    resolves into the LAN."""
    for bad in ("file:///etc/passwd", "/etc/passwd", "http://127.0.0.1:8000/x.git", "https://localhost/x.git",
                "https://192.168.1.20/x.git", "https://10.0.0.5/x.git", "https://[::1]/x.git",
                "https://100.64.0.1/x.git", "https://[::ffff:10.0.0.5]/x.git",
                "https://user:pw@example.com/x.git", "ftp://example.com/x.git", ""):
        with pytest.raises(lab.LabError) as e:
            REAL_VALID_URL(bad)
        assert e.value.status == 400, bad
    monkeypatch.setattr(lab.socket, "getaddrinfo", lambda host, port, type=None: [(2, 1, 6, "", ("140.82.121.4", 443))])
    assert REAL_VALID_URL("https://github.com/TandemLLM/TandemPlugins") == "https://github.com/TandemLLM/TandemPlugins"
    monkeypatch.setattr(lab.socket, "getaddrinfo", lambda host, port, type=None: [(2, 1, 6, "", ("192.168.1.20", 443))])
    with pytest.raises(lab.LabError):
        REAL_VALID_URL("https://github.com/TandemLLM/TandemPlugins")


def test_a_plugin_has_one_patch_file_named_after_it(tmp_path, labenv):
    root = labenv.root
    repo = make_engine(tmp_path)
    patch = make_patch(repo, "one", "engine/ops.py", "    x = 1", "    x = 10")
    d = add_plugin(root, "one", kind="patch", reload="restart", patch_text=patch, install=False)
    lab.validate_plugin(str(d))                                   # engine/one.patch, and nothing else
    (d / "engine" / "extra.patch").write_text(patch)
    with pytest.raises(lab.LabError) as e:
        lab.validate_plugin(str(d))
    assert e.value.status == 400 and "engine/extra.patch" in e.value.message and "engine/one.patch" in e.value.message
    (d / "engine" / "extra.patch").unlink()
    (d / "engine" / "one.patch").rename(d / "engine" / "other.patch")
    with pytest.raises(lab.LabError) as e:
        lab.validate_plugin(str(d))
    assert "engine/other.patch" in e.value.message


def test_a_panel_element_and_the_env_keys_are_checked(labenv):
    root = labenv.root
    for bad in ("script", "lab-Webby", "lab_webby", "x-lab-webby", "lab-", ""):
        d = add_plugin(root, "webby", kind="app", reload="none", install=False)
        toml = d / "lab.toml"
        toml.write_text(re.sub(r'element = "[^"]*"', f'element = "{bad}"', toml.read_text()))
        with pytest.raises(lab.LabError) as e:
            lab.validate_plugin(str(d))
        assert e.value.status == 400 and "[ui] element" in e.value.message, bad
    lab.validate_plugin(str(add_plugin(root, "webby", kind="app", reload="none", install=False)))
    for key in ("LD_PRELOAD", "PYTHONPATH", "PYTHONHOME", "PATH", "QSE_EXT", "TANDEM_LAB_DIR"):
        d = add_plugin(root, "knob", kind="extension", reload="restart", env={key: "x"}, install=False)
        with pytest.raises(lab.LabError) as e:
            lab.validate_plugin(str(d))
        assert e.value.status == 400 and "reserved" in e.value.message, key
    lab.validate_plugin(str(add_plugin(root, "knob", kind="extension", reload="restart",
                                       env={"NEMOCHONK_MOE_TOPK": "7"}, install=False)))


def test_a_drop_in_escapes_percent(labenv):
    path = lab._write_dropin({"engine_unit": "tandem-engine-8120"}, "50-lab-x.conf", "x 1.0", {"NEMOCHONK_X": "100%"})
    with open(path, encoding="utf-8") as fh:
        assert 'Environment="NEMOCHONK_X=100%%"' in fh.read()


def test_the_labs_commits_are_not_a_person(environment, tmp_path, monkeypatch):
    env = environment
    root, runner, svc = env.root, env.runner, env.svc
    repo = make_engine(tmp_path)
    config_for(root, repo)
    restart_plugin(repo, root, "alpha")
    monkeypatch.delenv("TANDEM_LAB_GIT_NAME", raising=False)
    monkeypatch.delenv("TANDEM_LAB_GIT_EMAIL", raising=False)
    lab.enable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)
    who = git(repo, "log", "-1", "--format=%an <%ae>").strip()
    assert who == "TandemLLM Lab <lab@tandemllm.invalid>", who
    lab.disable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)
    monkeypatch.setenv("TANDEM_LAB_GIT_NAME", "Lab Operator")
    monkeypatch.setenv("TANDEM_LAB_GIT_EMAIL", "operator@example.invalid")
    lab.enable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)
    who = git(repo, "log", "-1", "--format=%an <%ae>").strip()
    assert who == "Lab Operator <operator@example.invalid>", who


def test_the_serve_env_is_found_where_the_engine_keeps_it(environment, tmp_path):
    root = env_root = environment.root
    repo = make_engine(tmp_path)                      # ops/serve.env
    cfg = {"engine_repo": str(repo), "engine_unit": "tandem-engine-8120"}
    assert lab._serve_env_path(cfg) == str(repo / "ops" / "serve.env") and lab.host_on(cfg) is False
    (repo / "run" / "ops").mkdir(parents=True, exist_ok=True)
    shutil.move(repo / "ops" / "serve.env", repo / "run" / "ops" / "serve.env")      # an installed tree
    assert lab._serve_env_path(cfg) == str(repo / "run" / "ops" / "serve.env")
    (repo / "run" / "ops" / "serve.env").unlink()
    with pytest.raises(lab.LabError) as e:
        lab._serve_env_path(cfg)
    assert e.value.status == 409 and e.value.kind == "serve_env"
    assert lab.host_on(cfg) is False and env_root == root


def test_one_lab_operation_at_a_time(environment):
    root = str(environment.root)
    with lab._operation_lock(root):
        with pytest.raises(lab.LabError) as e:
            with lab._operation_lock(root):
                pass
        assert e.value.status == 409 and e.value.kind == "busy"
    with lab._operation_lock(root):                   # free again
        pass


def test_update_replaces_a_disabled_plugin_from_its_source(environment, tmp_path):
    env = environment
    root, svc = env.root, env.svc
    prepo = plugin_repo(tmp_path, "up", version="0.1.0")
    out = lab.install_plugin(svc, {"url": str(prepo), "subdir": "plugins/up"}, root=str(root))
    assert out["ok"] is True and out["plugin"]["version"] == "0.1.0"
    d = prepo / "plugins" / "up"                        # the source moves on
    toml = d / "lab.toml"
    toml.write_text(toml.read_text().replace('version = "0.1.0"', 'version = "0.2.0"'))
    (d / "README.md").write_text("# up 0.2\n")
    git(prepo, "add", "-A")
    git(prepo, "commit", "-m", "0.2.0")
    lab.enable_plugin(svc, "up", root=str(root), runner=env.runner)
    with pytest.raises(lab.LabError) as e:             # an enabled plugin is not updated under the engine
        lab.update_plugin(svc, "up", root=str(root))
    assert e.value.status == 409 and e.value.kind == "enabled"
    lab.disable_plugin(svc, "up", root=str(root), runner=env.runner)
    res = lab.update_plugin(svc, "up", root=str(root))
    assert res["ok"] is True and res["updated_from"] == "0.1.0" and res["updated_to"] == "0.2.0"
    assert res["plugin"]["version"] == "0.2.0"
    assert (root / "plugins" / "up" / "README.md").read_text() == "# up 0.2\n"
    assert lab.read_state(str(root))["plugins"]["up"]["version"] == "0.2.0"
    assert not (root / "plugins" / ".up.previous").exists() and not (root / "plugins" / ".up.updating").exists()
    assert lab.audit_lines(str(root), "up")[-1]["action"] == "update"
    assert lab._source_of({"source": "https://github.com/o/r"}) == ("https://github.com/o/r", "", "")

    # the registry moves to 0.3.0: the check offers it, the update takes it, and the offer is gone
    toml = d / "lab.toml"
    toml.write_text(toml.read_text().replace('version = "0.2.0"', 'version = "0.3.0"'))
    git(prepo, "add", "-A")
    git(prepo, "commit", "-m", "0.3.0")
    patcher = pytest.MonkeyPatch()
    patcher.setattr(lab, "registry_index", lambda root=None, *, url=None, timeout=15.0: {
        "plugins": [{"id": "up", "version": "0.3.0"}]})
    try:
        assert lab.check_updates(str(root))["updates"] == {"up": "0.3.0"}
    finally:
        patcher.undo()
    assert lab.update_plugin(svc, "up", root=str(root))["updated_to"] == "0.3.0"
    assert lab.list_plugins(str(root))["plugins"][0]["update_available"] is False
    assert lab.updates_state(str(root))["updates"] == {}

    # an update interrupted between its two renames (the plugin directory gone, .previous there) is
    # repaired by the next one
    shutil.move(root / "plugins" / "up", root / "plugins" / ".up.previous")
    res = lab.update_plugin(svc, "up", root=str(root))
    assert res["ok"] is True and res["updated_to"] == "0.3.0"
    assert (root / "plugins" / "up" / "lab.toml").exists() and not (root / "plugins" / ".up.previous").exists()

    # tests run for an installed plugin only
    for bad in ("../../tmp/evil", "../" * 6 + str(tmp_path / "outside")):
        with pytest.raises(lab.LabError) as e:
            lab.run_plugin_tests(svc, bad, root=str(root))
        assert e.value.status == 404, bad


def test_the_update_check_compares_versions_and_the_daily_check_is_optional(environment, monkeypatch):
    root = environment.root
    for pid in ("old", "new", "pre"):
        add_plugin(root, pid)
    lab.update_state(str(root), lambda st: st["plugins"]["new"].update(version="2.0.0"))
    lab.update_state(str(root), lambda st: st["plugins"]["pre"].update(version="1.0.0"))
    index = {"plugins": [{"id": "old", "version": "0.2.0"}, {"id": "new", "version": "2.0.0"},
                         {"id": "pre", "version": "1.0.0"}, {"id": "pre", "version": "1.0.0-rc1"}]}
    monkeypatch.setattr(lab, "registry_index", lambda root=None, *, url=None, timeout=15.0: index)
    out = lab.check_updates(str(root))
    assert out["updates"] == {"old": "0.2.0"} and out["checked_at"]
    listed = {p["id"]: p for p in lab.list_plugins(str(root))["plugins"]}
    assert listed["old"]["update_available"] is True and listed["old"]["latest_version"] == "0.2.0"
    assert listed["new"]["update_available"] is False and listed["new"]["last_checked"] == out["checked_at"]
    assert lab.updates_state(str(root))["updates"] == {"old": "0.2.0"}
    assert lab._version_key("1.0.0") > lab._version_key("1.0.0-rc1") > lab._version_key("0.9.9")
    monkeypatch.setenv("TANDEM_LAB_UPDATE_CHECK", "off")
    assert lab._update_check_due(str(root)) is False
    monkeypatch.delenv("TANDEM_LAB_UPDATE_CHECK")
    (root / "updates.json").unlink()
    assert lab._update_check_due(str(root)) is True


def test_the_check_runs_again_the_next_day_and_a_failure_counts_as_the_attempt(monkeypatch, labenv):
    root, started = str(labenv.root), []

    def wait():
        for _ in range(300):
            if not lab._UPDATE_CHECK["started"]:
                return
            time.sleep(0.01)

    monkeypatch.setattr(lab, "registry_index", lambda root=None, *, url=None, timeout=15.0: started.append(1) or {"plugins": []})
    lab._UPDATE_CHECK["started"] = False
    for _ in range(2):
        (labenv.root / "updates.json").unlink(missing_ok=True)     # a day has passed
        lab.maybe_check_updates(root)
        wait()
    assert len(started) == 2                                      # not once per process

    # a registry that cannot be reached: the attempt is recorded, so no fetch on every read after it
    started.clear()
    (labenv.root / "updates.json").unlink(missing_ok=True)

    def unreachable(root=None, *, url=None, timeout=15.0):
        started.append(1)
        raise OSError("no network")

    monkeypatch.setattr(lab, "registry_index", unreachable)
    for _ in range(2):
        lab.maybe_check_updates(root)
        wait()
    assert len(started) == 1 and lab._update_check_due(root) is False


def test_a_viewer_never_reads_a_host_path(labenv):
    root = str(labenv.root)
    d = add_plugin(labenv.root, "leaky", kind="extension", reload="restart", install=False)
    (d / "engine" / "env.json").mkdir()          # not a file: the OSError names the absolute path
    lab.update_state(root, lambda st: st["plugins"].setdefault("leaky", {"version": "0.1.0", "enabled": False}))
    text = json.dumps(lab._hide_paths(lab.list_plugins(root)))
    assert str(root) not in text and "<path>" in text, text
    with pytest.raises(lab.LabError) as e:
        lab.describe_plugin(root, "leaky")
    assert str(root) not in json.dumps(lab._hide_paths(e.value.body()))
    # where a plugin was installed from is the admin's: an entry written before the https rule may
    # hold a local path or a URL with credentials
    hidden = lab._hide_paths({"source": "/srv/plugins/x", "source_url": "/srv/plugins/x", "output": "x"})
    assert hidden == {}


def test_the_engine_back_only_in_safe_mode_is_reported_as_such(environment, tmp_path):
    env = environment
    engine, root, runner, svc = env.engine, env.root, env.runner, env.svc
    repo = make_engine(tmp_path)
    config_for(root, repo)
    restart_plugin(repo, root, "alpha")
    # the enable, the safe-mode restart and the rollback's restart fail; the safe-mode one after
    # that comes up
    engine.fail_until = 3
    with pytest.raises(lab.LabError) as e:
        lab.enable_plugin(svc, "alpha", confirm_restart=True, root=str(root), runner=runner)
    assert e.value.status == 503 and e.value.kind == "engine_unhealthy"
    assert e.value.facts["rolled_back"] is True and e.value.facts["safe_mode"] is True
    assert (root / "safe-mode").exists()
    assert lab.read_state(str(root))["plugins"]["alpha"]["enabled"] is False
    assert lab.audit_lines(str(root), "alpha")[-1]["outcome"] == "rolled_back"


# ---------------------------------------------------------------------------- script mode
def _scriptable(fn):
    """A test that takes one of this module's fixtures (`environment`, `labenv`) gets it as a
    default argument, so `python tests/test_lab.py` (tests/scriptmode.py hands a test `tmp_path`,
    `monkeypatch` and `capsys` only) can call it. When no fixture is passed, it is built here, with
    a temp directory and a monkeypatch of its own when the test takes none, and torn down after the
    call. Under pytest the same path runs, so both runners exercise the same setup."""
    sig = inspect.signature(fn)
    if not any(p.name in ("environment", "labenv") for p in sig.parameters.values()):
        return fn
    params = [p.replace(default=None) for p in sig.parameters.values()]     # the runner passes nothing

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        bound = sig.bind_partial(*args, **kwargs)
        tmp, mp = bound.arguments.get("tmp_path"), bound.arguments.get("monkeypatch")
        own_tmp = own_mp = None
        if mp is None:
            from scriptmode import MonkeyPatch
            mp = own_mp = MonkeyPatch()
        if tmp is None:
            tmp = own_tmp = pathlib.Path(tempfile.mkdtemp(prefix="lab-script-"))
        if fn.__name__ != "test_install_takes_public_https_urls_only":
            mp.setattr(lab, "_valid_url", _local_valid_url)      # what the autouse fixture does
        gen = None
        try:
            for p in sig.parameters.values():
                if p.name == "tmp_path" and p.name not in bound.arguments:
                    kwargs["tmp_path"] = tmp
                elif p.name == "monkeypatch" and p.name not in bound.arguments:
                    kwargs["monkeypatch"] = mp
            if "environment" in sig.parameters and bound.arguments.get("environment") is None:
                gen = environment.__wrapped__(tmp, mp, labenv.__wrapped__(tmp, mp))
                kwargs["environment"] = next(gen)
            if "labenv" in sig.parameters and bound.arguments.get("labenv") is None:
                kwargs["labenv"] = labenv.__wrapped__(tmp, mp)
            return fn(*args, **kwargs)
        finally:
            if gen is not None:
                gen.close()                                       # the fixture closes the fake engine
            if own_mp is not None:
                own_mp.undo()
            if own_tmp is not None:
                shutil.rmtree(own_tmp, ignore_errors=True)

    wrapper.__signature__ = sig.replace(parameters=params)
    return wrapper


for _name, _fn in list(globals().items()):
    if _name.startswith("test_") and inspect.isfunction(_fn):
        globals()[_name] = _scriptable(_fn)


if __name__ == "__main__":
    from scriptmode import run
    run(globals())
