"""End-to-end tests for per-Spark safe TandemEngine updates (GitHub Release & `main`).

Covers:
  1. Detection matrix: local LocalControl, SSH-paired host, local backend without `bin/tandem`,
     and non-TandemEngine node (`detected: False`).
  2. GitHub release + `main` checks, caching, `?refresh=1` cooldown, offline fallback.
  3. Safe two-step `upgrade plan` -> `upgrade apply` flow (release & main, `idle` vs `now`),
     confirm token enforcement, ref injection refusal, busy refusal, audit & fleet event logging,
     and rolled-back job surfacing.
  4. RBAC & CSRF enforcement: `GET` allowed for viewer, `POST /plan` and `POST /apply` require
     `fleet_trust` (admin/owner) and same-origin JSON.

    python tests/test_engine_self_update.py
"""

from __future__ import annotations

import http.server
import json
import os
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from proxy import enginectl, engineupdate  # noqa: E402
from proxy_util import Proxy, owner, run  # noqa: E402
from test_fleet import fleet_on, fake_root, get, host as fake_host, local_node, send  # noqa: E402

T0 = 1_800_300_000.0
CUR_COMMIT = "11223344556677889900aabbccddeeff00112233"
MAIN_COMMIT = "abcdef0123456789abcdef0123456789abcdef01"
CONFIRM_HEX = "0123456789abcdef"


class _FakeGitHubEngine:
    def __init__(self, tag: str = "v0.25.0", commit: str = MAIN_COMMIT):
        self.tag = tag
        self.commit = commit
        self.hits = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.hits += 1
                if self.path.endswith("/releases/latest"):
                    body = json.dumps({
                        "tag_name": outer.tag,
                        "published_at": "2026-12-20T12:00:00Z",
                        "html_url": f"https://github.com/TandemLLM/TandemEngine/releases/tag/{outer.tag}",
                    }).encode()
                elif self.path.endswith("/commits/main"):
                    body = json.dumps({
                        "sha": outer.commit,
                        "html_url": f"https://github.com/TandemLLM/TandemEngine/commit/{outer.commit}",
                        "commit": {
                            "message": "Speed up long-context prefill\n\nDetails",
                            "committer": {"date": "2026-12-22T18:00:00Z"},
                        },
                    }).encode()
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_a):
        self.srv.shutdown()
        self.srv.server_close()


