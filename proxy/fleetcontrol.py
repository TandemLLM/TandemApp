"""Shared engine control resolution & capability calculation for TandemApp's Fleet.

Provides FULL CONTROL over local, agent-managed, and SSH-paired engines from one place:
  1. Verified TandemNode AgentNode (when answering, identity-matched, and managing the engine)
  2. Verified LocalControl (`bin/tandem remote` on the controller's own machine)
  3. Verified SshControl (paired SSH engine host)
  4. Read-only fallback with concrete installation-aware recovery commands

No browser input ever supplies a path or shell command: local engine directories come only from
server-side configuration (`TANDEM_ENGINE_DIR`, `fleet.local_engine_dir`, or verified standard
installations checked for `bin/tandem`).
"""

from __future__ import annotations

from dataclasses import dataclass
import os
import shlex
import shutil
import threading
import time
from urllib.parse import urlsplit

from proxy import enginectl, nodesource

DEFAULT_ENGINE_DIRS = (
    "/opt/tandem",
    "/opt/tandemllm",
    "/usr/local/lib/tandem",
)
CONTROL_CACHE_S = 10.0


def _port_of(url: str) -> int | None:
    try:
        u = urlsplit(url)
        return u.port or (443 if u.scheme == "https" else 80)
    except ValueError:
        return None


def discover_local_engine_dir(env: dict | None = None, *,
                              explicit: str | None = None,
                              extra_dirs: tuple[str, ...] = ()) -> str | None:
    """Return a verified local engine directory containing `bin/tandem`, or None."""
    env = os.environ if env is None else env
    candidates: list[str] = []
    for raw in (explicit, env.get("TANDEM_ENGINE_DIR"), env.get("QSE_ENGINE_DIR")):
        if isinstance(raw, str) and raw.strip():
            candidates.append(os.path.expanduser(raw.strip()))
    home = os.path.expanduser("~")
    candidates.extend([
        os.path.join(home, ".tandemllm", "engine"),
        os.path.join(home, "tandem-engine", "current"),
        os.path.join(home, "tandem-engine"),
        os.path.join(home, "tandem"),
        os.path.join(home, "TandemLLM"),
        *DEFAULT_ENGINE_DIRS,
        *extra_dirs,
    ])
    seen: set[str] = set()
    for path in candidates:
        if not path:
            continue
        norm = os.path.normpath(os.path.abspath(path))
        if norm in seen:
            continue
        seen.add(norm)
        tandem_bin = os.path.join(norm, "bin", "tandem")
        if os.path.isfile(tandem_bin) and os.access(tandem_bin, os.R_OK):
            return norm
    return None


@dataclass(frozen=True)
class ControlResolution:
    """Resolved engine control capability for a node/backend."""
    kind: str                          # "agent" | "local" | "ssh" | "none"
    managed: bool
    engine_id: str | None = None
    engine_dir: str | None = None
    port: int | None = None
    reason: str | None = None          # stable code when unavailable
    recovery: str | None = None        # suggested recovery action id
    detail: str | None = None


