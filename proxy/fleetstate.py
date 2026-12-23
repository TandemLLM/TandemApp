"""Shared operational assessment, metric freshness, locality guard, and fleet summary.

Single source of truth consumed by Fleet, Deployments, Health, Diagnostics, and the Dashboard's
top bar (`/v1/fleet/summary`). Ensures every surface agrees on:
  - What is broken vs intentionally drained vs intentionally stopped
  - Whether a metric sample is fresh or historical (never showing a 6h-old rate as live)
  - Whether a host address is this controller's own machine (preventing duplicate SSH self-pairing)
  - Whether a node's LAN address change is valid (rejecting transient 0.0.0.0 / loopback flaps)
"""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import math
import socket
import urllib.parse

from proxy import nodesource

CONTRACT = "1.0"
LIVE_FRESH_S = 15.0        # live decode/request sample expires after 15 s when watched
IDLE_FRESH_S = 45.0        # unwatched sampler cadence (30 s + buffer)


# ====================================================================== address validation
def is_usable_lan_address(addr: str | None) -> bool:
    """True when `addr` is a non-empty, non-unspecified, non-loopback address suitable for a LAN
    node's persisted address."""
    if not isinstance(addr, str):
        return False
    s = addr.strip().strip("[]")
    if not s:
        return False
    try:
        ip = ipaddress.ip_address(s)
    except ValueError:
        return s.lower() not in ("localhost", "localhost.localdomain")
    if ip.is_unspecified or ip.is_loopback or ip.is_multicast:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        m = ip.ipv4_mapped
        if m.is_unspecified or m.is_loopback or m.is_multicast:
            return False
    return True


def is_valid_host_address(addr: str | None) -> bool:
    """True when `addr` is not empty and not an unspecified wildcard (0.0.0.0 / ::)."""
    if not isinstance(addr, str) or not addr.strip():
        return False
    s = addr.strip().strip("[]")
    try:
        ip = ipaddress.ip_address(s)
        if ip.is_unspecified:
            return False
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            if ip.ipv4_mapped.is_unspecified:
                return False
        return True
    except ValueError:
        return True


# ====================================================================== self-enrollment locality
@dataclass(frozen=True)
class EnrollmentDecision:
    classification: str    # local_machine | existing_engine_host | existing_agent_node | distinct_host | invalid_address
    existing_node: str | None
    existing_alias: str | None
    reason: str
    allowed: bool


def _local_addresses(fleet) -> set[str]:
    """Known IP addresses of this controller's machine."""
    out: set[str] = {"127.0.0.1", "::1"}
    try:
        addr = fleet.local.address()
        if addr:
            out.add(addr.strip().lower())
    except Exception:                                                # noqa: BLE001
        pass
    lid = getattr(fleet, "_local_id", None)
    if lid:
        row = fleet.cfg.node(lid)
        if row and row.get("address"):
            out.add(row["address"].strip().lower())
    try:
        hn = socket.gethostname()
        for ai in socket.getaddrinfo(hn, None):
            out.add(ai[4][0].strip().lower())
    except OSError:
        pass
    return out


def _is_loopback_or_local_ip(s: str, local_ips: set[str]) -> bool:
    low = s.strip().strip("[]").lower()
    if low in local_ips:
        return True
    if low == "localhost" or low.endswith(".localhost"):
        return True
    try:
        hn = socket.gethostname().lower()
        if low in (hn, hn.split(".")[0]):
            return True
    except Exception:                                                # noqa: BLE001
        pass
    try:
        ip = ipaddress.ip_address(low)
        if ip.is_unspecified:
            return False
        if ip.is_loopback:
            return True
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            if ip.ipv4_mapped.is_unspecified:
                return False
            if ip.ipv4_mapped.is_loopback or str(ip.ipv4_mapped) in local_ips:
                return True
        return False
    except ValueError:
        return False