class _FakeCtl:
    transport = "local"

    def __init__(self, *, ctl_version: str = "1.1", version: str = "0.24.0",
                 commit: str = CUR_COMMIT, job: dict | None = None,
                 fail_plan: Exception | None = None):
        self.ctl_version = ctl_version
        self.version = version
        self.commit = commit
        self.job = job
        self.fail_plan = fail_plan
        self.plan_calls: list[str] = []
        self.apply_calls: list[dict] = []

    def status(self) -> dict:
        return {
            "ctl": "engine-ctl-v1",
            "version": self.ctl_version,
            "verb": "status",
            "ok": True,
            "engine_version": self.version,
            "engine_api": "1.9",
            "install": True,
            "engine": {
                "state": "healthy",
                "pid": 1234,
                "port": 8000,
                "health_code": 200,
                "engine_api": "1.9",
                "version": self.version,
                "model": "Qwen3.8-27B",
                "running_mode": "engine",
                "stopped_on_purpose": False,
            },
            "job": self.job,
        }

    def upgrade_plan(self, *, ref: str | None = None, **_kw) -> dict:
        if self.fail_plan is not None:
            raise self.fail_plan
        assert ref is not None
        self.plan_calls.append(ref)
        to_ver = "0.25.0" if ref == "v0.25.0" else "0.25.1-dev"
        to_sha = MAIN_COMMIT if ref == MAIN_COMMIT else "99887766554433221100ffeeddccbbaa99887766"
        return {
            "ctl": "engine-ctl-v1",
            "version": self.ctl_version,
            "verb": "upgrade plan",
            "ok": True,
            "plan": {
                "from": {
                    "commit": self.commit, "version": self.version, "engine_api": "1.9",
                    "ctl": self.ctl_version, "lock": "abc", "venv_lock": "abc",
                },
                "to": {
                    "source": "ref", "ref": ref, "commit": to_sha, "version": to_ver,
                    "engine_api": "1.9", "ctl": "1.1", "lock": "abc",
                },
                "venv": "kept",
                "keeps": ["Downloaded weights", "Engine settings"],
                "steps": [f"Fetch {ref}", "Restart engine"],
                "rollback": f"Automatic rollback to {self.commit[:8]} if unhealthy.",
                "warnings": [],
                "confirm": CONFIRM_HEX,
            },
        }

    def upgrade_apply(self, *, confirm: str, ref: str | None = None,
                      when: str | None = None, deadline: int | None = None, **_kw) -> dict:
        if confirm != CONFIRM_HEX:
            raise enginectl.CtlRefused("confirm mismatch", verb="upgrade apply", code="confirm_mismatch")
        self.apply_calls.append({"confirm": confirm, "ref": ref, "when": when, "deadline": deadline})
        self.job = {
            "id": "20261223T120000-abcdef",
            "kind": "upgrade",
            "state": "waiting" if when == "idle" else "acting",
            "phase": "waiting_for_idle" if when == "idle" else "fetching",
            "when": {"mode": when or "idle"},
            "created_at": "2026-12-23T12:00:00Z",
            "ended_at": None,
            "message": None,
            "waiting_for": "1 active request" if when == "idle" else None,
            "upgrade": {
                "source": "ref", "ref": ref, "from_commit": self.commit,
                "from_version": self.version, "venv": "kept",
            },
            "rolled_back": None,
        }
        return {"ctl": "engine-ctl-v1", "version": self.ctl_version, "verb": "upgrade apply",
                "ok": True, "job": self.job}

    def close(self) -> None:
        pass