class ControlResolver:
    """Resolves verified control adapters and capability maps for Fleet nodes."""

    def __init__(self, fleet, *, env: dict | None = None, clock=time.time,
                 local_control=None, engine_dir: str | None = None):
        self.fleet = fleet
        self.env = os.environ if env is None else env
        self.clock = clock
        self._injected_local = local_control
        self._explicit_dir = engine_dir
        self._lock = threading.Lock()
        self._local_probe: tuple[float, dict | None, str | None] | None = None

    def local_engine_dir(self) -> str | None:
        if self._injected_local is not None:
            return getattr(self._injected_local, "engine_dir", "/verified-local-engine")
        explicit = self._explicit_dir or getattr(self.fleet, "local_engine_dir", None)
        return discover_local_engine_dir(self.env, explicit=explicit)

    def local_control(self) -> enginectl.EngineHostControl | None:
        """Return a LocalControl adapter if a verified local engine installation exists."""
        if self._injected_local is not None:
            return self._injected_local
        d = self.local_engine_dir()
        if not d:
            return None
        try:
            return enginectl.LocalControl(d, label=self.fleet.host_name(), log=self.fleet.log)
        except enginectl.CtlError:
            return None

    def local_status(self, *, fresh: bool = False) -> tuple[dict | None, str | None]:
        """Cached non-mutating `status()` from verified LocalControl: (doc, error_detail)."""
        ctl = self.local_control()
        if ctl is None:
            return None, None
        now = self.clock()
        with self._lock:
            cached = self._local_probe
        if not fresh and cached is not None and now - cached[0] < CONTROL_CACHE_S:
            return cached[1], cached[2]
        doc, err = None, None
        try:
            doc = ctl.status()
        except enginectl.CtlError as exc:
            err = str(exc)[:240]
        except Exception as exc:                                     # noqa: BLE001
            err = f"{type(exc).__name__}: {exc}"[:240]
        finally:
            if ctl is not self._injected_local:
                try:
                    ctl.close()
                except Exception:                                    # noqa: BLE001
                    pass
        with self._lock:
            self._local_probe = (now, doc, err)
        return doc, err

    def invalidate_local(self) -> None:
        with self._lock:
            self._local_probe = None

    def resolve_engine(self, row: dict, src, *, backend: dict | None = None,
                       engine_id: str | None = None) -> ControlResolution:
        """Resolve who controls a node's engine in strict priority order."""
        port = _port_of(backend["url"]) if backend else None
        # 1. Healthy, identity-matched TandemNode agent
        if isinstance(src, nodesource.AgentNode):
            engines = [e for e in src.agent_engines() if isinstance(e, dict)]
            pick = None
            if engine_id:
                pick = next((e for e in engines if e.get("id") == engine_id), None)
            elif port is not None:
                pick = next((e for e in engines if e.get("port") == port), None)
            if pick is None and engines:
                pick = next((e for e in engines if e.get("managed")), engines[0])
            if pick is not None:
                e_port = pick.get("port")
                if port is not None and e_port is not None and e_port != port:
                    return ControlResolution(
                        kind="agent", managed=False, engine_id=pick.get("id"), port=e_port,
                        reason="agent_engine_mismatch", recovery="check_agent_config",
                        detail=f"TandemNode knows port {e_port}, backend expects port {port}")
                if pick.get("managed"):
                    return ControlResolution(
                        kind="agent", managed=True, engine_id=pick.get("id"), port=e_port or port)
                return ControlResolution(
                    kind="agent", managed=False, engine_id=pick.get("id"), port=e_port or port,
                    reason="engine_external", recovery="configure_local_control",
                    detail=f"engine {pick.get('id')} on port {e_port or port} was started outside TandemNode")
            return ControlResolution(
                kind="agent", managed=False, port=port,
                reason="no_engine", recovery="configure_local_control",
                detail="TandemNode reported no engine on this node")

        # 2. Local machine with verified LocalControl (`bin/tandem remote`)
        if row.get("endpoint") == "local":
            ctl = self.local_control()
            if ctl is not None:
                st, err = self.local_status()
                if st is not None:
                    eng = st.get("engine") or {}
                    ctl_port = eng.get("port") or (st.get("http") or {}).get("port")
                    if port is not None and ctl_port is not None and int(ctl_port) != int(port):
                        return ControlResolution(
                            kind="none", managed=False, engine_dir=self.local_engine_dir(),
                            port=int(ctl_port), reason="agent_engine_mismatch",
                            recovery="check_local_config",
                            detail=f"local engine at {self.local_engine_dir()} uses port {ctl_port}, "
                                   f"backend expects port {port}")
                    return ControlResolution(
                        kind="local", managed=True, engine_id=engine_id or "local",
                        engine_dir=self.local_engine_dir(), port=ctl_port or port)
                return ControlResolution(
                    kind="none", managed=False, engine_dir=self.local_engine_dir(), port=port,
                    reason="engine_control_unavailable", recovery="restore_agent",
                    detail=err or "local engine launcher did not answer status")
            agent_reason = getattr(self.fleet, "local_agent_reason", lambda: "agent_unreachable")()
            return ControlResolution(
                kind="none", managed=False, port=port,
                reason=agent_reason if agent_reason != "available" else "engine_control_unavailable",
                recovery="restore_agent",
                detail="neither TandemNode nor a verified local engine installation is configured")

        # 3. Paired SSH engine host
        if row.get("transport") == "ssh" or (row.get("trust") or {}).get("kind") == "ssh":
            return ControlResolution(
                kind="ssh", managed=True, engine_id=engine_id or "ssh",
                port=(row.get("trust") or {}).get("http_port") or port)

        return ControlResolution(
            kind="none", managed=False, port=port,
            reason="agent_unreachable", recovery="restore_agent",
            detail=src.status()[1] if hasattr(src, "status") else "node does not answer")

    def run_local_action(self, action: str) -> dict:
        """Execute a lifecycle action (`start`, `stop`, `restart`) via verified LocalControl."""
        ctl = self.local_control()
        if ctl is None:
            raise enginectl.CtlNotPaired("no verified local engine installation found",
                                         code="no_engine")
        try:
            if action == "start":
                doc = ctl.start()
            elif action == "stop":
                doc = ctl.stop()
            elif action == "restart":
                doc = ctl.restart()
            else:
                raise enginectl.CtlBadCall(f"unsupported local action {action}", code="bad_call")
        finally:
            self.invalidate_local()
            if ctl is not self._injected_local:
                try:
                    ctl.close()
                except Exception:                                    # noqa: BLE001
                    pass
        return doc

    def recovery_commands(self, row: dict, port: int | None = None) -> list[dict]:
        """Installation-aware read-only check & start commands (never contains secrets)."""
        cmds: list[dict] = []
        if row.get("endpoint") != "local":
            return cmds
        cmds.append({
            "label": "Check TandemNode configuration",
            "command": "tandem-node check",
            "kind": "check",
        })
        if shutil.which("systemctl"):
            cmds.append({
                "label": "Check TandemNode service status",
                "command": "systemctl --user status tandemnode",
                "kind": "check",
            })
            cmds.append({
                "label": "Start TandemNode user service",
                "command": "systemctl --user start tandemnode",
                "kind": "fix",
            })
        d = self.local_engine_dir()
        if d:
            cmds.append({
                "label": "Start TandemNode bound to this engine installation",
                "command": f"tandem-node serve --tandem-dir {shlex.quote(d)}",
                "kind": "fix",
            })
        else:
            note_port = f" (note: port {port} requires --tandem-dir or ~/.tandemllm/node/engines.json)" \
                if port and port != 8000 else ""
            cmds.append({
                "label": f"Start TandemNode with your engine directory{note_port}",
                "command": "tandem-node serve --tandem-dir /path/to/tandem-engine",
                "kind": "fix",
            })
        return cmds

    def capabilities(self, row: dict, src, *, backends: list[dict] | None = None,
                     engine_up: bool | None = None) -> dict:
        """Structured capability map consumed by Health, Node detail, Models, and Setup."""
        backends = backends or []
        primary = next((b for b in backends if b.get("kind") == "tandemllm"),
                       backends[0] if backends else None)
        res = self.resolve_engine(row, src, backend=primary)
        is_agent = isinstance(src, nodesource.AgentNode)
        is_local = row.get("endpoint") == "local"
        inv_via = "agent" if is_agent else ("process" if isinstance(src, nodesource.LocalNode) else "none")
        has_engine = primary is not None or is_agent or res.kind in ("local", "ssh")

        def cap(avail: bool, *, via: str | None = None, reason: str | None = None,
                recovery: str | None = None) -> dict:
            out: dict = {"available": avail}
            if via:
                out["via"] = via
            if not avail and reason:
                out["reason"] = reason
            if not avail and recovery:
                out["recovery"] = recovery
            return out

        eng_avail = res.managed
        eng_reason = None if eng_avail else (res.reason or "engine_control_unavailable")
        eng_recovery = None if eng_avail else (res.recovery or "restore_agent")

        # Setup Guide availability: works via healthy agent OR responsive local engine HTTP
        if is_agent:
            setup_avail = src.status()[0] != "off"
            setup_via, setup_reason, setup_rec = "agent", None if setup_avail else "agent_unreachable", \
                None if setup_avail else "restore_agent"
        elif is_local:
            if not has_engine:
                setup_avail, setup_via, setup_reason, setup_rec = False, None, "no_engine", "add_engine"
            elif engine_up is False:
                setup_avail, setup_via, setup_reason, setup_rec = False, None, "local_engine_unreachable", \
                    "start" if eng_avail else "recover_engine"
            else:
                setup_avail, setup_via, setup_reason, setup_rec = True, "local_engine", None, None
        elif res.kind == "ssh":
            setup_avail = engine_up is not False
            setup_via = "ssh_http" if setup_avail else None
            setup_reason = None if setup_avail else "engine_down"
            setup_rec = None if setup_avail else "start"
        else:
            setup_avail, setup_via, setup_reason, setup_rec = False, None, "agent_unreachable", "restore_agent"

        weights_avail = is_agent or (is_local and engine_up is True)
        weights_via = "agent" if is_agent else ("local_engine" if weights_avail else None)
        weights_reason = None if weights_avail else (
            "local_engine_unreachable" if is_local and engine_up is False else "agent_unreachable")

        return {
            "inventory.read": cap(inv_via != "none", via=inv_via if inv_via != "none" else None,
                                  reason=None if inv_via != "none" else "telemetry_unavailable"),
            "engine.start": cap(eng_avail, via=res.kind if eng_avail else None,
                                reason=eng_reason, recovery=eng_recovery),
            "engine.stop": cap(eng_avail, via=res.kind if eng_avail else None,
                               reason=eng_reason, recovery=eng_recovery),
            "engine.restart": cap(eng_avail, via=res.kind if eng_avail else None,
                                  reason=eng_reason, recovery=eng_recovery),
            "setup.open": cap(setup_avail, via=setup_via, reason=setup_reason, recovery=setup_rec),
            "weights.list": cap(weights_avail, via=weights_via, reason=weights_reason,
                                recovery=None if weights_avail else ("recover_engine" if is_local else "restore_agent")),
            "node.reboot": cap(is_agent, via="agent" if is_agent else None,
                               reason=None if is_agent else "agent_unreachable",
                               recovery=None if is_agent else "restore_agent"),
            "node.update": cap(is_agent, via="agent" if is_agent else None,
                               reason=None if is_agent else "agent_unreachable",
                               recovery=None if is_agent else "restore_agent"),
        }
