"""Per-Spark safe TandemEngine update from GitHub Releases or `main`.

    up = EngineUpdater(fleet)
    GET  /v1/fleet/nodes/{id}/engine-update[?refresh=1]  detection, versions, channels, job
    POST /v1/fleet/nodes/{id}/engine-update/plan         {channel?, ref?} -> engine-ctl-v1 plan
    POST /v1/fleet/nodes/{id}/engine-update/apply        {ref, confirm, when?, deadline?} -> job

SAFETY MODEL:

  1. Detection: only reports `detected: true` when a TandemEngine installation is present on the
     Spark (verified `LocalControl`, SSH-paired `SshControl`, a `tandemllm` backend hosted on the
     Spark, or a `TandemNode` reporting a `tandemllm` engine). Non-TandemEngine nodes stay clean.
  2. Two-step plan + confirm: never runs `upgrade apply` without the 16-hex `confirm` token
     returned by the engine host's own `engine-ctl-v1` `upgrade plan`.
  3. Traffic awareness: counts gateway & engine in-flight requests across all backends targeting
     the Spark (including SSH-paired hosts) and lists served deployments (and whether another
     Replica covers traffic), defaulting to `when: "idle"` whenever requests are in flight.
  4. Hardened upstream checks: reuses `proxy/appupdate.py`'s allowlisted HTTPS + redirect-safe
     GitHub client, strict ref validation (`REF_RE` + git ref safety), 5-minute release cache,
     15-second GitHub refresh cooldown, and per-node single-flight status throttling.
"""

from __future__ import annotations

import math
import os
import re
import threading
import time
import urllib.parse

from proxy import appsettings, appupdate, config as config_mod, enginectl, nodesource

CONTRACT = "1.0"
CHANNELS = ("release", "main")
DEFAULT_REPO = "TandemLLM/TandemEngine"
DEFAULT_API = "https://api.github.com"
CHECK_CACHE_S = 300.0
REFRESH_COOLDOWN_S = 15.0
STATUS_CACHE_S = 10.0
ACTIVE_STATUS_CACHE_S = 2.0
MIN_STATUS_REFRESH_S = 2.0
ACTIVE_JOB_STATES = frozenset({"waiting", "acting"})

_CTL_MIN_VERSION = (1, 1)


class EngineUpdateError(Exception):
    def __init__(self, status: int, kind: str, message: str):
        super().__init__(message)
        self.status, self.kind, self.message = status, kind, message


def _repo(env: dict) -> str:
    raw = (env.get("TANDEM_ENGINE_UPDATE_REPO") or DEFAULT_REPO).strip()
    if not appupdate.REPO_RE.fullmatch(raw):
        raise EngineUpdateError(400, "bad_config",
                                f"TANDEM_ENGINE_UPDATE_REPO must be owner/repo, not {raw!r}")
    return raw


def _api_base(env: dict) -> str:
    raw = (env.get("TANDEM_ENGINE_UPDATE_API") or DEFAULT_API).strip().rstrip("/")
    u = urllib.parse.urlsplit(raw)
    if u.scheme == "https" and u.hostname:
        return raw
    if u.scheme == "http" and config_mod.is_loopback_host(u.hostname or ""):
        return raw
    raise EngineUpdateError(400, "bad_config",
                            "TANDEM_ENGINE_UPDATE_API must be an https:// URL (or loopback for tests)")


def _env_for_http(env: dict) -> dict:
    """Adapt `TANDEM_ENGINE_UPDATE_API` into the allowlist env shape used by `appupdate`."""
    out = {k: v for k, v in env.items()
           if k not in ("TANDEM_APP_UPDATE_API", "TANDEM_APP_UPDATE_CODELOAD")}
    api = env.get("TANDEM_ENGINE_UPDATE_API")
    if api:
        out["TANDEM_APP_UPDATE_API"] = api
    return out


def _safe_ref(ref: object) -> str:
    """Validate a git tag, branch, or 40-hex commit ref strictly against injection."""
    if not isinstance(ref, str):
        raise EngineUpdateError(400, "bad_request", "ref must be a tag, branch, or commit SHA")
    s = ref.strip()
    if (not s or s.startswith("-") or ".." in s or "//" in s
            or s.endswith("/") or s.endswith(".") or s.endswith(".lock")
            or not enginectl.REF_RE.fullmatch(s)):
        raise EngineUpdateError(
            400, "bad_request",
            f"invalid engine ref {s!r} (expected a release tag, branch, or commit SHA)",
        )
    return s


