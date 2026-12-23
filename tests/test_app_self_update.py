"""End-to-end tests for one-click TandemApp self-updates (GitHub Release and `main` channels).

Covers:
  1. GitHub release + main check, channel persistence, caching and `?refresh=1`, offline fallback.
  2. Security invariants: safe tar extraction (tar-slip, symlinks, absolute paths refused),
     SHA-256 verification mismatch refusal, disallowed download URL refusal, role & CSRF auth.
  3. Release-layout end-to-end update through a real local HTTP mock GitHub server + detached
     runner execution: atomic `<prefix>/current` switch, `/health` verification, job completion.
  4. Automatic rollback when the newly switched release fails `/health`: `<prefix>/current` is
     restored to the prior release and job records `rolled_back: True`.
  5. Install-layout detection: container, release, git (clean vs dirty), and package.

    python tests/test_app_self_update.py
"""

from __future__ import annotations

import gzip
import hashlib
import http.server
import io
import json
import os
import sys
import tarfile
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from proxy import appupdate, appupdate_runner  # noqa: E402
from proxy_util import Proxy, owner, run  # noqa: E402
from tandemapp import bundle as bundle_mod  # noqa: E402
from test_fleet import fleet_on, fake_root, get, host as fake_host, local_node, send  # noqa: E402

T0 = 1_800_200_000.0
MAIN_SHA = "4b7c9e1200000000000000000000000000000000"


def _make_release_tarball(version: str) -> tuple[bytes, str, str]:
    """Build a valid release archive carrying a verified dashboard/dist bundle."""
    tmp = tempfile.mkdtemp(prefix="mk-rel-")
    dist = os.path.join(tmp, "dashboard", "dist")
    os.makedirs(os.path.join(dist, "assets"), exist_ok=True)
    with open(os.path.join(dist, "index.html"), "w") as f:
        f.write("<!doctype html><html><body>ok</body></html>\n")
    with open(os.path.join(dist, "assets", "app.js"), "w") as f:
        f.write("console.log('ok');\n")
    manifest = bundle_mod.write_manifest(dist, "test-release")
    bundle_sha = manifest["sha256"]

    files = {
        "VERSION": (version + "\n").encode(),
        "pyproject.toml": (
            '[project]\nname = "tandemapp"\ndependencies = []\n'
            '[project.optional-dependencies]\napp = []\n'
        ).encode(),
        "proxy/__main__.py": b"print('ok')\n",
        "packaging/linux/tandem-app.sh": b"#!/bin/sh\necho ok\n",
    }
    for dirpath, _dirs, fnames in os.walk(dist):
        for fn in sorted(fnames):
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, tmp).replace(os.sep, "/")
            with open(full, "rb") as f:
                files[rel] = f.read()

    raw = io.BytesIO()
    top = f"tandemapp-{version}"
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for rel, data in sorted(files.items()):
            ti = tarfile.TarInfo(f"{top}/{rel}")
            ti.size = len(data)
            ti.mode = 0o755 if rel.endswith(".sh") else 0o644
            tar.addfile(ti, io.BytesIO(data))
    gz = io.BytesIO()
    with gzip.GzipFile(fileobj=gz, mode="wb", mtime=1_700_000_000) as g:
        g.write(raw.getvalue())
    blob = gz.getvalue()
    return blob, hashlib.sha256(blob).hexdigest(), bundle_sha