def classify_enrollment(fleet, address: str | None, *, port: int = 22,
                        allow_loopback: bool = False) -> EnrollmentDecision:
    """Classify a candidate SSH / engine-host onboarding target before making any changes."""
    if not is_valid_host_address(address):
        return EnrollmentDecision("invalid_address", None, None,
                                  "an unspecified or empty address cannot be paired", False)
    s = (address or "").strip().strip("[]")
    fleet.ensure_local()
    lid = getattr(fleet, "_local_id", None)
    local_row = fleet.cfg.node(lid) if lid else None
    if not allow_loopback:
        local_ips = _local_addresses(fleet)
        is_local = _is_loopback_or_local_ip(s, local_ips)
        if not is_local:
            # Bounded synchronous DNS check for hostnames pointing locally
            try:
                resolved = {ai[4][0].strip().lower() for ai in socket.getaddrinfo(s, None)}
                if any(_is_loopback_or_local_ip(ip, local_ips) for ip in resolved):
                    is_local = True
            except OSError:
                pass
        if is_local and local_row is not None:
            return EnrollmentDecision(
                "local_machine", local_row["id"], local_row["alias"],
                f"{local_row['alias']} is already registered as this controller's local Spark",
                False)
    for n in fleet.cfg.nodes():
        if n["id"] == lid:
            continue
        t = n.get("trust") or {}
        if (n.get("transport") == "ssh" or t.get("kind") == "ssh") and \
                (t.get("host") == s or n.get("address") == s) and \
                int(t.get("port", 22)) == int(port):
            return EnrollmentDecision("existing_engine_host", n["id"], n["alias"],
                                      f"{n['alias']} is already paired at {s}:{port}", True)
        if n.get("address") == s and n.get("transport") in ("lan", "tunnel") and \
                t.get("kind") == "mtls":
            return EnrollmentDecision("existing_agent_node", n["id"], n["alias"],
                                      f"{n['alias']} is already paired via TandemNode at {s}", True)
    return EnrollmentDecision("distinct_host", None, None, "distinct host", True)


def duplicate_local_nodes(fleet) -> list[dict]:
    """Return existing SSH/remote node rows that appear to point to the controller's own machine."""
    lid = getattr(fleet, "_local_id", None)
    if not lid:
        return []
    local_ips = _local_addresses(fleet)
    dups = []
    for n in fleet.cfg.nodes():
        if n["id"] == lid or n.get("endpoint") == "local":
            continue
        t = n.get("trust") or {}
        if n.get("transport") != "ssh" and t.get("kind") != "ssh":
            continue
        addr = (t.get("host") or n.get("address") or "").strip().strip("[]")
        if addr and is_valid_host_address(addr) and _is_loopback_or_local_ip(addr, local_ips):
            dups.append(n)
    return dups


# ====================================================================== operational node view
def _port_of(url: str) -> int | None:
    try:
        u = urllib.parse.urlsplit(url)
        return u.port or (443 if u.scheme == "https" else 80)
    except ValueError:
        return None


def _host_of(url: str) -> str | None:
    try:
        return urllib.parse.urlsplit(url).hostname
    except ValueError:
        return None


def node_operational(fleet, row: dict, src, drain: dict | None) -> tuple[dict, dict, str]:
    """Build `(operational, capabilities, inventory_source)` for one node row."""
    is_local = row.get("endpoint") == "local"
    is_ssh = row.get("transport") == "ssh" or (row.get("trust") or {}).get("kind") == "ssh"
    is_agent = isinstance(src, nodesource.AgentNode)
    is_proc = isinstance(src, nodesource.LocalNode)

    location = "controller" if is_local else "remote"
    if is_agent:
        telem_via, telem_state = "agent", "unavailable" if src.status()[0] == "off" else "available"
        inv_src = "agent"
    elif is_proc:
        telem_via, telem_state = "process", "available"
        inv_src = "process"
    else:
        telem_via, telem_state = "none", "unavailable"
        inv_src = "none"

    if is_agent:
        agent_state = "available" if src.status()[0] != "off" else "unreachable"
        ep = getattr(src, "endpoint", "") or ""
        agent_info = {"state": agent_state, "address": _host_of(ep), "port": _port_of(ep)}
    elif is_local:
        reason = fleet.local_agent_reason()
        ep = getattr(fleet.agent, "endpoint", "") if fleet.agent is not None else ""
        agent_info = {
            "state": "disabled" if reason == "agent_disabled" else reason.replace("agent_", "")
                     if reason.startswith("agent_") else "unreachable",
            "address": _host_of(ep) if ep else None,
            "port": _port_of(ep) if ep else None,
            "reason": reason,
        }
    elif is_ssh:
        agent_info = {"state": "not_applicable", "address": None, "port": None}
    else:
        agent_info = {"state": "unreachable", "address": row.get("address") or None, "port": None}

    maint = {"state": "active", "inflight": 0}
    if drain is not None:
        maint = {"state": drain["state"], "inflight": int(drain.get("inflight") or 0)}

    # Engine HTTP & control status per backend on this node
    backends = []
    if hasattr(src, "engines"):
        for p in src.engines():
            b = fleet.cfg.backend(p.id)
            if b is not None:
                backends.append(b)
    elif is_ssh:
        # Find configured tandemllm backends targeting this SSH host
        addr = row.get("address") or (row.get("trust") or {}).get("host")
        for b in fleet.cfg.backends():
            if b.get("enabled") and b.get("kind") == "tandemllm":
                if fleet.cfg.engine_host_for(b["url"]) == row["id"] or _host_of(b["url"]) == addr:
                    backends.append(b)

    resolver = fleet.control()
    engines_out = []
    any_engine_up = None if not backends else False
    for b in backends:
        h = fleet.svc.health.view(b["id"])
        hst = h.get("state") or "unknown"
        if hst == "up":
            any_engine_up = True
        res = resolver.resolve_engine(row, src, backend=b)
        reason = None
        if hst == "down":
            reason = "local_engine_unreachable" if is_local else "engine_down"
        elif res.reason:
            reason = res.reason
        engines_out.append({
            "backend": b["id"],
            "address": _host_of(b["url"]),
            "port": _port_of(b["url"]),
            "http": hst,
            "control": res.kind,
            "management": "managed" if res.managed else ("external" if is_agent else "unknown"),
            "setup": "available" if (is_agent and src.status()[0] != "off") or
                     (is_local and hst == "up") else "unavailable",
            "reason": reason,
        })

    dup_of = None
    if is_ssh and any(d["id"] == row["id"] for d in duplicate_local_nodes(fleet)):
        dup_of = getattr(fleet, "_local_id", None)

    caps = resolver.capabilities(row, src, backends=backends, engine_up=any_engine_up)
    resource_type = "ssh_engine_host" if is_ssh else ("local_spark" if is_local else "spark")

    operational = {
        "location": location,
        "resource_type": resource_type,
        "telemetry": {"via": telem_via, "state": telem_state},
        "agent": agent_info,
        "maintenance": maint,
        "engines": engines_out,
        "duplicate_of": dup_of,
    }
    return operational, caps, inv_src