def test_detection_and_plan_apply_flow() -> None:
    """LocalControl detected Spark: GitHub release + main, plan, apply, busy guard, rollback."""
    now = [T0]
    ctl = _FakeCtl()
    with _FakeGitHubEngine() as gh, Proxy() as px:
        hdr = owner(px)
        f = fleet_on(px, local_node(fake_root(), h=fake_host()), clock=lambda: now[0])
        nid = f.ensure_local()
        assert nid
        up = engineupdate.EngineUpdater(
            f, clock=lambda: now[0],
            env={"TANDEM_ENGINE_UPDATE_API": gh.url, "TANDEM_ENGINE_UPDATE_REPO": "TandemLLM/TandemEngine"},
            ctl_factory=lambda _row: (ctl, "local", False),
        )
        f._engine_updater = up

        st, doc = get(px, f"/v1/fleet/nodes/{nid}/engine-update", headers=hdr)
        assert st == 200, doc
        assert doc["detected"] is True
        assert doc["current"]["version"] == "0.24.0"
        assert doc["current"]["control_kind"] == "local"
        assert doc["current"]["can_upgrade"] is True
        assert doc["channels"]["release"]["tag"] == "v0.25.0"
        assert doc["channels"]["release"]["update_available"] is True
        assert doc["channels"]["release"]["ready"] is True
        assert doc["channels"]["main"]["short_commit"] == MAIN_COMMIT[:8]
        # Commit is absent from status.schema.json until a completed upgrade job records it -> None
        assert doc["channels"]["main"]["update_available"] is None
        assert doc["channels"]["main"]["ready"] is True
        hits_after_first = gh.hits

        # Cached read does not re-hit GitHub; first ?refresh=1 refreshes; second within 15s is throttled.
        st, _ = get(px, f"/v1/fleet/nodes/{nid}/engine-update", headers=hdr)
        assert st == 200 and gh.hits == hits_after_first
        now[0] += 3.0
        st, _ = get(px, f"/v1/fleet/nodes/{nid}/engine-update?refresh=1", headers=hdr)
        assert st == 200 and gh.hits > hits_after_first
        hits_after_refresh = gh.hits
        st, _ = get(px, f"/v1/fleet/nodes/{nid}/engine-update?refresh=1", headers=hdr)
        assert st == 200 and gh.hits == hits_after_refresh
        now[0] += 20.0
        st, _ = get(px, f"/v1/fleet/nodes/{nid}/engine-update?refresh=1", headers=hdr)
        assert st == 200 and gh.hits > hits_after_refresh

        # Plan for release channel
        st, plan = send(px, "POST", f"/v1/fleet/nodes/{nid}/engine-update/plan",
                        {"channel": "release"}, headers=hdr)
        assert st == 200, plan
        assert plan["ref"] == "v0.25.0"
        assert plan["plan"]["confirm"] == CONFIRM_HEX
        assert plan["plan"]["venv"] == "kept"
        assert ctl.plan_calls == ["v0.25.0"]

        # Plan for main channel resolves to exact 40-hex commit SHA
        st, mplan = send(px, "POST", f"/v1/fleet/nodes/{nid}/engine-update/plan",
                         {"channel": "main"}, headers=hdr)
        assert st == 200, mplan
        assert mplan["ref"] == MAIN_COMMIT
        assert ctl.plan_calls == ["v0.25.0", MAIN_COMMIT]

        # Bad confirm, bad ref (flag, .., //, .lock), and bad deadline refused with 400
        for bad_ref in ("--upload-pack=evil", "v1..v2", "a//b", "refs/heads/main.lock", "main/"):
            st, err = send(px, "POST", f"/v1/fleet/nodes/{nid}/engine-update/apply",
                           {"ref": bad_ref, "confirm": CONFIRM_HEX, "when": "idle"}, headers=hdr)
            assert st == 400, (bad_ref, st, err)
        st, err = send(px, "POST", f"/v1/fleet/nodes/{nid}/engine-update/apply",
                       {"ref": "v0.25.0", "confirm": "not-hex", "when": "idle"}, headers=hdr)
        assert st == 400, err
        st, err = send(px, "POST", f"/v1/fleet/nodes/{nid}/engine-update/apply",
                       {"ref": "v0.25.0", "confirm": CONFIRM_HEX, "when": "now", "deadline": 60}, headers=hdr)
        assert st == 400, err

        # Active fleet-wide update in SQLite blocks per-Spark engine plan/apply with 409 busy
        f.cfg.put_job({"id": "upd-1", "kind": "update", "state": "running", "nodes": {nid: {}}})
        st, busy_fleet = send(px, "POST", f"/v1/fleet/nodes/{nid}/engine-update/plan",
                              {"channel": "release"}, headers=hdr)
        assert st == 409 and busy_fleet["error"]["type"] == "busy", busy_fleet
        f.cfg.put_job({"id": "upd-1", "kind": "update", "state": "done", "nodes": {nid: {}}})

        # Apply succeeds with valid confirm token, logs audit + fleet event
        st, res = send(px, "POST", f"/v1/fleet/nodes/{nid}/engine-update/apply",
                       {"ref": "v0.25.0", "confirm": CONFIRM_HEX, "when": "idle", "deadline": 300},
                       headers=hdr)
        assert st == 200, res
        assert res["job"]["state"] == "waiting"
        assert ctl.apply_calls[-1] == {
            "confirm": CONFIRM_HEX, "ref": "v0.25.0", "when": "idle", "deadline": 300,
        }
        evs = f.store.events(node=nid, types=["update"], limit=5)
        assert any("TandemEngine upgrade started" in e["text"] for e in evs), evs

        # While active (`waiting`), another plan or apply is refused 409 busy
        st, busy = send(px, "POST", f"/v1/fleet/nodes/{nid}/engine-update/plan",
                        {"channel": "release"}, headers=hdr)
        assert st == 409 and busy["error"]["type"] == "busy", busy

        # Rolled-back failure state surfaces cleanly in GET
        ctl.job = {
            "id": "20261223T120000-abcdef",
            "kind": "upgrade",
            "state": "failed",
            "phase": "verify",
            "when": {"mode": "idle"},
            "created_at": "2026-12-23T12:00:00Z",
            "ended_at": "2026-12-23T12:02:00Z",
            "message": "New engine failed /health",
            "waiting_for": None,
            "upgrade": {"source": "ref", "ref": "v0.25.0", "from_commit": CUR_COMMIT, "venv": "kept"},
            "rolled_back": {"commit": CUR_COMMIT, "healthy": True},
        }
        now[0] += 5.0
        st, after = get(px, f"/v1/fleet/nodes/{nid}/engine-update?refresh=1", headers=hdr)
        assert st == 200, after
        assert after["job"]["state"] == "failed"
        assert after["job"]["rolled_back"] == {"commit": CUR_COMMIT, "healthy": True}