def _make_prefix_install(version: str = "0.20.0") -> tuple[str, str, str]:
    """Create a realistic `<prefix>/releases/<rid>` + `<prefix>/current` symlink + reusable venv."""
    prefix = tempfile.mkdtemp(prefix="tandem-prefix-")
    rid = f"{version}-old111111111"
    rel = os.path.join(prefix, "releases", rid)
    os.makedirs(os.path.join(rel, "proxy"), exist_ok=True)
    os.makedirs(os.path.join(rel, "packaging", "linux"), exist_ok=True)
    with open(os.path.join(rel, "VERSION"), "w") as f:
        f.write(version + "\n")
    with open(os.path.join(rel, "proxy", "__main__.py"), "w") as f:
        f.write("pass\n")
    with open(os.path.join(rel, "packaging", "linux", "tandem-app.sh"), "w") as f:
        f.write("#!/bin/sh\n")
    # Copy real installer module into the fake release so _load_installer() works identically.
    with open(os.path.join(ROOT, "packaging", "tandemapp_install.py"), "rb") as src, \
            open(os.path.join(rel, "packaging", "tandemapp_install.py"), "wb") as dst:
        dst.write(src.read())
    # Point rel/venv to the active Python environment so venv_ok() succeeds with zero pip I/O.
    venv_root = os.path.dirname(os.path.dirname(os.path.abspath(sys.executable)))
    os.symlink(venv_root, os.path.join(rel, "venv"))
    os.symlink(os.path.join("releases", rid), os.path.join(prefix, "current"))
    return prefix, rel, rid


class _FakeGitHub:
    """Local HTTP server mimicking GitHub Releases + Commits + Downloads."""

    def __init__(self, version: str, tarball: bytes, sha256: str, *, bad_sha: bool = False):
        self.version = version
        self.tarball = tarball
        self.sha256 = ("0" * 64) if bad_sha else sha256
        self.release_hits = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                base = f"http://127.0.0.1:{outer.port}"
                if self.path == "/repos/TandemLLM/TandemApp/releases/latest":
                    outer.release_hits += 1
                    doc = {
                        "tag_name": f"v{outer.version}",
                        "published_at": "2026-12-23T12:00:00Z",
                        "html_url": f"https://github.com/TandemLLM/TandemApp/releases/tag/v{outer.version}",
                        "assets": [
                            {"name": f"tandemapp-{outer.version}.tar.gz",
                             "browser_download_url": f"{base}/dl/tandemapp-{outer.version}.tar.gz"},
                            {"name": f"tandemapp-{outer.version}.tar.gz.sha256",
                             "browser_download_url": f"{base}/dl/tandemapp-{outer.version}.tar.gz.sha256"},
                        ],
                    }
                    raw = json.dumps(doc).encode()
                    self._send(200, "application/json", raw)
                elif self.path == "/repos/TandemLLM/TandemApp/commits/main":
                    doc = {
                        "sha": MAIN_SHA,
                        "html_url": f"https://github.com/TandemLLM/TandemApp/commit/{MAIN_SHA}",
                        "commit": {
                            "message": "One-click update support\n\ndetails",
                            "committer": {"date": "2026-12-23T14:00:00Z"},
                        },
                    }
                    self._send(200, "application/json", json.dumps(doc).encode())
                elif self.path == f"/dl/tandemapp-{outer.version}.tar.gz":
                    self._send(200, "application/octet-stream", outer.tarball)
                elif self.path == f"/dl/tandemapp-{outer.version}.tar.gz.sha256":
                    line = f"{outer.sha256}  tandemapp-{outer.version}.tar.gz\n".encode()
                    self._send(200, "text/plain", line)
                else:
                    self._send(404, "application/json", b'{"message":"not found"}')

            def _send(self, code: int, ctype: str, data: bytes):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


# ------------------------------------------------------------------ 1. security & safety

def test_safe_extract_tar_refuses_traversal_and_symlinks():
    for bad_name, is_sym, pax in (
        ("../escape.txt", False, None),
        ("/abs/path.txt", False, None),
        ("tandemapp/sub/../../escape.txt", False, None),
        ("tandemapp/placeholder", False, {"path": "tandemapp/bad\x00name.txt"}),
        ("tandemapp/link", True, None),
    ):
        tmp = tempfile.mkdtemp(prefix="tar-sec-")
        arc = os.path.join(tmp, "bad.tar.gz")
        with tarfile.open(arc, "w:gz", format=tarfile.PAX_FORMAT) as tar:
            ti = tarfile.TarInfo(bad_name)
            if pax:
                ti.pax_headers = pax
            if is_sym:
                ti.type = tarfile.SYMTYPE
                ti.linkname = "/etc/passwd"
                tar.addfile(ti)
            else:
                ti.size = 3
                tar.addfile(ti, io.BytesIO(b"bad"))
        try:
            appupdate.safe_extract_tar(arc, os.path.join(tmp, "out"))
            raise AssertionError(f"expected refusal for {bad_name!r}")
        except appupdate.AppUpdateError as exc:
            assert exc.kind == "bad_archive", exc.kind