# ====================================================================== metric freshness
def series_current(fleet, metric: str, rkeys: list[tuple], now: float, *,
                   node_off: bool = False, engine_down: bool = False,
                   shared_count: int = 1) -> tuple[dict, dict]:
    """Compute `(current, attribution)` for one metrics series without trusting 6h-old tails."""
    engine_metric = metric in ("tps", "req", "ttft")
    backend_id = rkeys[0][1] if (engine_metric and len(rkeys) == 1 and rkeys[0][0] == "backend") else None
    attribution = {
        "scope": "backend" if engine_metric else "node",
        "backend": backend_id,
        "exclusive": shared_count <= 1,
    }
    if node_off:
        return {"value": None, "state": "unavailable", "sampled_at": None,
                "age_s": None, "reason": "node_off"}, attribution
    if engine_metric and engine_down:
        return {"value": None, "state": "unavailable", "sampled_at": None,
                "age_s": None, "reason": "engine_down"}, attribution

    watched = (now - getattr(fleet, "_read_at", 0.0)) < 30.0
    max_age = LIVE_FRESH_S if watched else IDLE_FRESH_S
    latest_t: float | None = None
    vals: list[float] = []
    with fleet._lock:
        for k in rkeys:
            r = fleet.rings.get(k)
            if r is None:
                continue
            # Check the newest 2s slots within max_age (Ring.add indexes at ceil(t / res))
            k_now = math.ceil(now / 2.0)
            slots_back = max(2, int(max_age // 2) + 1)
            found_val = None
            found_t = None
            for step_back in range(0, slots_back + 1):
                slot = r.slot(2, k_now - step_back)
                if slot is not None and slot[1]:
                    st = (k_now - step_back) * 2.0
                    if now - st <= max_age:
                        found_t = st
                        if metric == "ttft":
                            from proxy import fleetstore
                            hist = slot[3] if len(slot) > 3 else None
                            found_val = fleetstore.p50(hist) if isinstance(hist, dict) and hist else None
                        else:
                            found_val = round(float(slot[0]) / float(slot[1]), 3)
                        break
            if found_val is not None and found_t is not None:
                vals.append(found_val)
                latest_t = found_t if latest_t is None else max(latest_t, found_t)

    if not vals or latest_t is None:
        return {"value": None, "state": "stale", "sampled_at": None,
                "age_s": None, "reason": "no_recent_sample"}, attribution

    agg_val = round(sum(vals), 3) if metric in ("tps", "req", "power", "mem", "disk", "lan", "fabric") \
        else round(sum(vals) / len(vals), 3)
    return {
        "value": agg_val,
        "state": "fresh",
        "sampled_at": round(latest_t, 3),
        "age_s": round(max(0.0, now - latest_t), 1),
        "reason": None,
    }, attribution


# ====================================================================== operational summary
def fleet_summary(fleet, now: float) -> dict:
    """Cheap cached operational readiness summary for `GET /v1/fleet/summary`.

    Never executes SSH commands or blocking Health scans; reads current Fleet registry, cached
    backend health, deployments, drain state, and active alerts.
    """
    fleet.ensure_local()
    nodes = fleet.nodes(now)
    deps = fleet.deployments()
    alerts = fleet.watch.alerts()
    dups = {d["id"] for d in duplicate_local_nodes(fleet)}

    real_nodes = [n for n in nodes if n["id"] not in dups]
    expected_deps = [d for d in deps if d.get("state") != "stopped"]
    stopped_deps = [d for d in deps if d.get("state") == "stopped"]
    serving_deps = [d for d in expected_deps if d.get("status") == "serving"]
    degraded_deps = [d for d in expected_deps if d.get("status") == "degraded"]
    starting_deps = [d for d in expected_deps if d.get("status") == "starting"]

    members_total = sum(len(d.get("member_states") or []) for d in expected_deps)
    members_eligible = sum(1 for d in expected_deps for m in (d.get("member_states") or [])
                           if m.get("routable"))
    drained_nodes = [n for n in real_nodes if n.get("drain") is not None]

    # Identify primary blocker & target
    primary_reason: str | None = None
    primary_target: str | None = None
    for n in real_nodes:
        op = n.get("operational") or {}
        for eng in op.get("engines") or []:
            if eng.get("http") == "down":
                primary_reason = eng.get("reason") or "local_engine_unreachable"
                primary_target = f"node:{n['id']}" if op.get("resource_type") != "ssh_engine_host" \
                    else n["id"]
                break
        if primary_reason:
            break
    if primary_reason is None and drained_nodes:
        primary_reason = "node_drained"
        primary_target = f"node:{drained_nodes[0]['id']}"
    if primary_reason is None and dups:
        primary_reason = "duplicate_local_host"
        primary_target = f"node:{fleet._local_id}" if fleet._local_id else None
    if primary_reason is None:
        for n in real_nodes:
            op = n.get("operational") or {}
            ag = (op.get("agent") or {}).get("state")
            if op.get("location") == "controller" and ag in ("unreachable", "unauthorized", "identity_mismatch"):
                primary_reason = (op.get("agent") or {}).get("reason") or "agent_unreachable"
                primary_target = f"node:{n['id']}"
                break

    # 9-level status hierarchy
    enabled_backends = [b for b in fleet.svc.backends_view() if b.get("enabled", True)]
    down_backends = [b for b in enabled_backends if b.get("state") == "down"]
    unknown_backends = [b for b in enabled_backends if b.get("state") in (None, "unknown")]
    has_configured = bool(deps) or any(b.get("enabled") for b in fleet.cfg.backends())
    active_err_alerts = [a for a in alerts if a.get("severity") == "err" and not a.get("acked_at")]
    all_engines_up = all(
        eng.get("http") == "up"
        for n in real_nodes
        for eng in ((n.get("operational") or {}).get("engines") or [])
    ) if any((n.get("operational") or {}).get("engines") for n in real_nodes) else (not down_backends)

    if not has_configured and not real_nodes:
        readiness = "setup_required"
    elif deps and not expected_deps and stopped_deps:
        readiness = "idle"
    elif expected_deps and not serving_deps and not degraded_deps:
        # Distinguish intentional maintenance (all engines up, only drained) vs outage
        if starting_deps:
            readiness = "restarting"
        elif drained_nodes and all_engines_up:
            readiness = "maintenance"
        else:
            readiness = "unavailable"
    elif degraded_deps or active_err_alerts or dups or \
            (expected_deps and len(serving_deps) < len(expected_deps)):
        readiness = "degraded"
    elif not expected_deps:
        # Backends enabled but no deployments yet (e.g. engine down before first model card)
        if down_backends:
            readiness = "unavailable"
            primary_reason = primary_reason or "backend_down"
        elif drained_nodes:
            readiness = "maintenance"
        elif unknown_backends:
            readiness = "unknown"
        elif not has_configured:
            readiness = "setup_required"
        else:
            readiness = "healthy"
    elif drained_nodes or down_backends:
        readiness = "degraded"
    else:
        readiness = "healthy"

    return {
        "contract_version": CONTRACT,
        "controller": "online",
        "readiness": readiness,
        "deployments": {
            "expected": len(expected_deps),
            "serving": len(serving_deps),
            "degraded": len(degraded_deps),
            "stopped": len(stopped_deps),
        },
        "members": {
            "eligible": members_eligible,
            "total": members_total,
            "drained": len(drained_nodes),
        },
        "alerts": {
            "active": len(alerts),
            "unacked_errors": len(active_err_alerts),
        },
        "duplicates": len(dups),
        "primary_reason": primary_reason,
        "primary_target": primary_target,
        "checked_at": round(now, 3),
    }
