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


# ---------------------------------------------------------------------------- 7. Duplicate managed + derived suppression

def test_no_duplicate_derived_card_on_model_id_alias_or_same_port():
    """A single running TandemLLM engine whose /v1/models id differs from tandem.model (e.g.
    stale QSE_MODEL_ID in serve.env), or is referenced by a second local backend on the same port,
    must produce ONE managed card and ONE /v1/models entry — never a duplicate derived ghost card."""
    import http.server
    import threading

    model_card = {
        "object": "list",
        "data": [{
            "id": "qwen3.8-27b-tandem",
            "object": "model",
            "owned_by": "tandemllm",
            "context_length": 1048576,
            "tandem": {
                "kind": "engine",
                "model": "nemochonk-nano-95b-a7b",
                "label": "NemoChonk-Nano-95B-A7B",
                "pack": "nemochonk-exl3-h2-mxfp4",
                "context_length": 1048576,
                "loaded": True,
            },
        }],
    }

    class AliasEngineHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path.startswith("/v1/models"):
                raw = json.dumps(model_card).encode()
            elif self.path.startswith("/health"):
                raw = b'{"status":"ok","engine_api":"1.9"}'
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), AliasEngineHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    root = fake_gx10_root()
    try:
        with Proxy(env=backend_env(port)) as px:
            hdr = owner(px)
            cfg, f = build_fleet(px, backend_port=port, root=root)
            px.svc.health.check(cfg.backends()[0])
            px.sync()
            nid = cfg.nodes()[0]["id"]

            # Create managed deployment record under canonical model name (nemochonk-nano-95b-a7b)
            # while the engine advertises /v1/models id = qwen3.8-27b-tandem.
            st, dep = send(px, "POST", "/v1/fleet/deployments", {
                "id": "nemochonk-nano-95b-a7b",
                "name": "NemoChonk-Nano-95B-A7B",
                "model": "nemochonk-nano-95b-a7b",
                "api_id": "nemochonk-nano-95b-a7b",
                "type": "single",
                "members": [{"node": nid, "backend": "engine", "model": "nemochonk-nano-95b-a7b"}],
                "pack": "nemochonk-exl3-h2-mxfp4",
                "ctx": 1048576,
            }, headers=hdr)
            assert st in (200, 201), dep
            f.deps._ctx = None

            # 1) Exactly 1 card (managed), no ghost derived card for qwen3.8-27b-tandem
            st, deps = get(px, "/v1/fleet/deployments", headers=hdr)
            assert st == 200, deps
            assert len(deps["deployments"]) == 1, deps["deployments"]
            assert deps["deployments"][0]["record"] is True
            assert deps["deployments"][0]["id"] == "nemochonk-nano-95b-a7b"

            # 2) /v1/models lists only the deployment once, not the stale alias
            st, _, raw = px.get("/v1/models", hdr)
            assert st == 200
            mids = [m["id"] for m in json.loads(raw)["data"]]
            assert mids == ["nemochonk-nano-95b-a7b"], mids

            # 3) Adding a duplicate local backend row pointing to the same port still yields 1 card
            cfg.create_backend({
                "id": "engine-dup",
                "kind": "tandemllm",
                "url": f"http://localhost:{port}/v1",
                "enabled": True,
            })
            px.svc.health.check(cfg.backend("engine-dup"))
            px.sync()
            f.deps._ctx = None
            st, deps2 = get(px, "/v1/fleet/deployments", headers=hdr)
            assert st == 200, deps2
            assert len(deps2["deployments"]) == 1, deps2["deployments"]
            st, _, raw2 = px.get("/v1/models", hdr)
            assert st == 200 and [m["id"] for m in json.loads(raw2)["data"]] == [
                "nemochonk-nano-95b-a7b"], raw2

            # 4) locate() maps the upstream alias id back to the covering deployment
            loc = f.deps.locate("engine", "qwen3.8-27b-tandem")
            assert loc is not None and loc[2] == "nemochonk-nano-95b-a7b", loc

            # 5) A stopped deployment for a DIFFERENT model must NOT hide the currently serving
            # model in /v1/fleet/deployments or /v1/models (single_tandem applies to active records)
            cfg.delete_backend("engine-dup", who="operator")
            px.sync()
            cfg.delete_deployment("nemochonk-nano-95b-a7b", who="operator")
            cfg.put_deployment({
                "id": "old-stopped-model",
                "name": "Old Stopped Model",
                "model": "other-model-old",
                "pack": "",
                "type": "single",
                "members": [{"node": nid, "backend": "engine", "engine": None,
                             "model": "other-model-old"}],
                "stages": [],
                "options": {"api_id": "other-model-old", "ctx": 4096},
                "state": "stopped",
            }, who="operator")
            f.deps._ctx = None
            st, deps3 = get(px, "/v1/fleet/deployments", headers=hdr)
            assert st == 200, deps3
            derived_ids = [d["id"] for d in deps3["deployments"] if not d["record"]]
            assert derived_ids == ["qwen3.8-27b-tandem"], deps3["deployments"]
            st, _, raw3 = px.get("/v1/models", hdr)
            assert st == 200 and "qwen3.8-27b-tandem" in [m["id"] for m in json.loads(raw3)["data"]], raw3

            # 6) Malformed port in a backend URL must not crash _backend_port or deployments
            cfg.create_backend({
                "id": "bad-port",
                "kind": "generic",
                "url": "http://127.0.0.1:99999/v1",
                "enabled": True,
            })
            assert f.deps._backend_port("bad-port") is None
            st, deps4 = get(px, "/v1/fleet/deployments", headers=hdr)
            assert st == 200, deps4
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------- 8. Performance -> Live engine bridge