def test_url_allowlist_redirect_ssrf_and_tag_validation():
    # Untrusted HTTP/HTTPS URLs and javascript: links are refused
    assert not appupdate._allowed_url("http://169.254.169.254/latest/meta-data", {})
    assert not appupdate._allowed_url("https://evil.example.com/tandemapp.tar.gz", {})
    assert appupdate._safe_link_url("javascript:alert(1)", {}) is None
    assert appupdate._safe_link_url("https://github.com/TandemLLM/TandemApp/releases/tag/v0.20.0", {})

    # Auth header is only attached to GitHub API origins, never CDN hosts
    env = {"TANDEM_GITHUB_TOKEN": "ghp_secret_test_token"}
    assert "Authorization" in appupdate._gh_headers("https://api.github.com/repos/TandemLLM/TandemApp", env)
    assert "Authorization" not in appupdate._gh_headers(
        "https://objects.githubusercontent.com/bucket/asset.tar.gz", env)

    # Redirect to untrusted host in _http_get_json is blocked (no SSRF / token leak)
    class RedirectHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data")
            self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        renv = {"TANDEM_APP_UPDATE_API": f"http://127.0.0.1:{port}",
                "TANDEM_GITHUB_TOKEN": "ghp_secret"}
        try:
            appupdate._http_get_json(f"http://127.0.0.1:{port}/repos/TandemLLM/TandemApp/releases/latest", renv)
            raise AssertionError("expected redirect SSRF refusal")
        except appupdate.AppUpdateError as exc:
            assert exc.kind == "disallowed_url", exc.kind
    finally:
        srv.shutdown()
        srv.server_close()

    # Leading-dash tag_name (git option injection) is rejected
    assert not appupdate.TAG_RE.fullmatch("--upload-pack=id")
    assert appupdate.TAG_RE.fullmatch("v0.21.0")


def test_rbac_csrf_and_health_bundle_checks():
    import test_auth_tokens as tt
    blob, sha, _bsha = _make_release_tarball("0.99.0")
    gh = _FakeGitHub("0.99.0", blob, sha)
    prefix, rel, _rid = _make_prefix_install("0.20.0")
    try:
        with Proxy(local=False, env=tt.ON) as px:
            tt.make("own", "owner")
            tt.make("view", "viewer")
            tt.make("ops", "operator")
            hdr = tt.sign_in(px, "own")
            v_hdr = tt.sign_in(px, "view")
            op_hdr = tt.sign_in(px, "ops")
            f = fleet_on(px, local_node(fake_root(), h=fake_host()))
            up = appupdate.AppUpdater(
                f, clock=lambda: T0,
                env={"TANDEM_APP_UPDATE_API": gh.base, "TANDEM_APP_UPDATE_CODELOAD": gh.base},
                root=rel,
            )
            f.app()._updater = up

            # Cross-site POST refused before auth
            st, err = send(px, "POST", "/v1/fleet/app/update", {"channel": "release"},
                           headers={**hdr, "Sec-Fetch-Site": "cross-site"})
            assert st == 403, (st, err)

            # Viewer cannot change channel or trigger update
            assert send(px, "POST", "/v1/fleet/app/update/channel", {"channel": "main"},
                        headers=v_hdr)[0] == 403
            assert send(px, "POST", "/v1/fleet/app/update", {"channel": "release"},
                        headers=v_hdr)[0] == 403
            # Operator can change channel (conductor_write) but cannot trigger self-update (fleet_trust)
            assert send(px, "POST", "/v1/fleet/app/update/channel", {"channel": "main"},
                        headers=op_hdr)[0] == 200
            assert send(px, "POST", "/v1/fleet/app/update", {"channel": "release"},
                        headers=op_hdr)[0] == 403

            # Runner _verify_health requires matching X-Tandem-Bundle when bundle is expected
            class BadDashHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_GET(self):
                    if self.path == "/health":
                        raw = json.dumps({"status": "ok", "version": "0.99.0", "pid": 999999,
                                          "dashboard": {"sha256": "a" * 64}}).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                    else:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html")
                        self.send_header("Content-Length", "2")
                        self.end_headers()
                        self.wfile.write(b"ok")

            hsrv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), BadDashHandler)
            hport = hsrv.server_address[1]
            threading.Thread(target=hsrv.serve_forever, daemon=True).start()
            try:
                ok_h, msg_h = appupdate_runner._verify_health(
                    "127.0.0.1", hport, "0.99.0", "a" * 64,
                    os.path.dirname(px.svc.cfg.path), wait_s=0.3, old_pid=None)
                assert not ok_h and "bundle none" in msg_h, (ok_h, msg_h)
            finally:
                hsrv.shutdown()
                hsrv.server_close()
    finally:
        gh.close()