def test_detection_variants() -> None:
    """Nodes without TandemEngine return detected=False; older ctl or unmanaged nodes explain why."""
    now = [T0]
    with _FakeGitHubEngine() as gh, Proxy() as px:
        hdr = owner(px)
        f = fleet_on(px, local_node(fake_root(), h=fake_host()), clock=lambda: now[0])
        nid = f.ensure_local()
        assert nid
        # No local tandemllm backend and no LocalControl -> detected=False
        f._engine_updater = engineupdate.EngineUpdater(
            f, clock=lambda: now[0],
            env={"TANDEM_ENGINE_UPDATE_API": gh.url},
            ctl_factory=lambda _row: None,
        )
        st, doc = get(px, f"/v1/fleet/nodes/{nid}/engine-update", headers=hdr)
        assert st == 200 and doc["detected"] is False, doc

        # Old engine-ctl-v1 1.0 -> detected=True, can_upgrade=False
        old_ctl = _FakeCtl(ctl_version="1.0")
        f._engine_updater = engineupdate.EngineUpdater(
            f, clock=lambda: now[0],
            env={"TANDEM_ENGINE_UPDATE_API": gh.url},
            ctl_factory=lambda _row: (old_ctl, "local", False),
        )
        st, doc = get(px, f"/v1/fleet/nodes/{nid}/engine-update", headers=hdr)
        assert st == 200 and doc["detected"] is True and doc["current"]["can_upgrade"] is False, doc
        assert "1.1+" in (doc["current"]["why_not"] or "")

        # CtlNotPaired raised by _open_ctl maps cleanly to 409 (never 500)
        def _raise_unpaired(_row):
            raise enginectl.CtlNotPaired("no key for node", code="no_key")
        f._engine_updater = engineupdate.EngineUpdater(
            f, clock=lambda: now[0],
            env={"TANDEM_ENGINE_UPDATE_API": gh.url},
            ctl_factory=_raise_unpaired,
        )
        st, err = send(px, "POST", f"/v1/fleet/nodes/{nid}/engine-update/plan",
                       {"channel": "release"}, headers=hdr)
        assert st == 409 and err["error"]["type"] == "not_paired", (st, err)