def _host_of(url: str) -> str | None:
    try:
        return urllib.parse.urlsplit(url).hostname
    except ValueError:
        return None


def _port_of(url: str) -> int | None:
    try:
        u = urllib.parse.urlsplit(url)
        return u.port or (443 if u.scheme == "https" else 80)
    except ValueError:
        return None


def _ctl_supports_upgrade(ctl_version: object) -> bool:
    if not isinstance(ctl_version, str):
        return False
    m = re.fullmatch(r"(\d+)\.(\d+)", ctl_version.strip())
    if not m:
        return False
    return (int(m.group(1)), int(m.group(2))) >= _CTL_MIN_VERSION


def _short_commit(commit: object) -> str | None:
    if not isinstance(commit, str):
        return None
    c = commit.strip().lower()
    if not c or c == "unknown":
        return None
    return c[:8]


def _normalize_commit(commit: object) -> str | None:
    if not isinstance(commit, str):
        return None
    c = commit.strip().lower()
    if not c or c == "unknown" or not re.fullmatch(r"[0-9a-f]{7,40}", c):
        return None
    return c


def _is_newer_commit(current: str | None, target: str | None) -> bool | None:
    """Compare commit hashes. Returns `None` when the installed commit is unknown."""
    if not target:
        return False
    if not current:
        return None
    cur = current.lower()
    tgt = target.lower()
    if cur == tgt:
        return False
    if len(cur) < len(tgt) and tgt.startswith(cur):
        return False
    if len(tgt) < len(cur) and cur.startswith(tgt):
        return False
    return True


def _extract_upgrade_job(status_doc: dict | None) -> dict | None:
    """Return the host's job when it is an `upgrade` job, normalized for the UI."""
    if not isinstance(status_doc, dict):
        return None
    j = status_doc.get("job")
    if not isinstance(j, dict) or j.get("kind") != "upgrade":
        return None
    return {
        "id": j.get("id"),
        "kind": "upgrade",
        "state": j.get("state") or "acting",
        "phase": j.get("phase"),
        "when": j.get("when") if isinstance(j.get("when"), dict) else {"mode": "now"},
        "created_at": j.get("created_at"),
        "ended_at": j.get("ended_at"),
        "message": j.get("message"),
        "waiting_for": j.get("waiting_for"),
        "upgrade": j.get("upgrade") if isinstance(j.get("upgrade"), dict) else None,
        "rolled_back": j.get("rolled_back") if isinstance(j.get("rolled_back"), dict) else None,
    }


def _commit_from_job(job: dict | None) -> str | None:
    """Derive the currently running commit from a completed or rolled-back upgrade job."""
    if not isinstance(job, dict):
        return None
    if job.get("state") == "done":
        up = job.get("upgrade")
        if isinstance(up, dict):
            return _normalize_commit(up.get("to_commit") or up.get("commit"))
    rb = job.get("rolled_back")
    if isinstance(rb, dict) and rb.get("commit"):
        return _normalize_commit(rb.get("commit"))
    return None


def _local_git_head(engine_dir: str | None) -> str | None:
    if not engine_dir or not os.path.exists(os.path.join(engine_dir, ".git")):
        return None
    rc, out, _ = appsettings._run(["git", "-C", engine_dir, "rev-parse", "HEAD"], timeout=3.0)
    return _normalize_commit(out) if rc == 0 else None


def _map_ctl_error(exc: enginectl.CtlError) -> EngineUpdateError:
    if isinstance(exc, enginectl.CtlBusy):
        return EngineUpdateError(409, "busy",
                                 exc.message or "Another engine operation is already running on this Spark.")
    if isinstance(exc, enginectl.CtlUnsupported):
        return EngineUpdateError(409, "unsupported",
                                 exc.message or "This Spark does not support remote TandemEngine upgrades.")
    if isinstance(exc, enginectl.CtlNotPaired):
        return EngineUpdateError(409, "not_paired",
                                 exc.message or "This Spark is not paired for engine control.")
    if isinstance(exc, enginectl.HostKeyChanged):
        return EngineUpdateError(409, "host_key_changed", exc.message)
    if isinstance(exc, enginectl.CtlAuthRefused):
        return EngineUpdateError(409, "auth_refused", exc.message)
    if isinstance(exc, enginectl.CtlRefused):
        code = exc.code or "refused"
        return EngineUpdateError(409, code, exc.message)
    if isinstance(exc, (enginectl.CtlBadCall, enginectl.CtlUsage)):
        return EngineUpdateError(400, exc.code or "bad_request", exc.message)
    if isinstance(exc, enginectl.CtlTimeout):
        return EngineUpdateError(504, "timeout", exc.message)
    if isinstance(exc, enginectl.CtlUnreachable):
        return EngineUpdateError(502, "unreachable", exc.message)
    return EngineUpdateError(502, exc.code or "engine_error", exc.message)