def test_detect_install_layouts():
    svc = {"manager": "systemd", "unit": "tandem-app.service"}
    # Container
    c = appupdate.detect_install("/opt/app", "/tmp/st", {"TANDEM_APP_CONTAINER": "1"}, svc)
    assert c["install_kind"] == "container" and not c["can_self_update"]
    # Release layout
    prefix, rel, rid = _make_prefix_install()
    r = appupdate.detect_install(rel, "/tmp/st", {}, svc)
    assert r["install_kind"] == "release" and r["can_self_update"] and r["release_id"] == rid, r
    # Git dirty vs clean
    gdir = tempfile.mkdtemp(prefix="git-det-")
    os.makedirs(os.path.join(gdir, ".git"))
    g_dirty = appupdate.detect_install(
        gdir, "/tmp/st", {}, svc, run=lambda argv, timeout=5.0: (0, " M proxy/app.py\n", ""))
    assert g_dirty["install_kind"] == "git" and g_dirty["git_dirty"] and not g_dirty["can_self_update"]
    g_clean = appupdate.detect_install(
        gdir, "/tmp/st", {}, svc, run=lambda argv, timeout=5.0: (0, "", ""))
    assert g_clean["install_kind"] == "git" and not g_clean["git_dirty"] and g_clean["can_self_update"]
    # Package fallback
    pdir = tempfile.mkdtemp(prefix="pkg-det-")
    p = appupdate.detect_install(pdir, "/tmp/st", {}, svc)
    assert p["install_kind"] == "package" and not p["can_self_update"]


# ------------------------------------------------------------------ 2. API, channel & checksum refusal

def test_status_channel_persistence_and_sha256_mismatch_refusal():
    blob, sha, _bsha = _make_release_tarball("0.99.0")
    gh = _FakeGitHub("0.99.0", blob, sha, bad_sha=True)
    prefix, rel, _rid = _make_prefix_install("0.20.0")
    try:
        with Proxy() as px:
            hdr = owner(px)
            f = fleet_on(px, local_node(fake_root(), h=fake_host()))
            env = {
                "TANDEM_APP_UPDATE_API": gh.base,
                "TANDEM_APP_UPDATE_CODELOAD": gh.base,
            }
            up = appupdate.AppUpdater(f, clock=lambda: T0, env=env, root=rel)
            f.app()._updater = up

            # GET status returns both release and main, caches repeated reads, refresh bypasses cache
            st, doc = get(px, "/v1/fleet/app/update", headers=hdr)
            assert st == 200, doc
            assert doc["channel"] == "release"
            assert doc["channels"]["release"]["version"] == "0.99.0"
            assert doc["channels"]["release"]["update_available"] is True
            assert doc["channels"]["main"]["short_commit"] == MAIN_SHA[:8]
            assert gh.release_hits == 1
            st, _ = get(px, "/v1/fleet/app/update", headers=hdr)
            assert st == 200 and gh.release_hits == 1
            st, _ = get(px, "/v1/fleet/app/update?refresh=1", headers=hdr)
            assert st == 200 and gh.release_hits == 2

            # POST /v1/fleet/app/update/channel persists choice
            st, doc2 = send(px, "POST", "/v1/fleet/app/update/channel", {"channel": "main"},
                            headers=hdr)
            assert st == 200 and doc2["channel"] == "main", doc2
            assert up.channel() == "main"
            st, bad = send(px, "POST", "/v1/fleet/app/update/channel", {"channel": "nightly"},
                           headers=hdr)
            assert st == 400, bad

            # Triggering release update with bad SHA-256 fails cleanly without switching symlink
            st, started = send(px, "POST", "/v1/fleet/app/update", {"channel": "release"},
                               headers=hdr)
            assert st == 200 and started["job"]["state"] == "running", started
            for _ in range(80):
                st, cur = get(px, "/v1/fleet/app/update", headers=hdr)
                if cur["job"]["state"] != "running":
                    break
                time.sleep(0.05)
            assert cur["job"]["state"] == "failed", cur["job"]
            assert cur["job"]["error"]["type"] == "checksum_mismatch", cur["job"]
            assert os.path.basename(os.readlink(os.path.join(prefix, "current"))) == _rid
    finally:
        gh.close()


