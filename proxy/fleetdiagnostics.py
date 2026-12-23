"""Bounded, allowlisted, zero-secret diagnostic bundle & issue-report generator.

POST /v1/fleet/diagnostics {target?, window_s?, include_logs?, include_network_details?}

Never exports secrets (tokens, keys, passwords, cookies, pairing codes, env files, prompt content).
Works even during partial or complete engine outages: any failed subsystem collector is captured in
`collection_errors` rather than failing the export.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import time

from proxy import fleetstate

FORMAT_VERSION = "1.0"
MAX_EVENTS = 60
MAX_LOGS = 80
MAX_WINDOW_S = 86400
DEFAULT_WINDOW_S = 900

_SECRET_RE = re.compile(
    r"(?i)("
    r"-----BEGIN [A-Z0-9 ]+PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]+PRIVATE KEY-----|$)"
    r"|(?:ssh-(?:ed25519|rsa|dss)|ecdsa-sha2-nistp(?:256|384|521)|sk-(?:ssh-ed25519|ecdsa-sha2-nistp256)@openssh\.com)\s+[A-Za-z0-9+/=]{16,}"
    r"|(?:authorization|proxy-authorization)\s*:\s*(?:bearer|basic|token)\s+[^\s,;\"']+"
    r"|bearer\s+[A-Za-z0-9._~+/=-]+"
    r"|basic\s+[A-Za-z0-9+/=]{8,}"
    r"|sk-[A-Za-z0-9_-]{8,}"
    r"|(?:cookie|set-cookie)\s*:\s*[^\r\n]+"
    r"|['\"]?(?:tandem_session|session_id|csrf_token|password|passwd|token|secret|api[_-]?key|authorization)['\"]?\s*[:=]\s*['\"]?[^\s,;\"']+['\"]?"
    r")"
)
_LAN_IP_RE = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|"
    r"172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"
)
_PATH_HOME_RE = re.compile(r"/(?:home|Users)/[^/\s]+")


def _scrub(text: str | None, *, keep_paths: bool = False, keep_ips: bool = True) -> str:
    if not isinstance(text, str):
        return ""
    s = _SECRET_RE.sub("[redacted]", text)
    if not keep_ips:
        s = _LAN_IP_RE.sub("<lan-ip>", s)
    if not keep_paths:
        s = _PATH_HOME_RE.sub("/<home>", s)
    return s[:400]


class _Pseudonymizer:
    """Consistent per-bundle pseudonyms for hostnames/IPs/serials when network details are off."""

    def __init__(self, *, reveal: bool):
        self.reveal = reveal
        self.salt = secrets.token_hex(8)
        self.redactions: dict[str, int] = {}

    def mask(self, kind: str, value: str | None) -> str | None:
        if not value:
            return None
        if self.reveal:
            return value
        self.redactions[kind] = self.redactions.get(kind, 0) + 1
        tag = hashlib.sha256(f"{self.salt}:{kind}:{value}".encode()).hexdigest()[:8]
        return f"<{kind}-{tag}>"


def build_bundle(fleet, body, now: float | None = None) -> dict:
    """Generate a sanitized diagnostic bundle + copyable Markdown summary."""
    now = fleet.clock() if now is None else now
    b = body if isinstance(body, dict) else {}
    target = b.get("target") if isinstance(b.get("target"), str) else None
    try:
        window_s = int(b.get("window_s", DEFAULT_WINDOW_S))
    except (TypeError, ValueError):
        window_s = DEFAULT_WINDOW_S
    window_s = max(60, min(MAX_WINDOW_S, window_s))
    include_logs = bool(b.get("include_logs", False))
    include_net = bool(b.get("include_network_details", False))
    note = _scrub(b.get("note"), keep_ips=include_net) if isinstance(b.get("note"), str) else ""

    pm = _Pseudonymizer(reveal=include_net)
    errors: list[dict] = []

    def safe(section: str, fn, default):
        try:
            return fn()
        except Exception as exc:                                     # noqa: BLE001
            errors.append({"section": section, "error": f"{type(exc).__name__}: {_scrub(str(exc), keep_ips=include_net)}"})
            return default

    summary = safe("summary", lambda: fleetstate.fleet_summary(fleet, now), {"readiness": "unknown"})
    nodes_raw = safe("nodes", lambda: fleet.nodes(now), [])
    deps_raw = safe("deployments", lambda: fleet.deployments(), [])
    health_raw = safe("health", lambda: fleet.health().all(fresh=False), {})
    alerts_raw = safe("alerts", lambda: fleet.watch.alerts(), [])

    # Allowlisted node projection
    targets = []
    for n in nodes_raw:
        if target and target not in (n["id"], f"node:{n['id']}", "all"):
            continue
        op = n.get("operational") or {}
        inv = n.get("inventory") or {}
        targets.append({
            "id": n["id"],
            "alias": pm.mask("host", n.get("alias")),
            "hw": n.get("hw"),
            "dmi": n.get("dmi"),
            "transport": n.get("transport"),
            "owned": n.get("owned"),
            "address": pm.mask("ip", n.get("address")),
            "version": n.get("version"),
            "status": n.get("status"),
            "status_text": _scrub(n.get("status_text"), keep_ips=include_net),
            "drain": n.get("drain"),
            "operational": {
                "location": op.get("location"),
                "resource_type": op.get("resource_type"),
                "telemetry": op.get("telemetry"),
                "agent": {
                    "state": (op.get("agent") or {}).get("state"),
                    "port": (op.get("agent") or {}).get("port"),
                    "reason": (op.get("agent") or {}).get("reason"),
                },
                "maintenance": op.get("maintenance"),
                "duplicate_of": op.get("duplicate_of"),
                "engines": [
                    {
                        "backend": e.get("backend"),
                        "port": e.get("port"),
                        "http": e.get("http"),
                        "control": e.get("control"),
                        "management": e.get("management"),
                        "setup": e.get("setup"),
                        "reason": e.get("reason"),
                    }
                    for e in (op.get("engines") or [])
                ],
            },
            "capabilities": n.get("capabilities") or {},
            "inventory": {
                "source": n.get("inventory_source"),
                "os": inv.get("os"),
                "kernel": inv.get("kernel"),
                "driver": inv.get("driver"),
                "cuda": inv.get("cuda"),
                "cx7": inv.get("cx7"),
                "serial": pm.mask("serial", inv.get("serial")),
            },
        })

    # Allowlisted deployment projection
    deployments = []
    for d in deps_raw:
        job = d.get("job")
        deployments.append({
            "id": d.get("id"),
            "name": d.get("name"),
            "type": d.get("type"),
            "record": d.get("record"),
            "state": d.get("state"),
            "status": d.get("status"),
            "status_text": _scrub(d.get("status_text"), keep_ips=include_net),
            "managed": d.get("managed"),
            "members": [
                {
                    "node": m.get("node"),
                    "state": m.get("state"),
                    "routable": m.get("routable"),
                    "managed": m.get("managed"),
                    "text": _scrub(m.get("text"), keep_ips=include_net),
                }
                for m in (d.get("member_states") or [])
            ],
            "last_job": None if not job else {
                "action": job.get("action"),
                "state": job.get("state"),
                "started_at": job.get("started_at"),
                "ended_at": job.get("ended_at"),
                "error": _scrub((job.get("error") or {}).get("message"), keep_ips=include_net),
            },
        })

    # Collect Health findings across controller + nodes + engines
    findings = []
    if isinstance(health_raw, dict):
        all_t = []
        if isinstance(health_raw.get("controller"), dict):
            all_t.append(health_raw["controller"])
        for grp in ("nodes", "engines"):
            for item in health_raw.get(grp) or []:
                if isinstance(item, dict):
                    all_t.append(item)
        for t in all_t:
            for f in t.get("findings") or []:
                findings.append({
                    "target": t.get("id"),
                    "code": f.get("code"),
                    "severity": f.get("severity"),
                    "sentence": _scrub(f.get("sentence"), keep_ips=include_net),
                    "fix": _scrub(f.get("fix"), keep_ips=include_net),
                    "caused_by": f.get("caused_by") or [],
                    "blocks": f.get("blocks") or [],
                })

    # Recent events within window
    since = now - window_s
    events_raw = safe("events", lambda: fleet.store.events(since=since, limit=MAX_EVENTS), [])
    recent_events = [
        {
            "t": e.get("t"),
            "type": e.get("type"),
            "node": e.get("node"),
            "text": _scrub(e.get("text"), keep_ips=include_net),
            "detail": _scrub(e.get("detail"), keep_ips=include_net),
        }
        for e in events_raw
    ]

    # Optional scrubbed logs
    logs_out = []
    if include_logs:
        raw_logs = safe("logs", lambda: fleet.logs({"limit": str(MAX_LOGS)}).get("lines") or [], [])
        logs_out = [
            {
                "t": x.get("t"),
                "node": x.get("node"),
                "level": x.get("level"),
                "source": x.get("source"),
                "msg": _scrub(x.get("msg"), keep_ips=include_net),
            }
            for x in raw_logs[-MAX_LOGS:]
        ]

    incident_id = f"diag-{int(now)}-{secrets.token_hex(3)}"
    versions = {
        "controller": getattr(fleet.svc, "engine_version", None) or fleet.local.version() or "unknown",
    }

    bundle = {
        "format_version": FORMAT_VERSION,
        "generated_at": round(now, 3),
        "incident_id": incident_id,
        "versions": versions,
        "summary": summary,
        "targets": targets,
        "deployments": deployments,
        "findings": findings,
        "alerts": [
            {"id": a.get("id"), "rule": a.get("rule"), "severity": a.get("severity"),
             "title": _scrub(a.get("title"), keep_ips=include_net), "acked": bool(a.get("acked_at"))}
            for a in alerts_raw
        ],
        "recent_events": recent_events,
        "logs": logs_out,
        "collection_errors": errors,
        "redactions": pm.redactions,
        "user_note": note,
    }
    bundle["markdown"] = render_markdown(bundle)
    return bundle


def render_markdown(bundle: dict) -> str:
    """Render a compact, paste-ready Markdown issue summary."""
    s = bundle.get("summary") or {}
    lines = [
        f"## TandemApp Diagnostic Report (`{bundle['incident_id']}`)",
        "",
        f"- **Version:** `{bundle['versions'].get('controller', 'unknown')}`",
        f"- **Readiness:** `{s.get('readiness', 'unknown')}`"
        f" (primary: `{s.get('primary_reason') or 'none'}`)",
        f"- **Deployments:** `{(s.get('deployments') or {}).get('serving', 0)}`"
        f" / `{(s.get('deployments') or {}).get('expected', 0)}` serving",
        f"- **Active Alerts:** `{(s.get('alerts') or {}).get('active', 0)}`",
    ]
    if bundle.get("user_note"):
        lines += ["", f"**User Note:** {bundle['user_note']}"]
    if bundle.get("findings"):
        lines += ["", "### Health Findings"]
        for f in bundle["findings"][:15]:
            lines.append(f"- **[{f['severity']}]** `{f['code']}` ({f['target']}): {f['sentence']}")
    if bundle.get("targets"):
        lines += ["", "### Nodes"]
        for t in bundle["targets"]:
            op = t.get("operational") or {}
            lines.append(
                f"- `{t['id']}` ({t.get('hw')}, {op.get('resource_type')}): "
                f"status=`{t.get('status')}`, agent=`{(op.get('agent') or {}).get('state')}`, "
                f"maintenance=`{(op.get('maintenance') or {}).get('state')}`"
            )
    if bundle.get("collection_errors"):
        lines += ["", "### Collection Warnings"]
        for ce in bundle["collection_errors"]:
            lines.append(f"- `{ce['section']}`: {ce['error']}")
    return "\n".join(lines) + "\n"