class EngineUpdater:
    """Per-Spark safe TandemEngine update coordinator (one per Fleet)."""

    def __init__(self, fleet, *, clock=None, env=None, http_json=None, ctl_factory=None):
        self.fleet = fleet
        self.cfg = fleet.cfg
        self.clock = clock or fleet.clock
        self.env = os.environ if env is None else env
        self._http_json = http_json or appupdate._http_get_json
        self._ctl_factory = ctl_factory
        self._lock = threading.RLock()
        self._gh_cache: tuple[float, str, dict] | None = None
        self._last_refresh = -1e9
        self._status_cache: dict[str, tuple[float, dict | None, str | None]] = {}
        self._status_locks: dict[str, threading.Lock] = {}
        self._node_locks: dict[str, threading.Lock] = {}

    def _node_lock(self, nid: str) -> threading.Lock:
        with self._lock:
            lk = self._node_locks.get(nid)
            if lk is None:
                lk = threading.Lock()
                self._node_locks[nid] = lk
            return lk

    def _status_lock(self, nid: str) -> threading.Lock:
        with self._lock:
            lk = self._status_locks.get(nid)
            if lk is None:
                lk = threading.Lock()
                self._status_locks[nid] = lk
            return lk

    def _invalidate_node(self, nid: str) -> None:
        with self._lock:
            self._status_cache.pop(nid, None)
        ctrl = self.fleet.control()
        if ctrl is not None:
            ctrl.invalidate_local()

    # ------------------------------------------------------------------ GitHub checks

    def _fetch_github(self, *, refresh: bool = False) -> dict:
        repo = _repo(self.env)
        api = _api_base(self.env)
        http_env = _env_for_http(self.env)
        key = f"{api}|{repo}"
        now = self.clock()
        with self._lock:
            if self._gh_cache is not None:
                ts, cached_key, doc = self._gh_cache
                if cached_key == key:
                    if not refresh and (now - ts) < CHECK_CACHE_S:
                        return doc
                    if refresh and (now - self._last_refresh) < REFRESH_COOLDOWN_S:
                        return doc
            if refresh:
                self._last_refresh = now

        errors: list[str] = []
        rel: dict = {
            "available": False, "tag": None, "version": None, "published_at": None,
            "notes_url": None,
        }
        main: dict = {
            "available": False, "branch": "main", "commit": None, "short_commit": None,
            "committed_at": None, "message": None, "url": None,
        }

        try:
            r = self._http_json(f"{api}/repos/{repo}/releases/latest", http_env)
            tag = r.get("tag_name") if isinstance(r.get("tag_name"), str) else None
            if tag and appupdate.TAG_RE.fullmatch(tag):
                rel.update(
                    available=True,
                    tag=tag,
                    version=tag.lstrip("vV"),
                    published_at=r.get("published_at") if isinstance(r.get("published_at"), str) else None,
                    notes_url=appupdate._safe_link_url(r.get("html_url"), http_env),
                )
            elif tag:
                errors.append(f"Release check: unexpected tag format {tag!r}")
        except appupdate.AppUpdateError as exc:
            errors.append(f"Release check: {exc.message}")

        try:
            c = self._http_json(f"{api}/repos/{repo}/commits/main", http_env)
            sha = c.get("sha") if isinstance(c.get("sha"), str) else None
            if sha and appupdate.SHA40_RE.fullmatch(sha.lower()):
                sha = sha.lower()
                commit_obj = c.get("commit") if isinstance(c.get("commit"), dict) else {}
                committer = commit_obj.get("committer") if isinstance(commit_obj.get("committer"), dict) else {}
                author = commit_obj.get("author") if isinstance(commit_obj.get("author"), dict) else {}
                msg_raw = commit_obj.get("message") if isinstance(commit_obj.get("message"), str) else ""
                first_line = msg_raw.splitlines()[0].strip()[:120] if msg_raw else None
                main.update(
                    available=True,
                    commit=sha,
                    short_commit=sha[:8],
                    committed_at=committer.get("date") or author.get("date"),
                    message=first_line,
                    url=appupdate._safe_link_url(c.get("html_url"), http_env),
                )
        except appupdate.AppUpdateError as exc:
            errors.append(f"Main branch check: {exc.message}")

        doc = {
            "repo": repo,
            "checked_at": round(now, 3),
            "check_error": "; ".join(errors) if errors else None,
            "release": rel,
            "main": main,
        }
        with self._lock:
            self._gh_cache = (now, key, doc)
        return doc

    # ------------------------------------------------------------------ node detection & control

    def _is_this_local_node(self, row: dict) -> bool:
        if row.get("endpoint") != "local":
            return False
        lid = getattr(self.fleet, "_local_id", None)
        return lid is None or row.get("id") == lid

    def _is_ssh_node(self, row: dict) -> bool:
        return row.get("transport") == "ssh" or (row.get("trust") or {}).get("kind") == "ssh"

    def _node_backends(self, row: dict, src) -> list[dict]:
        """Backends belonging strictly to this Spark node (never remote LAN nodes)."""
        seen: set[str] = set()
        out: list[dict] = []

        def add(b: dict | None) -> None:
            if b is not None and b["id"] not in seen:
                seen.add(b["id"])
                out.append(b)

        for p in (src.engines() if hasattr(src, "engines") else []):
            add(self.cfg.backend(p.id))

        if self._is_ssh_node(row):
            addr = row.get("address") or (row.get("trust") or {}).get("host")
            for b in self.cfg.backends():
                if b.get("enabled") and b.get("kind") == "tandemllm":
                    if self.cfg.engine_host_for(b["url"]) == row["id"] or (addr and _host_of(b["url"]) == addr):
                        add(b)
        elif self._is_this_local_node(row) and not out:
            local_addrs = {row.get("address")} if row.get("address") else set()
            for b in self.cfg.backends():
                if not (b.get("enabled") and b.get("kind") == "tandemllm" and not b.get("cloud")):
                    continue
                h = _host_of(b["url"]) or ""
                if config_mod.is_loopback_host(h) or h in local_addrs:
                    add(b)
        return out

    def _open_ctl(self, row: dict) -> tuple[enginectl.EngineHostControl | None, str, bool]:
        """Return `(ctl, control_kind, should_close)` for a Spark node."""
        if self._ctl_factory is not None:
            got = self._ctl_factory(row)
            if got is None:
                return None, "none", False
            if isinstance(got, tuple):
                return got[0], got[1], bool(got[2]) if len(got) > 2 else True
            return got, getattr(got, "transport", "ssh"), True

        if self._is_ssh_node(row):
            onb = self.fleet.engines()
            ctl = enginectl.for_node(row, state_dir=onb.root, keys=onb.keys, log=self.fleet.log)
            return ctl, "ssh", True

        if self._is_this_local_node(row):
            ctrl = self.fleet.control()
            ctl = ctrl.local_control()
            if ctl is not None:
                is_injected = ctl is getattr(ctrl, "_injected_local", None)
                return ctl, "local", not is_injected
            return None, "none", False

        return None, "none", False

    def _default_ctl_kind(self, row: dict) -> str:
        if self._is_ssh_node(row):
            return "ssh"
        if self._is_this_local_node(row):
            return "local"
        return "none"

    def _read_ctl_status(self, row: dict, *, fresh: bool = False,
                         throttle_fresh: bool = True) -> tuple[dict | None, str, str | None]:
        """Single-flight cached `ctl.status()` for a node: `(status_doc, control_kind, error)`."""
        nid = row["id"]
        with self._status_lock(nid):
            now = self.clock()
            with self._lock:
                cached = self._status_cache.get(nid)
            if cached is not None:
                ts, cdoc, cerr = cached
                age = now - ts
                job = _extract_upgrade_job(cdoc)
                ttl = ACTIVE_STATUS_CACHE_S if (job and job["state"] in ACTIVE_JOB_STATES) else STATUS_CACHE_S
                if (not fresh and age < ttl) or (fresh and throttle_fresh and age < MIN_STATUS_REFRESH_S):
                    if cdoc is not None or cerr is not None:
                        return cdoc, self._default_ctl_kind(row), cerr

            try:
                ctl, kind, should_close = self._open_ctl(row)
            except enginectl.CtlError as exc:
                err = exc.message or str(exc)
                with self._lock:
                    self._status_cache[nid] = (now, None, err)
                return None, self._default_ctl_kind(row), err

            if ctl is None:
                return None, "none", None

            doc, err = None, None
            try:
                doc = ctl.status()
            except enginectl.CtlError as exc:
                err = exc.message or str(exc)
            except Exception as exc:                                 # noqa: BLE001
                err = f"{type(exc).__name__}: {exc}"[:240]
            finally:
                if should_close:
                    try:
                        ctl.close()
                    except Exception:                                # noqa: BLE001
                        pass

            with self._lock:
                self._status_cache[nid] = (now, doc, err)
            return doc, kind, err

    def _build_inspection(self, row: dict, src, status_doc: dict | None,
                          ctl_kind: str, ctl_err: str | None) -> dict:
        """Build detection, installed metadata, and upgrade eligibility from a status doc."""
        backends = self._node_backends(row, src)
        tandem_backends = [b for b in backends if b.get("kind") == "tandemllm"]
        is_agent = isinstance(src, nodesource.AgentNode)
        agent_engines = [
            e for e in (src.agent_engines() if is_agent else [])
            if isinstance(e, dict) and (e.get("kind") in (None, "tandemllm"))
        ]
        is_ssh = self._is_ssh_node(row)
        is_local = self._is_this_local_node(row)

        detected = bool(
            ctl_kind in ("local", "ssh")
            or is_ssh
            or tandem_backends
            or agent_engines
        )

        version: str | None = None
        commit: str | None = None
        engine_api: str | None = None
        ctl_version: str | None = None
        engine_state: str | None = None
        model: str | None = None
        ctl_port: int | None = None
        job = _extract_upgrade_job(status_doc)

        if isinstance(status_doc, dict):
            ctl_version = status_doc.get("version") if isinstance(status_doc.get("version"), str) else None
            eng = status_doc.get("engine") if isinstance(status_doc.get("engine"), dict) else {}
            inst = status_doc.get("install")
            inst_dict = inst if isinstance(inst, dict) else {}
            version = (status_doc.get("engine_version") or eng.get("version") or inst_dict.get("version"))
            commit = (
                _normalize_commit(inst_dict.get("commit") or eng.get("commit") or status_doc.get("commit"))
                or _commit_from_job(job)
            )
            # Fall back to top-level status_doc["engine_api"] when engine is stopped (eng.engine_api is null).
            engine_api = (
                (eng.get("engine_api") if isinstance(eng.get("engine_api"), str) else None)
                or (status_doc.get("engine_api") if isinstance(status_doc.get("engine_api"), str) else None)
            )
            engine_state = eng.get("state") if isinstance(eng.get("state"), str) else None
            model = eng.get("model") if isinstance(eng.get("model"), str) else None
            raw_port = eng.get("port")
            if isinstance(raw_port, int) and not isinstance(raw_port, bool):
                ctl_port = raw_port

        if commit is None and ctl_kind == "local":
            commit = _local_git_head(self.fleet.control().local_engine_dir())

        if not version or not engine_api or not model:
            for b in tandem_backends:
                hv = self.fleet.svc.health.view(b["id"])
                version = version or (hv.get("version") if isinstance(hv.get("version"), str) else None)
                engine_api = engine_api or (hv.get("engine_api") if isinstance(hv.get("engine_api"), str) else None)
                model = model or (hv.get("model") if isinstance(hv.get("model"), str) else None)
                if not engine_state:
                    st = hv.get("state")
                    engine_state = "healthy" if st == "up" else (str(st) if st else None)

        if not version and agent_engines:
            for e in agent_engines:
                h = e.get("health") if isinstance(e.get("health"), dict) else {}
                version = version or (h.get("version") if isinstance(h.get("version"), str) else None)
                engine_api = engine_api or (h.get("engine_api") if isinstance(h.get("engine_api"), str) else None)
                model = model or (h.get("model") if isinstance(h.get("model"), str) else None)

        if version == "stage8":
            version = None

        control_kind = ctl_kind
        if control_kind == "none" and is_agent and agent_engines:
            control_kind = "agent"

        # Guard against upgrading a local checkout whose port disagrees with the local tandemllm backend.
        port_mismatch: str | None = None
        if control_kind == "local" and ctl_port is not None and tandem_backends:
            backend_ports = {p for b in tandem_backends if (p := _port_of(b["url"])) is not None}
            if backend_ports and ctl_port not in backend_ports:
                expected = ", ".join(str(p) for p in sorted(backend_ports))
                port_mismatch = (
                    f"Local engine install controls port {ctl_port}, while this Spark serves "
                    f"TandemEngine on port {expected}. Point TANDEM_ENGINE_DIR to the active install."
                )

        can_upgrade = False
        why_not: str | None = None
        if not detected:
            why_not = "No TandemEngine installation detected on this Spark."
        elif port_mismatch:
            why_not = port_mismatch
        elif control_kind in ("local", "ssh"):
            if status_doc is None:
                why_not = ctl_err or (
                    "Could not reach TandemEngine over SSH. Check SSH connectivity in Health."
                    if control_kind == "ssh"
                    else "Local TandemEngine launcher did not answer status."
                )
            elif not _ctl_supports_upgrade(ctl_version):
                why_not = (
                    f"Installed engine control protocol ({ctl_version or 'unknown'}) does not "
                    f"support remote upgrades (requires engine-ctl-v1 1.1+)."
                )
            else:
                can_upgrade = True
        elif control_kind == "agent":
            why_not = ("Connected through TandemNode only. Pair this Spark over SSH in Settings → "
                       "Add engine to enable one-click TandemEngine updates here.")
        elif is_local:
            why_not = ("TandemEngine is running on this Spark, but its install directory (`bin/tandem`) "
                       "was not found. Set `TANDEM_ENGINE_DIR` on TandemApp to enable one-click updates.")
        else:
            why_not = "Pair this Spark over SSH in Settings → Add engine to update TandemEngine safely."

        return {
            "detected": detected,
            "current": {
                "version": version,
                "commit": commit,
                "short_commit": _short_commit(commit),
                "engine_api": engine_api,
                "ctl_version": ctl_version,
                "engine_state": engine_state,
                "model": model,
                "control_kind": control_kind,
                "can_upgrade": can_upgrade,
                "why_not": why_not,
            },
            "job": job,
        }

    def _inspect_node(self, row: dict, src, *, fresh: bool = False,
                      throttle_fresh: bool = True) -> dict:
        status_doc, ctl_kind, ctl_err = self._read_ctl_status(
            row, fresh=fresh, throttle_fresh=throttle_fresh,
        )
        return self._build_inspection(row, src, status_doc, ctl_kind, ctl_err)

    def _traffic_context(self, row: dict, src) -> tuple[int, list[dict]]:
        """Return `(inflight_requests, deployments_served_by_this_node)` across all node backends."""
        nid = row["id"]
        bids: set[str] = {p.id for p in (src.engines() if hasattr(src, "engines") else [])}
        for b in self._node_backends(row, src):
            bids.add(b["id"])
        gateway = sum(self.fleet.svc.relay.inflight.count(bid) for bid in bids)
        engine = 0.0
        k = math.ceil(self.fleet.clock() / 2)
        with self.fleet._lock:
            for bid in bids:
                r = self.fleet.rings.get(("backend", bid, "req"))
                got = r and (r.slot(2, k) or r.slot(2, k - 1) or r.slot(2, k - 2))
                if got and got[1]:
                    engine += got[2]
        inflight = max(self.fleet.ops.inflight(src), gateway, int(round(engine)))

        deps_out: list[dict] = []
        for d in self.fleet.deployments():
            if nid not in (d.get("members") or []):
                continue
            elsewhere = self.fleet.ops._elsewhere(d, nid)
            deps_out.append({
                "id": d["id"],
                "name": d.get("name") or d.get("model") or d["id"],
                "type": d.get("type") or "single",
                "status": d.get("status") or "unknown",
                "covered_elsewhere": elsewhere,
            })
        return inflight, deps_out

    def _fleet_update_busy(self, nid: str) -> bool:
        """True when a fleet-wide update job in SQLite is currently running on `nid`."""
        try:
            job = self.cfg.job("update")
            return isinstance(job, dict) and job.get("state") == "running" and nid in (
                job.get("nodes") or {}
            )
        except Exception:                                            # noqa: BLE001
            return False

    # ------------------------------------------------------------------ HTTP endpoints

    def view(self, nid: str, *, refresh: bool = False) -> dict:
        row = self.fleet._node_row(nid)
        src = self.fleet.source(row)
        info = self._inspect_node(row, src, fresh=refresh, throttle_fresh=True)
        cur = info["current"]
        inflight, deps = self._traffic_context(row, src)

        if not info["detected"]:
            return {
                "contract_version": CONTRACT,
                "node": {"id": row["id"], "alias": row["alias"]},
                "detected": False,
                "repo": _repo(self.env),
                "checked_at": None,
                "check_error": None,
                "current": cur,
                "channels": {
                    "release": {"available": False, "tag": None, "version": None,
                                "published_at": None, "notes_url": None,
                                "update_available": False, "ready": False,
                                "why_not": cur["why_not"]},
                    "main": {"available": False, "branch": "main", "commit": None,
                             "short_commit": None, "committed_at": None, "message": None,
                             "url": None, "update_available": False, "ready": False,
                             "why_not": cur["why_not"]},
                },
                "inflight": inflight,
                "deployments": deps,
                "job": None,
            }

        gh = self._fetch_github(refresh=refresh)
        rel = dict(gh["release"])
        main = dict(gh["main"])
        can_up = bool(cur["can_upgrade"])

        rel["update_available"] = bool(
            rel["available"] and appupdate._is_newer_release(cur["version"], rel["version"])
        )
        rel["ready"] = bool(can_up and rel["available"])
        rel["why_not"] = (
            cur["why_not"] if not can_up
            else (None if rel["available"] else "No published GitHub release found for TandemEngine.")
        )

        # When the installed commit is unknown (`None`), report `update_available: None` so the UI
        # shows "Compare in plan" rather than falsely claiming "Newer commit" right after an upgrade.
        cmp_main = _is_newer_commit(cur["commit"], main["commit"]) if main["available"] else False
        main["update_available"] = cmp_main
        main["ready"] = bool(can_up and main["available"])
        main["why_not"] = (
            cur["why_not"] if not can_up
            else (None if main["available"] else "Could not read the latest commit on main.")
        )

        return {
            "contract_version": CONTRACT,
            "node": {"id": row["id"], "alias": row["alias"]},
            "detected": True,
            "repo": gh["repo"],
            "checked_at": gh["checked_at"],
            "check_error": gh["check_error"],
            "current": cur,
            "channels": {"release": rel, "main": main},
            "inflight": inflight,
            "deployments": deps,
            "job": info["job"],
        }

    def _run_ctl_op(self, row: dict, src, fn):
        """Open `ctl` once under `_node_lock`, check eligibility + busy state, and invoke `fn(ctl)`."""
        nid = row["id"]
        if self._fleet_update_busy(nid):
            raise EngineUpdateError(409, "busy", "A fleet update is already running on this Spark.")
        lk = self._node_lock(nid)
        if not lk.acquire(blocking=False):
            raise EngineUpdateError(
                409, "busy",
                "Another TandemEngine upgrade check or action is already running on this Spark.",
            )
        try:
            try:
                ctl, kind, should_close = self._open_ctl(row)
            except enginectl.CtlError as exc:
                raise _map_ctl_error(exc) from None

            if ctl is None:
                info = self._build_inspection(row, src, None, "none", None)
                raise EngineUpdateError(
                    409, "not_supported",
                    info["current"]["why_not"] or "TandemEngine upgrade is not available on this Spark.",
                )

            try:
                now = self.clock()
                try:
                    status_doc = ctl.status()
                except enginectl.CtlError as exc:
                    with self._lock:
                        self._status_cache[nid] = (now, None, exc.message or str(exc))
                    raise _map_ctl_error(exc) from None
                with self._lock:
                    self._status_cache[nid] = (now, status_doc, None)

                info = self._build_inspection(row, src, status_doc, kind, None)
                cur = info["current"]
                if not info["detected"] or not cur["can_upgrade"]:
                    raise EngineUpdateError(
                        409, "not_supported",
                        cur["why_not"] or "TandemEngine upgrade is not available on this Spark.",
                    )
                if info["job"] and info["job"]["state"] in ACTIVE_JOB_STATES:
                    raise EngineUpdateError(
                        409, "busy",
                        "A TandemEngine upgrade is already running on this Spark.",
                    )

                try:
                    return fn(ctl)
                except enginectl.CtlError as exc:
                    raise _map_ctl_error(exc) from None
            finally:
                if should_close:
                    try:
                        ctl.close()
                    except Exception:                                # noqa: BLE001
                        pass
        finally:
            lk.release()

    def plan(self, nid: str, body) -> dict:
        if body is None:
            body = {}
        if not isinstance(body, dict):
            raise EngineUpdateError(400, "bad_request", "body must be a JSON object")
        row = self.fleet._node_row(nid)
        src = self.fleet.source(row)
        channel = body.get("channel") or "release"
        if channel not in CHANNELS:
            raise EngineUpdateError(400, "bad_request", "channel must be 'release' or 'main'")

        explicit_ref = body.get("ref")
        if explicit_ref is not None:
            ref = _safe_ref(explicit_ref)
            target_label = ref
        else:
            gh = self._fetch_github(refresh=False)
            if channel == "release":
                r = gh["release"]
                if not r["available"] or not r["tag"]:
                    raise EngineUpdateError(502, "upstream_error",
                                            "No published GitHub release is available for TandemEngine.")
                ref = _safe_ref(r["tag"])
                target_label = r["tag"]
            else:
                m = gh["main"]
                if not m["available"] or not m["commit"]:
                    raise EngineUpdateError(502, "upstream_error",
                                            "Could not resolve the latest commit on main.")
                ref = _safe_ref(m["commit"])
                target_label = f"main ({m['short_commit']})"

        doc = self._run_ctl_op(row, src, lambda ctl: ctl.upgrade_plan(ref=ref))
        inflight, deps = self._traffic_context(row, src)
        return {
            "contract_version": CONTRACT,
            "node": {"id": row["id"], "alias": row["alias"]},
            "channel": channel,
            "ref": ref,
            "target_label": target_label,
            "plan": doc.get("plan"),
            "inflight": inflight,
            "deployments": deps,
            "default_when": "idle" if inflight > 0 else "now",
        }

    def apply(self, nid: str, body, who: str = "gui") -> dict:
        if not isinstance(body, dict):
            raise EngineUpdateError(400, "bad_request", "body must be a JSON object")
        row = self.fleet._node_row(nid)
        src = self.fleet.source(row)
        ref = _safe_ref(body.get("ref"))
        confirm = body.get("confirm")
        if not isinstance(confirm, str) or not enginectl.CONFIRM_RE.fullmatch(confirm):
            raise EngineUpdateError(400, "bad_request",
                                    "confirm must be the 16-hex token from the upgrade plan")
        when = body.get("when") or "idle"
        if when not in ("idle", "now"):
            raise EngineUpdateError(400, "bad_request", "when must be 'idle' or 'now'")
        deadline = body.get("deadline")
        if deadline is not None:
            if when != "idle":
                raise EngineUpdateError(400, "bad_request",
                                        "deadline can only be set when waiting for idle")
            if (not isinstance(deadline, int) or isinstance(deadline, bool)
                    or not (enginectl.DEADLINE[0] <= deadline <= enginectl.DEADLINE[1])):
                raise EngineUpdateError(
                    400, "bad_request",
                    f"deadline must be an integer between {enginectl.DEADLINE[0]} and {enginectl.DEADLINE[1]} seconds",
                )

        doc = self._run_ctl_op(
            row, src,
            lambda ctl: ctl.upgrade_apply(confirm=confirm, ref=ref, when=when, deadline=deadline),
        )
        self._invalidate_node(nid)
        self.cfg.log_audit(who, "engine_upgrade", "node", nid, detail={"ref": ref, "when": when})
        self.fleet.store.add_event(
            "update", nid,
            f"TandemEngine upgrade started on {row['alias']} ({ref})",
            f"restart mode: {when}; triggered by {who}",
        )
        self.fleet.log(f"[engine-update] {row['alias']} ({nid}): upgrade to {ref} ({when}) by {who}")
        return {
            "contract_version": CONTRACT,
            "node": {"id": row["id"], "alias": row["alias"]},
            "ref": ref,
            "when": when,
            "job": _extract_upgrade_job({"job": doc.get("job")}) or doc.get("job"),
            "upgrade": doc.get("upgrade"),
        }

    def handle(self, method: str, nid: str, tail: list[str], q: dict, body, who: str = "gui") -> dict:
        if not tail and method == "GET":
            return self.view(nid, refresh=q.get("refresh") in ("1", "true"))
        if tail == ["plan"] and method == "POST":
            return self.plan(nid, body)
        if tail == ["apply"] and method == "POST":
            return self.apply(nid, body, who)
        raise EngineUpdateError(
            404, "not_found",
            f"no route {method} /v1/fleet/nodes/{nid}/engine-update/{'/'.join(tail)}".rstrip("/"),
        )