def test_merge_prometheus_unit():
    """Engine families replace proxy duplicates while proxy-only families stay intact."""
    from proxy import dashboard_engine

    eng = (
        "# HELP qse_time_to_first_token_seconds TTFT\n"
        "# TYPE qse_time_to_first_token_seconds histogram\n"
        'qse_time_to_first_token_seconds_bucket{le="0.5"} 10\n'
        'qse_time_to_first_token_seconds_bucket{le="+Inf"} 10\n'
        "qse_time_to_first_token_seconds_sum 2.5\n"
        "qse_time_to_first_token_seconds_count 10\n"
        "# HELP qse_spec_accept_per_block Tokens accepted per block\n"
        "# TYPE qse_spec_accept_per_block histogram\n"
        'qse_spec_accept_per_block_bucket{le="4.0"} 8\n'
        'qse_spec_accept_per_block_bucket{le="+Inf"} 10\n'
        "qse_spec_accept_per_block_sum 38.5\n"
        "qse_spec_accept_per_block_count 10\n"
        "# TYPE qse_spec_decode_num_draft_tokens_total counter\n"
        "qse_spec_decode_num_draft_tokens_total 500\n"
        "# TYPE qse_spec_decode_num_accepted_tokens_total counter\n"
        "qse_spec_decode_num_accepted_tokens_total 385\n"
        "#\tTYPE\tfoo\tgauge\n"
        "foo 1\r\n"
    )
    proxy = (
        "# HELP qse_time_to_first_token_seconds Proxy TTFT\n"
        "# TYPE qse_time_to_first_token_seconds histogram\n"
        'qse_time_to_first_token_seconds_bucket{le="0.5"} 1\n'
        'qse_time_to_first_token_seconds_bucket{le="+Inf"} 1\n'
        "qse_time_to_first_token_seconds_sum 0.4\n"
        "qse_time_to_first_token_seconds_count 1\n"
        "# HELP foo_count Unrelated proxy counter whose name ends with _count\n"
        "# TYPE foo_count counter\n"
        "foo_count 42\n"
        "# HELP qse_backend_requests_total Proxy backend requests\n"
        "# TYPE qse_backend_requests_total counter\n"
        'qse_backend_requests_total{backend="vllm",note="a}b"} 7\n'
    )
    merged = dashboard_engine.merge_prometheus(eng, proxy)
    assert merged.count("# TYPE qse_time_to_first_token_seconds histogram") == 1, merged
    assert "qse_time_to_first_token_seconds_count 10" in merged
    assert "qse_time_to_first_token_seconds_count 1\n" not in merged
    assert "qse_spec_accept_per_block_sum 38.5" in merged
    assert "qse_spec_decode_num_accepted_tokens_total 385" in merged
    assert "foo_count 42" in merged, merged
    assert "\r\nfoo_count" not in merged, repr(merged)
    assert 'qse_backend_requests_total{backend="vllm",note="a}b"} 7' in merged