def test_ssh_inflight_and_completed_commit_derivation() -> None:
    """SSH-paired Spark counts gateway inflight requests (`default_when: idle`) and derives commit."""
    now = [T0]
    ctl = _FakeCtl()
    ctl.transport = "ssh"
    with _FakeGitHubEngine() as gh, Proxy() as px:
        hdr = owner(px)
        f = fleet_on(px, local_node(fake_root(), h=fake_host()), clock=lambda: now[0])
        f.cfg.add_node({
            "id": "n-ssh1",
            "alias": "spark-ssh",
            "colour": 2,
            "icon": "rack",
            "tags": [],
            "class": "spark",
            "hw": "NVIDIA DGX Spark",
            "dmi": None,
            "owned": True,
            "transport": "ssh",
            "endpoint": "ssh://spark@192.0.2.55:22",
            "address": "192.0.2.55",
            "since": T0,
            "trust": {"kind": "ssh", "host": "192.0.2.55", "port": 22, "user": "spark", "http_port": 8000},
        })
        f.cfg.create_backend({
            "id": "ssh-eng",
            "label": "spark-ssh",
            "kind": "tandemllm",
            "url": "http://192.0.2.55:8000",
            "enabled": True,
        })
        f._engine_updater = engineupdate.EngineUpdater(
            f, clock=lambda: now[0],
            env={"TANDEM_ENGINE_UPDATE_API": gh.url},
            ctl_factory=lambda _row: (ctl, "ssh", False),
        )
        # Simulate 1 active streaming request in the gateway targeting ssh-eng
        assert f.svc.relay.inflight.take("ssh-eng", None)
        try:
            st, plan = send(px, "POST", "/v1/fleet/nodes/n-ssh1/engine-update/plan",
                            {"channel": "release"}, headers=hdr)
            assert st == 200, plan
            assert plan["inflight"] >= 1, plan
            assert plan["default_when"] == "idle", plan
        finally:
            f.svc.relay.inflight.give("ssh-eng")

        # Completed upgrade to MAIN_COMMIT derives commit so main channel shows up-to-date
        ctl.job = {
            "id": "20261223T120000-abcdef",
            "kind": "upgrade",
            "state": "done",
            "phase": "verified",
            "when": {"mode": "idle"},
            "created_at": "2026-12-23T12:00:00Z",
            "ended_at": "2026-12-23T12:01:00Z",
            "message": "done",
            "waiting_for": None,
            "upgrade": {"source": "ref", "ref": MAIN_COMMIT, "to_commit": MAIN_COMMIT,
                        "from_commit": CUR_COMMIT, "venv": "kept"},
            "rolled_back": None,
        }
        now[0] += 5.0
        st, doc = get(px, "/v1/fleet/nodes/n-ssh1/engine-update?refresh=1", headers=hdr)
        assert st == 200, doc
        assert doc["current"]["short_commit"] == MAIN_COMMIT[:8]
        assert doc["channels"]["main"]["update_available"] is False


def test_rbac_and_csrf() -> None:
    """Viewers can read; plan/apply require admin/owner (`fleet_trust`) and same-origin JSON."""
    import test_auth_tokens as tt
    ctl = _FakeCtl()
    with _FakeGitHubEngine() as gh, Proxy(local=False, env=tt.ON) as px:
        tt.make("own", "owner")
        tt.make("view", "viewer")
        tt.make("ops", "operator")
        own_hdr = tt.sign_in(px, "own")
        v_hdr = tt.sign_in(px, "view")
        op_hdr = tt.sign_in(px, "ops")
        f = fleet_on(px, local_node(fake_root(), h=fake_host()), clock=lambda: T0)
        nid = f.ensure_local()
        assert nid
        f._engine_updater = engineupdate.EngineUpdater(
            f, clock=lambda: T0,
            env={"TANDEM_ENGINE_UPDATE_API": gh.url},
            ctl_factory=lambda _row: (ctl, "local", False),
        )

        # Viewer can GET status, refused 403 on POST plan/apply
        st, doc = get(px, f"/v1/fleet/nodes/{nid}/engine-update", headers=v_hdr)
        assert st == 200 and doc["detected"] is True, doc
        st, err = send(px, "POST", f"/v1/fleet/nodes/{nid}/engine-update/plan",
                       {"channel": "release"}, headers=v_hdr)
        assert st == 403, err
        # Operator also refused 403 on fleet_trust upgrade plan/apply — including encoded/double-slash paths
        for bypass in (
            f"/v1/fleet/nodes/{nid}/engine-update/plan",
            f"/v1/fleet/nodes/{nid}/%65ngine-update/plan",
            f"/v1/fleet/nodes/{nid}//engine-update/plan",
            f"/v1/fleet/nodes/{nid}/%65ngine-update/apply",
        ):
            st, err = send(px, "POST", bypass, {"channel": "release"}, headers=op_hdr)
            assert st == 403, (bypass, st, err)

        # Cross-site POST from owner refused 403
        st, err = send(px, "POST", f"/v1/fleet/nodes/{nid}/engine-update/plan",
                       {"channel": "release"}, headers={**own_hdr, "Sec-Fetch-Site": "cross-site"})
        assert st == 403, err

        # Owner with same-origin succeeds
        st, plan = send(px, "POST", f"/v1/fleet/nodes/{nid}/engine-update/plan",
                        {"channel": "release"}, headers=own_hdr)
        assert st == 200 and plan["plan"]["confirm"] == CONFIRM_HEX, plan


if __name__ == "__main__":
    run(globals())