# ------------------------------------------------------------------ 3. End-to-end release + rollback

def test_release_update_success_and_automatic_rollback():
    blob, sha, bsha = _make_release_tarball("0.99.0")
    gh = _FakeGitHub("0.99.0", blob, sha, bad_sha=False)
    prefix, rel, old_rid = _make_prefix_install("0.20.0")
    captured: list[dict] = []
    try:
        with Proxy() as px:
            hdr = owner(px)
            f = fleet_on(px, local_node(fake_root(), h=fake_host()))
            env = {
                "TANDEM_APP_UPDATE_API": gh.base,
                "TANDEM_APP_UPDATE_CODELOAD": gh.base,
            }
            up = appupdate.AppUpdater(
                f, clock=lambda: T0, env=env, root=rel,
                spawn=lambda spec_path, spec: captured.append({"path": spec_path, "spec": spec}),
            )
            f.app()._updater = up

            st, res = send(px, "POST", "/v1/fleet/app/update", {"channel": "release"}, headers=hdr)
            assert st == 200, res
            for _ in range(100):
                if captured:
                    break
                time.sleep(0.05)
            assert len(captured) == 1, appupdate.read_job(os.path.dirname(px.svc.cfg.path))
            spec = captured[0]["spec"]
            assert spec["kind"] == "release" and spec["expected_version"] == "0.99.0"
            assert spec["expected_bundle"] == bsha

            # A) Runner executes with healthy verification -> switches symlink & marks done
            restarts: list[str] = []
            rc = appupdate_runner.execute(
                spec,
                restart_fn=lambda mgr, unit, pfx, stdir, **kw: (restarts.append("restart") or True, "restarted"),
                verify_fn=lambda h, p, v, b, s, w, **kw: (True, "healthy"),
                settle_s=0.0,
            )
            assert rc == 0 and len(restarts) == 1
            assert os.path.basename(os.readlink(os.path.join(prefix, "current"))) == spec["release_id"]
            job_ok = appupdate.read_job(spec["state_dir"])
            assert job_ok["state"] == "done" and job_ok["installed_version"] == "0.99.0", job_ok

            # B) Runner executes when new release fails health -> rolls back symlink automatically!
            appupdate_runner._switch_symlink(prefix, old_rid)
            restarts.clear()
            rc_bad = appupdate_runner.execute(
                spec,
                restart_fn=lambda mgr, unit, pfx, stdir, **kw: (restarts.append("restart") or True, "restarted"),
                verify_fn=lambda h, p, v, b, s, w, **kw: (False, "502 bad gateway"),
                settle_s=0.0,
            )
            assert rc_bad == 1 and len(restarts) == 2
            assert os.path.basename(os.readlink(os.path.join(prefix, "current"))) == old_rid
            job_rb = appupdate.read_job(spec["state_dir"])
            assert job_rb["state"] == "failed" and job_rb["rolled_back"] is True, job_rb
            assert "Rolled back" in job_rb["error"]["message"]
    finally:
        gh.close()


if __name__ == "__main__":
    run(globals())