def test_dashboard_live_and_metrics_bridge_local_tandemllm_engine():
    """/v1/dashboard/live (snapshot + SSE) and /v1/dashboard/metrics bridge the local TandemLLM
    engine so Performance -> Live shows real decode, prefill, active requests, and speculation
    metrics even for direct-to-engine traffic, while /metrics stays proxy-only and engine
    outages degrade cleanly to proxy fallback."""
    import http.client
    import http.server
    import threading
    from proxy import dashboard_engine

    live_payload = {
        "contract_version": "1.1",
        "generated_at": "2026-12-23T14:00:00Z",
        "interval_s": 1.0,
        "seq": 42,
        "engine": {"model": "nemochonk-nano-95b-a7b", "version": "0.21.0", "draining": False},
        "now": {"decode_tps": 76.4, "prefill_tps": 1850.0, "prefilling": False,
                "last_prefill_ms_ago": 900.0},
        "counts": {"in_flight": 1, "queued": 0, "prefilling": 0, "decoding": 1,
                   "completed_1m": 14, "served": 2274, "errors": 0, "refused": 0},
        "requests": [{"request_id": "req-live-1", "phase": "decode", "tokens": 120,
                      "decode_tps": 76.4, "tokens_per_block": 3.85}],
        "recent": [],
        "sample": {"t": T0, "tokens": 50000, "running": 1, "waiting": 0},
    }
    eng_metrics = (
        "# HELP qse_time_to_first_token_seconds TTFT\n"
        "# TYPE qse_time_to_first_token_seconds histogram\n"
        'qse_time_to_first_token_seconds_bucket{le="0.25"} 4\n'
        'qse_time_to_first_token_seconds_bucket{le="+Inf"} 4\n'
        "qse_time_to_first_token_seconds_sum 0.6\n"
        "qse_time_to_first_token_seconds_count 4\n"
        "# HELP qse_spec_accept_per_block Tokens accepted per block\n"
        "# TYPE qse_spec_accept_per_block histogram\n"
        'qse_spec_accept_per_block_bucket{le="4.0"} 10\n'
        'qse_spec_accept_per_block_bucket{le="+Inf"} 10\n'
        "qse_spec_accept_per_block_sum 38.5\n"
        "qse_spec_accept_per_block_count 10\n"
        "# TYPE qse_spec_decode_num_draft_tokens_total counter\n"
        "qse_spec_decode_num_draft_tokens_total 400\n"
        "# TYPE qse_spec_decode_num_accepted_tokens_total counter\n"
        "qse_spec_decode_num_accepted_tokens_total 310\n"
    ).encode()

    live_mode = {"sse": "ok"}

    class LiveEngineHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path.startswith("/health"):
                raw = b'{"status":"ok","engine_api":"1.9"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            elif self.path.startswith("/v1/models"):
                raw = json.dumps({"object": "list", "data": [{"id": "nemochonk-nano-95b-a7b"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            elif self.path == "/metrics":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                self.send_header("Content-Length", str(len(eng_metrics)))
                self.end_headers()
                self.wfile.write(eng_metrics)
            elif self.path == "/v1/dashboard/live?follow=0":
                raw = json.dumps(live_payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            elif self.path.startswith("/v1/dashboard/live"):
                if live_mode["sse"] == "429":
                    body = b'{"error":{"type":"too_many","message":"at most 4 streams"}}'
                    self.send_response(429)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                frame = f"event: live\ndata: {json.dumps(live_payload)}\n\n".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(frame)
                self.wfile.flush()
            else:
                self.send_response(404)
                self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), LiveEngineHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    root = fake_gx10_root()
    dashboard_engine.clear_cache()
    try:
        with Proxy(env=backend_env(port)) as px:
            hdr = owner(px)
            cfg, _f = build_fleet(px, backend_port=port, root=root)
            px.svc.health.check(cfg.backends()[0])

            # 1) /v1/dashboard/live?follow=0 returns real engine live state
            st, snap = get(px, "/v1/dashboard/live?follow=0", headers=hdr)
            assert st == 200, snap
            assert snap["counts"]["served"] == 2274 and snap["counts"]["in_flight"] == 1, snap
            assert snap["now"]["decode_tps"] == 76.4 and snap["now"]["prefill_tps"] == 1850.0, snap

            # 2) /v1/dashboard/live?follow=1 streams engine SSE frames
            conn = http.client.HTTPConnection("127.0.0.1", px.port, timeout=5.0)
            try:
                conn.request("GET", "/v1/dashboard/live?follow=1", headers=hdr)
                resp = conn.getresponse()
                assert resp.status == 200
                assert "text/event-stream" in (resp.getheader("Content-Type") or "").lower()
                sse_body = resp.read().decode("utf-8", "replace")
                assert "event: live" in sse_body and '"decode_tps": 76.4' in sse_body, sse_body
            finally:
                conn.close()

            # 3) /v1/dashboard/metrics merges engine speculation + TTFT families cleanly
            st, _, raw = px.get("/v1/dashboard/metrics", hdr)
            assert st == 200
            dm = raw.decode("utf-8", "replace")
            assert "qse_spec_accept_per_block_sum 38.5" in dm, dm
            assert "qse_spec_decode_num_draft_tokens_total 400" in dm, dm
            assert "qse_spec_decode_num_accepted_tokens_total 310" in dm, dm
            assert dm.count("# TYPE qse_time_to_first_token_seconds histogram") == 1, dm

            # 4) /metrics stays proxy-only (no engine speculation families injected)
            st, _, raw_p = px.get("/metrics", hdr)
            assert st == 200
            pm = raw_p.decode("utf-8", "replace")
            assert "qse_spec_accept_per_block" not in pm, pm

            # 4b) Engine 429 on SSE stream propagates 429 instead of silently falling back to zeros
            live_mode["sse"] = "429"
            conn429 = http.client.HTTPConnection("127.0.0.1", px.port, timeout=5.0)
            try:
                conn429.request("GET", "/v1/dashboard/live?follow=1", headers=hdr)
                resp429 = conn429.getresponse()
                assert resp429.status == 429, resp429.status
                resp429.read()
            finally:
                conn429.close()
            live_mode["sse"] = "ok"

            # 4c) Multi-Spark remote controller (0 local engines, >1 remote tandemllm) selects None
            class _RemoteCfg:
                default_backend = None
                @staticmethod
                def backends():
                    return [
                        {"id": "spark-a", "kind": "tandemllm", "cloud": False,
                         "url": "http://198.51.100.10:8000/v1", "enabled": True},
                        {"id": "spark-b", "kind": "tandemllm", "cloud": False,
                         "url": "http://198.51.100.11:8000/v1", "enabled": True},
                    ]
            class _RemoteSvc:
                cfg = _RemoteCfg()
                health = px.svc.health
            assert dashboard_engine.select_backend(_RemoteSvc(), None) is None

            # 5) When the engine stops, /v1/dashboard/live and /v1/dashboard/metrics fall back cleanly
            srv.shutdown()
            srv.server_close()
            dashboard_engine.clear_cache()
            st, fb_snap = get(px, "/v1/dashboard/live?follow=0", headers=hdr)
            assert st == 200 and fb_snap["counts"]["served"] == 0, fb_snap
            st, _, fb_m = px.get("/v1/dashboard/metrics", hdr)
            assert st == 200 and b"qse_spec_accept_per_block" not in fb_m
    finally:
        dashboard_engine.clear_cache()
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass


if __name__ == "__main__":
    run(globals())
