"""Regression suite for local Spark full control, truthful operational status,
self-enrollment guards, Health recovery, and sanitized diagnostic bundle export.

Covers the full class of failures seen when a local Spark runs TandemApp without
an active TandemNode agent (or with a down local engine, drain state, duplicate
local SSH registration, stale metric ring, or unbound ConnectX PCI hardware).

    python tests/test_local_spark_recovery.py
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ports import free_port  # noqa: E402
from proxy import app as proxy_app  # noqa: E402
from proxy import config as config_mod  # noqa: E402
from proxy import fleet as fleet_mod  # noqa: E402
from proxy import fleetdiagnostics  # noqa: E402
from proxy import fleetstate  # noqa: E402
from proxy import nodesource  # noqa: E402
from proxy_util import Proxy, owner, run  # noqa: E402
from test_fleet import Engine, FakeBuf, host as fake_host, local_node, ok, get, send  # noqa: E402

ADMIN = "recovery-admin-token-0123456789abcdef"
SERIAL = "GX10-DC1C-TEST-001"
T0 = 1_800_100_001.0


def _write(root: str, rel: str, text: str) -> str:
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)
    return p


def fake_gx10_root(*, with_pci_cx7: bool = True, with_mlx5_net: bool = False) -> str:
    r = tempfile.mkdtemp(prefix="gx10-root-")
    _write(r, "etc/dgx-release", f'DGX_PRETTY_NAME="NVIDIA DGX Spark"\nDGX_SERIAL_NUMBER="{SERIAL}"\n')
    _write(r, "etc/os-release", 'PRETTY_NAME="Ubuntu 24.04.3 LTS"\n')
    _write(r, "etc/machine-id", "abcdef0123456789abcdef0123456789\n")
    _write(r, "sys/class/dmi/id/product_name", "ASUSTeK GX10\n")
    _write(r, "sys/class/dmi/id/product_serial", f"{SERIAL}\n")
    _write(r, "sys/class/net/eth0/operstate", "up\n")
    _write(r, "sys/class/net/eth0/speed", "10000\n")
    _write(r, "sys/class/net/eth0/mtu", "1500\n")
    if with_pci_cx7:
        _write(r, "sys/bus/pci/devices/0000:01:00.0/vendor", "0x15b3\n")
        _write(r, "sys/bus/pci/devices/0000:01:00.1/vendor", "0x15b3\n")
    if with_mlx5_net:
        _write(r, "sys/class/net/enp1s0f0np0/device/vendor", "0x15b3\n")
        _write(r, "sys/class/net/enp1s0f0np0/operstate", "up\n")
        _write(r, "sys/class/net/enp1s0f0np0/speed", "200000\n")
        _write(r, "sys/class/net/enp1s0f0np0/mtu", "9000\n")
    return r


def fake_engine_dir(port: int, *, marker_file: str) -> str:
    """Create a verifiable local TandemLLM engine directory with an executable bin/tandem."""
    d = tempfile.mkdtemp(prefix="local-engine-dir-")
    _write(d, "serve.env", f"QSE_PORT={port}\nQSE_MODEL_ID=Qwen3.8-27B\n")
    script = _write(
        d,
        "bin/tandem",
        "#!/bin/sh\n"
        f'echo "$@" >> "{marker_file}"\n'
        'sub="$2"\n'
        'case "$sub" in\n'
        f'  status) echo \'{{"ctl":"engine-ctl-v1","version":"1.1","verb":"status","ok":true,"engine":{{"state":"down","port":{port},"model":"Qwen3.8-27B","version":"0.20.0"}}}}\' ;;\n'
        '  start|stop|restart) echo \'{"ctl":"engine-ctl-v1","version":"1.1","verb":"\'$sub\'","ok":true,"job":{"id":"local-j1","action":"\'$sub\'","state":"done","message":"ok"}}\' ;;\n'
        '  *) echo \'{"ctl":"engine-ctl-v1","version":"1.1","ok":true}\' ;;\n'
        'esac\n'
        "exit 0\n",
    )
    os.chmod(script, os.stat(script).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return d


def backend_env(backend_port: int) -> dict[str, str]:
    return {
        "TANDEM_BACKENDS": "engine",
        "TANDEM_BACKEND_ENGINE_KIND": "tandemllm",
        "TANDEM_BACKEND_ENGINE_URL": f"http://127.0.0.1:{backend_port}/v1",
        "TANDEM_BACKEND_ENGINE_LABEL": "local-gx10",
    }


def build_fleet(px: Proxy, *, backend_port: int, root: str, lan_ip: str = "192.168.1.150",
                clock=None, engine_dir: str | None = None, logbuf=None,
                with_closed_agent: bool = False) -> tuple[config_mod.ConfigDB, fleet_mod.Fleet]:
    cfg = px.svc.cfg
    closed_agent_port = free_port()
    old_port = os.environ.get("TANDEM_NODE_PORT")
    old_dir = os.environ.get("TANDEM_ENGINE_DIR")
    os.environ["TANDEM_NODE_PORT"] = str(closed_agent_port)
    if engine_dir:
        os.environ["TANDEM_ENGINE_DIR"] = engine_dir
    else:
        os.environ.pop("TANDEM_ENGINE_DIR", None)
    try:
        clk = clock or (lambda: T0)
        node = local_node(root, h=fake_host(), address=lan_ip, logbuf=logbuf)
        agent = (nodesource.AgentNode(f"http://127.0.0.1:{closed_agent_port}",
                                      secret="test-local-secret", clock=clk)
                 if with_closed_agent else None)
        f = fleet_mod.Fleet(px.svc, node, port=px.port, clock=clk,
                            log=px.logs.append, agent=agent)
        f.cfg = cfg
        f.may_sleep = False
        f.ensure_local()
        proxy_app.STATE["fleet"] = f
    finally:
        if old_port is None:
            os.environ.pop("TANDEM_NODE_PORT", None)
        else:
            os.environ["TANDEM_NODE_PORT"] = old_port
        if old_dir is None:
            os.environ.pop("TANDEM_ENGINE_DIR", None)
        else:
            os.environ["TANDEM_ENGINE_DIR"] = old_dir
    return cfg, f


# ---------------------------------------------------------------------------- 1. Full GX10 failure repro

def test_gx10_repro_truthful_status_health_and_metrics():
    """Reproduce the exact GX10 failure profile: :7700 refused, :8020 refused,
    node drained, duplicate 127.0.0.1 SSH host, stale 6h decode ring, PCI ConnectX
    present with unbound driver."""
    dead_port = free_port()
    root = fake_gx10_root(with_pci_cx7=True, with_mlx5_net=False)
    now = [T0]
    with Proxy(env=backend_env(dead_port)) as px:
        hdr = owner(px)
        cfg, f = build_fleet(px, backend_port=dead_port, root=root, clock=lambda: now[0],
                             with_closed_agent=True)
        # Probe backend so it is marked down
        px.svc.health.check(cfg.backends()[0])
        assert px.svc.backends_view()[0]["state"] == "down"

        local = cfg.nodes()[0]
        nid = local["id"]
        st, drain_plan = get(px, f"/v1/fleet/nodes/{nid}/actions/drain", headers=hdr)
        assert st == 200 and drain_plan["allowed"], drain_plan
        st, _ = send(px, "POST", f"/v1/fleet/nodes/{nid}/actions/drain",
                     {"confirm": drain_plan["confirm"]}, headers=hdr)
        assert st == 200

        # Create a deployment record on this local Spark
        st, dep = send(px, "POST", "/v1/fleet/deployments", {
            "name": "Qwen3.8-27B",
            "model": "qwen3.8-27b",
            "api_id": "qwen3.8-27b",
            "type": "single",
            "members": [nid],
            "pack": "q4",
            "ctx": 32768,
        }, headers=hdr)
        assert st in (200, 201), dep

        # Seed a stale historical throughput sample 3 hours ago so the 6h ring isn't empty
        f.store.ring((nid, "tps")).add(T0 - 3 * 3600, 42.5)
        f.store.ring((nid, "temp")).add(T0 - 3 * 3600, 68.0)

        # Seed a duplicate SSH entry pointing to 127.0.0.1
        dup_id = "ssh-dup-127"
        cfg.add_node({
            "id": dup_id,
            "alias": "gx10-dup",
            "colour": 2,
            "icon": "desk",
            "tags": ["ssh"],
            "hw": "NVIDIA DGX Spark",
            "dmi": "",
            "owned": True,
            "transport": "ssh",
            "address": "127.0.0.1",
            "endpoint": "ssh://127.0.0.1:22",
            "version": "",
            "trust": {"kind": "ssh", "via": "code", "host": "127.0.0.1", "ssh_port": 22, "http_port": dead_port},
        })

        # 1) /health emits X-Tandem-Controller: 1
        st, hdrs, _ = px.get("/health")
        assert st == 200
        assert hdrs.get("X-Tandem-Controller") == "1", hdrs

        # 2) GET /v1/fleet/summary reports unavailable (never healthy/ok)
        st, summary = get(px, "/v1/fleet/summary", headers=hdr)
        assert st == 200, summary
        assert summary["readiness"] == "unavailable", summary
        assert summary["deployments"]["expected"] == 1
        assert summary["deployments"]["serving"] == 0
        assert summary["members"]["drained"] == 1
        assert summary["duplicates"] == 1
        assert summary["primary_target"] == f"node:{nid}"

        # 3) GET /v1/fleet/nodes validates contract, exposes operational + capabilities + PCI CX7 evidence,
        #    and contains zero raw markdown backticks in status_text
        st, nodes_doc = get(px, "/v1/fleet/nodes", headers=hdr)
        assert st == 200
        ok(nodes_doc, "nodes")
        ln = next(x for x in nodes_doc["nodes"] if x["id"] == nid)
        assert "`" not in ln["status_text"], ln["status_text"]
        assert ln["inventory_source"] == "process"
        assert "ConnectX PCI device" in (ln["inventory"]["cx7"] or ""), ln["inventory"]["cx7"]
        assert ln["operational"]["agent"]["state"] == "unreachable"
        assert ln["operational"]["maintenance"]["state"] == "drained"
        assert ln["capabilities"]["setup.open"]["available"] is False
        assert ln["capabilities"]["setup.open"]["reason"] == "local_engine_unreachable"
        dup = next(x for x in nodes_doc["nodes"] if x["id"] == dup_id)
        assert dup["operational"]["duplicate_of"] == nid

        # 4) GET /v1/fleet/deployments suppresses stale derived card and shows drained + engine_down
        st, deps_doc = get(px, "/v1/fleet/deployments", headers=hdr)
        assert st == 200
        ok(deps_doc, "deployments")
        assert len(deps_doc["deployments"]) == 1, [d["id"] for d in deps_doc["deployments"]]
        d0 = deps_doc["deployments"][0]
        assert d0["id"] == dep["id"]
        ms0 = d0["member_states"][0]
        assert ms0["state"] == "draining"
        assert ms0["maintenance"] == "drained"
        assert ms0["engine_state"] == "down"

        # 5) GET /v1/fleet/metrics marks 3h-old decode sample as stale/unavailable
        st, mdoc = get(px, f"/v1/fleet/metrics?source=deployment:{dep['id']}&metric=tps&range=6h", headers=hdr)
        assert st == 200
        ok(mdoc, "metrics")
        s0 = mdoc["series"][0]
        assert s0["current"]["state"] in ("stale", "unavailable"), s0["current"]

        # 6) Setup relay blames local engine (host:port), NOT the agent
        st, serr = get(px, f"/v1/fleet/nodes/{nid}/setup/models", headers=hdr)
        assert st == 502, (st, serr)
        err_obj = serr.get("error") or {}
        assert err_obj.get("code") == "local_engine_unreachable", serr
        assert str(dead_port) in err_obj.get("message", ""), serr
        assert "agent" not in err_obj.get("message", "").lower(), serr

        # 7) Health includes node:<id> card with causal findings & recovery commands
        st, hdoc = get(px, "/v1/fleet/health", headers=hdr)
        assert st == 200
        ok(hdoc, "health")
        assert len(hdoc["nodes"]) == 1
        ncard = hdoc["nodes"][0]
        assert ncard["id"] == f"node:{nid}"
        codes = {x["code"]: x for x in ncard["findings"]}
        assert "local_engine_unreachable" in codes
        assert "agent_unreachable" in codes
        assert "node_drained" in codes
        assert "duplicate_local_host" in codes
        assert ncard["commands"], "expected copyable recovery commands"

        # 8) Health fixes: undrain and remove_duplicate clear their findings cleanly
        st, fix1 = send(px, "POST", f"/v1/fleet/health/node:{nid}/fix", {"action": "undrain"}, headers=hdr)
        assert st == 200, fix1
        assert fix1["cleared"] is True
        assert cfg.node(nid)["drain"] is None

        st, fix2 = send(px, "POST", f"/v1/fleet/health/node:{nid}/fix", {"action": "remove_duplicate"}, headers=hdr)
        assert st == 200, fix2
        assert fix2["cleared"] is True
        assert not any(n["id"] == dup_id for n in cfg.nodes())

        # 9) Health guide for recover_local returns actionable commands
        st, fix3 = send(px, "POST", f"/v1/fleet/health/node:{nid}/fix", {"action": "recover_local"}, headers=hdr)
        assert st == 200, fix3
        assert fix3["guide"]["commands"]


# ---------------------------------------------------------------------------- 2. Verified LocalControl full control

def test_verified_local_control_starts_stops_restarts_without_agent():
    """With a verified TANDEM_ENGINE_DIR matching the backend port, TandemApp gets
    full local engine start/stop/restart control even when TandemNode (:7700) is off."""
    port = free_port()
    marker = tempfile.NamedTemporaryFile(prefix="local-ctl-marker-", delete=False)
    marker.close()
    edir = fake_engine_dir(port, marker_file=marker.name)
    root = fake_gx10_root()
    old_dir = os.environ.get("TANDEM_ENGINE_DIR")
    os.environ["TANDEM_ENGINE_DIR"] = edir
    try:
        with Proxy(env=backend_env(port)) as px:
            hdr = owner(px)
            cfg, f = build_fleet(px, backend_port=port, root=root, engine_dir=edir)
            nid = cfg.nodes()[0]["id"]
            row = cfg.nodes()[0]
            res = f.control().resolve_engine(row, f.here(), backend=cfg.backends()[0])
            assert res.kind == "local", res
            assert res.engine_dir == edir
            assert res.managed is True

            st, ndoc = get(px, "/v1/fleet/nodes", headers=hdr)
            assert st == 200
            ln = next(x for x in ndoc["nodes"] if x["id"] == nid)
            assert ln["capabilities"]["engine.start"]["available"] is True
            assert ln["capabilities"]["engine.start"]["via"] == "local"
            assert ln["capabilities"]["engine.stop"]["available"] is True
            assert ln["capabilities"]["engine.restart"]["available"] is True

            for act in ("start-engine", "stop-engine", "restart-engine"):
                st, plan = get(px, f"/v1/fleet/nodes/{nid}/actions/{act}", headers=hdr)
                assert st == 200, (act, plan)
                ok(plan, "action-plan")
                assert plan["allowed"] is True, (act, plan)

            st, plan = get(px, f"/v1/fleet/nodes/{nid}/actions/start-engine", headers=hdr)
            body = {"confirm": plan["confirm"]} if plan.get("confirm") else {}
            st, r = send(px, "POST", f"/v1/fleet/nodes/{nid}/actions/start-engine",
                         body, headers=hdr)
            assert st == 200, r
            ok(r, "action-result")

            st, dep = send(px, "POST", "/v1/fleet/deployments", {
                "name": "LocalModel",
                "model": "qwen3.8-27b",
                "api_id": "qwen3.8-27b",
                "type": "single",
                "members": [nid],
                "pack": "q4",
                "ctx": 32768,
            }, headers=hdr)
            assert st in (200, 201), dep
            st, ddoc = get(px, "/v1/fleet/deployments", headers=hdr)
            assert st == 200
            d0 = next(x for x in ddoc["deployments"] if x["id"] == dep["id"])
            assert d0["managed"] is True
            assert d0["member_states"][0]["control"] == "local"
    finally:
        if old_dir is None:
            os.environ.pop("TANDEM_ENGINE_DIR", None)
        else:
            os.environ["TANDEM_ENGINE_DIR"] = old_dir
        try:
            os.unlink(marker.name)
        except OSError:
            pass


# ---------------------------------------------------------------------------- 3. Self-enrollment guard

def test_self_enrollment_guard_refuses_loopback_and_local_lan():
    """Pairing 127.0.0.1, localhost, or this Spark's own LAN IP must be refused
    with 409 local_host_already_present before key install or token rotation."""
    port = free_port()
    root = fake_gx10_root()
    with Proxy(env=backend_env(port)) as px:
        hdr = owner(px)
        build_fleet(px, backend_port=port, root=root, lan_ip="192.168.1.150")
        for addr in ("127.0.0.1", "localhost", "::1", "192.168.1.150"):
            # probe returns 200 with finding.code == local_host_already_present
            st, doc = send(px, "POST", "/v1/fleet/engines/probe", {"address": addr}, headers=hdr)
            assert st == 200, (addr, st, doc)
            assert (doc.get("finding") or {}).get("code") == "local_host_already_present", (addr, doc)

            st, doc = send(px, "POST", "/v1/fleet/engines/pair/start", {"address": addr}, headers=hdr)
            assert st == 409, (addr, st, doc)
            assert (doc.get("error") or doc).get("code") == "local_host_already_present", (addr, doc)

            st, doc = send(px, "POST", "/v1/fleet/engines/connect/password/plan",
                           {"host": addr, "user": "spark"}, headers=hdr)
            assert st == 409, (addr, st, doc)
            assert (doc.get("error") or doc).get("code") == "local_host_already_present", (addr, doc)

            st, doc = send(px, "POST", "/v1/fleet/engines/connect/key/new",
                           {"host": addr, "user": "spark"}, headers=hdr)
            assert st == 409, (addr, st, doc)
            assert (doc.get("error") or doc).get("code") == "local_host_already_present", (addr, doc)


# ---------------------------------------------------------------------------- 4. Address flap guard

def test_address_guard_rejects_wildcard_and_keeps_valid_lan():
    assert fleetstate.is_usable_lan_address("192.168.1.150") is True
    assert fleetstate.is_usable_lan_address("0.0.0.0") is False
    assert fleetstate.is_usable_lan_address("::") is False
    assert fleetstate.is_usable_lan_address("127.0.0.1") is False

    root = fake_gx10_root()
    src = local_node(root, address="0.0.0.0")
    assert src.address() != "0.0.0.0"


# ---------------------------------------------------------------------------- 5. Sanitized diagnostic bundle

def test_diagnostics_bundle_zero_secrets_and_partial_resilience():
    """POST /v1/fleet/diagnostics strips secrets/keys/tokens, respects privacy
    toggles, stays bounded, and never crashes when one collector raises."""
    port = free_port()
    root = fake_gx10_root()
    secret_tok = "sk-tandem-SUPERSECRETTOKEN1234567890"
    buf = FakeBuf([
        {"seq": 1, "ts": "2026-12-23T11:00:00Z", "level": "info", "source": "app",
         "msg": f"Authorization: Bearer {secret_tok}"},
        {"seq": 2, "ts": "2026-12-23T11:00:01Z", "level": "warning", "source": "app",
         "msg": "ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYMockSecretKey sk-ssh-ed25519@openssh.com AAAAGnNrLXNzaC1lZDI1NTE5MockFidoKey u@h"},
        {"seq": 3, "ts": "2026-12-23T11:00:02Z", "level": "error", "source": "app",
         "msg": 'Cookie: tandem_session=abcdef0123456789secretcookie Authorization: Basic dXNlcjpwYXNz {"password": "MyQuotedSecret99"}'},
    ])
    with Proxy(env=backend_env(port)) as px:
        hdr = owner(px)
        _, f = build_fleet(px, backend_port=port, root=root, lan_ip="192.168.1.150", logbuf=buf)
        st, bundle = send(px, "POST", "/v1/fleet/diagnostics", {
            "include_logs": True,
            "include_network_details": False,
            "note": f"Tried with Bearer {secret_tok} on 192.168.1.150",
        }, headers=hdr)
        assert st == 200, bundle
        raw = json.dumps(bundle)
        assert secret_tok not in raw, "Bearer token leaked into diagnostic bundle!"
        assert "abcdef0123456789secretcookie" not in raw, "Session cookie leaked!"
        assert "AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYMockSecretKey" not in raw, "ECDSA SSH key leaked!"
        assert "AAAAGnNrLXNzaC1lZDI1NTE5MockFidoKey" not in raw, "FIDO SSH key leaked!"
        assert "dXNlcjpwYXNz" not in raw, "Basic auth credential leaked!"
        assert "MyQuotedSecret99" not in raw, "Quoted JSON password leaked!"
        assert "192.168.1.150" not in raw, "LAN IP leaked when include_network_details=False!"
        assert bundle["format_version"] == "1.0"
        assert "TandemApp Diagnostic Report" in bundle["markdown"]

        st, bundle2 = send(px, "POST", "/v1/fleet/diagnostics", {
            "include_logs": False,
            "include_network_details": True,
        }, headers=hdr)
        assert st == 200
        assert bundle2["logs"] == []

        orig_health = f.health

        class _Boom:
            def all(self, fresh=False):
                raise RuntimeError("boom-health")

        f.health = lambda: _Boom()
        try:
            bundle3 = fleetdiagnostics.build_bundle(f, {})
            assert any(e["section"] == "health" for e in bundle3["collection_errors"])
            assert "markdown" in bundle3
        finally:
            f.health = orig_health


# ---------------------------------------------------------------------------- 6. Readiness hierarchy edge cases

def test_readiness_hierarchy_idle_maintenance_setup_healthy():
    """Verify idle, maintenance, setup_required, and healthy readiness states."""
    eng = Engine(clock=lambda: T0)
    root = fake_gx10_root()
    try:
        with Proxy(env=backend_env(eng.port)) as px:
            hdr = owner(px)
            cfg, f = build_fleet(px, backend_port=eng.port, root=root)
            px.svc.health.check(cfg.backends()[0])
            nid = cfg.nodes()[0]["id"]

            # 1) Live backend with model -> healthy
            st, s1 = get(px, "/v1/fleet/summary", headers=hdr)
            assert st == 200
            assert s1["readiness"] in ("healthy", "setup_required"), s1

            # 2) Running deployment on a drained Spark -> maintenance
            st, dep = send(px, "POST", "/v1/fleet/deployments", {
                "name": "StoppedModel",
                "model": "TandemLLM",
                "api_id": "TandemLLM",
                "type": "single",
                "members": [nid],
                "pack": "pack-4.0",
                "ctx": 131072,
            }, headers=hdr)
            assert st in (200, 201), dep
            st, dplan = get(px, f"/v1/fleet/nodes/{nid}/actions/drain", headers=hdr)
            dbody = {"confirm": dplan["confirm"]} if dplan.get("confirm") else {}
            st, _ = send(px, "POST", f"/v1/fleet/nodes/{nid}/actions/drain",
                         dbody, headers=hdr)
            assert st == 200
            st, s_maint = get(px, "/v1/fleet/summary", headers=hdr)
            assert st == 200
            assert s_maint["readiness"] == "maintenance", s_maint

            # 3) Deployment intentionally stopped & undrained & engine stopped -> idle
            st, _ = send(px, "POST", f"/v1/fleet/nodes/{nid}/actions/undrain", {}, headers=hdr)
            assert st == 200
            rec = cfg.deployment(dep["id"])
            rec["state"] = "stopped"
            cfg.put_deployment(rec, who="operator")
            eng.close()
            px.svc.health.check(cfg.backends()[0])
            st, s_idle = get(px, "/v1/fleet/summary", headers=hdr)
            assert st == 200
            assert s_idle["readiness"] == "idle", s_idle

            # 4) series_current() accurately reads live 2s bucket mean for tps and p50 hist for ttft
            from proxy import fleetstore
            r_tps = fleetstore.Ring()
            r_tps.add(T0 - 0.5, 40.0)
            r_tps.add(T0 - 0.2, 60.0)
            r_ttft = fleetstore.Ring(hist=True)
            r_ttft.add(T0 - 0.5, 120.0)
            f.rings[("backend", "engine", "tps")] = r_tps
            f.rings[("backend", "engine", "ttft")] = r_ttft
            cur_tps, _ = fleetstate.series_current(f, "tps", [("backend", "engine", "tps")], T0)
            cur_ttft, _ = fleetstate.series_current(f, "ttft", [("backend", "engine", "ttft")], T0)
            assert cur_tps["state"] == "fresh" and abs(cur_tps["value"] - 50.0) < 0.01, cur_tps
            assert cur_ttft["state"] == "fresh" and cur_ttft["value"] is not None, cur_ttft
    finally:
        eng.close()


if __name__ == "__main__":
    run(globals())
