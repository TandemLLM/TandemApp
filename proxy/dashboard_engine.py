"""Bridge the dashboard's live and metrics views to the local/primary TandemLLM engine.

When TandemApp runs as the standalone controller in front of a TandemLLM engine on the same
machine (or as the controller for a single TandemLLM engine), the engine itself owns:

  * `/v1/dashboard/live` (live decode/prefill rates, active request list, timelines, blocks,
    and direct-to-engine traffic that bypassed TandemApp's gateway), and
  * `/metrics` (speculation families `qse_spec_accept_per_block`,
    `qse_spec_decode_num_draft_tokens_total`, `qse_spec_decode_num_accepted_tokens_total`,
    and engine-wide `qse_time_to_first_token_seconds`).

Without this bridge, `Performance → Live` only saw the proxy's own `LiveRegistry` (which has no
prefill, no blocks, no activity timelines, and misses direct-to-engine requests) and the proxy's
own `/metrics` registry (which emits no speculation families).

Every call degrades silently to the proxy's own `LiveRegistry` / `Registry` when no eligible
TandemLLM backend is configured or when the engine is down.
"""

from __future__ import annotations

import http.client
import json
import re
import socket
import threading
import time

from proxy import canary as canary_mod
from proxy import chatengine
from proxy import config as config_mod
from tandemapp import dashboard_api

METRICS_TTL_S = 2.0
METRICS_TIMEOUT_S = 2.0
METRICS_MAX_BYTES = 4 * 1024 * 1024
LIVE_TIMEOUT_S = 2.0
LIVE_READ_TIMEOUT_S = 60.0

_META_RE = re.compile(r"^#\s+(HELP|TYPE)\s+([a-zA-Z_:][a-zA-Z0-9_:]*)\b(.*)$")
_SAMPLE_RE = re.compile(
    r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(?:[^"\\}]|"(?:[^"\\]|\\.)*")*\})?\s+'
    r'[+-]?(?:\d+(?:\.\d*)?(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?|Inf|\+Inf|-Inf|NaN)(?:\s+\d+)?$'
)

_METRICS_LOCK = threading.Lock()
_METRICS_CACHE: dict[tuple[str, str], tuple[float, str | None]] = {}
_METRICS_INFLIGHT: dict[tuple[str, str], threading.Event] = {}


def clear_cache() -> None:
    """Drop cached engine /metrics scrapes (tests)."""
    with _METRICS_LOCK:
        _METRICS_CACHE.clear()
        _METRICS_INFLIGHT.clear()


def select_backend(svc, fleet=None) -> dict | None:
    """Pick the TandemLLM backend that represents this controller's engine:

    1. Enabled `tandemllm` backends on this machine (prefer `default_backend` if up, then any
       local backend whose health is `up`, then `default_backend`, then the first).
    2. Otherwise, if the controller has exactly one enabled `tandemllm` backend (e.g., a
       remote controller managing a single Spark), return that sole backend.
    3. Otherwise (no TandemLLM backend, or a multi-Spark remote controller with no local
       engine), return None so the proxy serves its own `LiveRegistry` and `Registry`.
    """
    cfg = svc.cfg
    local: list[dict] = []
    if fleet is not None:
        try:
            local = [b for b in fleet.engine_backends(address=None)
                     if b.get("kind") == "tandemllm" and b.get("enabled")]
        except Exception:                                            # noqa: BLE001
            local = []
    else:
        local = [b for b in cfg.backends()
                 if b.get("enabled") and not b.get("cloud") and b.get("kind") == "tandemllm"
                 and config_mod.is_loopback_host(config_mod.url_host(b.get("url") or "") or "")]
    if local:
        default_id = cfg.default_backend
        if default_id:
            for b in local:
                if b["id"] == default_id and svc.health.view(b["id"]).get("state") == "up":
                    return b
        for b in local:
            if svc.health.view(b["id"]).get("state") == "up":
                return b
        if default_id:
            for b in local:
                if b["id"] == default_id:
                    return b
        return local[0]
    all_tandem = [b for b in cfg.backends()
                  if b.get("enabled") and not b.get("cloud") and b.get("kind") == "tandemllm"]
    if len(all_tandem) == 1:
        return all_tandem[0]
    return None


def _skip_known_down(svc, b: dict) -> bool:
    """Avoid blocking remote calls on a backend already marked down; loopback fails fast."""
    host = config_mod.url_host(b.get("url") or "") or ""
    if config_mod.is_loopback_host(host):
        return False
    return svc.health.view(b["id"]).get("state") == "down"


def _looks_like_prometheus(text: str) -> bool:
    s = text.lstrip()
    if not s or s[0] in ("<", "{", "["):
        return False
    for line in s.splitlines()[:64]:
        ln = line.strip()
        if not ln:
            continue
        if _META_RE.match(ln) or _SAMPLE_RE.match(ln):
            return True
    return False


def _family_names(text: str) -> tuple[set[str], dict[str, str]]:
    """Return `(families, types)` declared or sampled in Prometheus exposition text."""
    families: set[str] = set()
    types: dict[str, str] = {}
    for raw in text.splitlines():
        ln = raw.strip()
        if not ln:
            continue
        m = _META_RE.match(ln)
        if m:
            kind, name, rest_str = m.group(1), m.group(2), m.group(3)
            families.add(name)
            if kind == "TYPE":
                rest = rest_str.strip().split()
                if rest:
                    types[name] = rest[0]
            continue
        if ln.startswith("#"):
            continue
        sm = _SAMPLE_RE.match(ln)
        if sm:
            name = sm.group(1)
            fam = name
            for suf in ("_bucket", "_sum", "_count"):
                if name.endswith(suf):
                    base = name[:-len(suf)]
                    if types.get(base) in ("histogram", "summary"):
                        fam = base
                        break
            families.add(fam)
    return families, types


def merge_prometheus(engine_text: str, proxy_text: str) -> str:
    """Merge engine `/metrics` (authoritative for shared families) with proxy-only families.

    Any family present in `engine_text` is taken exclusively from `engine_text` so shared
    histograms/counters (`qse_time_to_first_token_seconds`, `qse_requests_total`, etc.) are
    never double-counted, while proxy-only families (`qse_backend_*`, etc.) stay intact.
    """
    eng_families, eng_types = _family_names(engine_text)
    if not eng_families:
        return proxy_text
    _, proxy_types = _family_names(proxy_text)
    kept: list[str] = []
    for raw in proxy_text.splitlines():
        ln = raw.strip()
        if not ln:
            continue
        m = _META_RE.match(ln)
        if m:
            if m.group(2) in eng_families:
                continue
            kept.append(raw)
            continue
        if ln.startswith("#"):
            continue
        sm = _SAMPLE_RE.match(ln)
        if sm:
            name = sm.group(1)
            fam = name
            for suf in ("_bucket", "_sum", "_count"):
                if name.endswith(suf):
                    base = name[:-len(suf)]
                    if (proxy_types.get(base) in ("histogram", "summary")
                            or eng_types.get(base) in ("histogram", "summary")):
                        fam = base
                        break
            if fam in eng_families:
                continue
            kept.append(raw)
    base = engine_text.rstrip("\r\n")
    if not kept:
        return base + "\n"
    return base + "\n" + "\n".join(kept) + "\n"


def fetch_metrics(svc, fleet=None, *, cache_ttl: float = METRICS_TTL_S,
                  timeout: float = METRICS_TIMEOUT_S) -> str | None:
    """Fetch and briefly cache the selected TandemLLM engine's `/metrics` exposition text,
    coalescing concurrent refreshes for the same backend."""
    b = select_backend(svc, fleet)
    if b is None or _skip_known_down(svc, b):
        return None
    key = (b["id"], b["url"])
    now = time.monotonic()
    ev: threading.Event | None = None
    leader = False
    if cache_ttl > 0:
        with _METRICS_LOCK:
            hit = _METRICS_CACHE.get(key)
            if hit is not None and now - hit[0] < cache_ttl:
                return hit[1]
            ev = _METRICS_INFLIGHT.get(key)
            if ev is None:
                ev = _METRICS_INFLIGHT[key] = threading.Event()
                leader = True
        if not leader and ev is not None:
            ev.wait(timeout=timeout + 0.5)
            with _METRICS_LOCK:
                hit = _METRICS_CACHE.get(key)
                if hit is not None and time.monotonic() - hit[0] < cache_ttl:
                    return hit[1]
            return None
    text: str | None = None
    conn = None
    resp = None
    try:
        conn, target = chatengine._conn(canary_mod.engine_url(b["url"], "/metrics"), timeout)
        hdrs = chatengine._headers(svc, b, {"Accept": "text/plain"})
        conn.request("GET", target, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read(METRICS_MAX_BYTES + 1)
        if resp.status == 200 and raw and len(raw) <= METRICS_MAX_BYTES:
            cand = raw.decode("utf-8", "replace")
            if _looks_like_prometheus(cand):
                text = cand
    except (OSError, http.client.HTTPException, ValueError):
        text = None
    finally:
        if resp is not None:
            try:
                resp.close()
            except Exception:                                        # noqa: BLE001
                pass
        if conn is not None:
            conn.close()
        if cache_ttl > 0 and leader:
            with _METRICS_LOCK:
                _METRICS_CACHE[key] = (time.monotonic(), text)
                done = _METRICS_INFLIGHT.pop(key, None)
                if done is not None:
                    done.set()
    return text


def fetch_live_snapshot(svc, fleet=None, *, timeout: float = LIVE_TIMEOUT_S) -> bytes | None:
    """Fetch `/v1/dashboard/live?follow=0` from the selected TandemLLM engine."""
    b = select_backend(svc, fleet)
    if b is None or _skip_known_down(svc, b):
        return None
    try:
        st, raw = chatengine.call(svc, b, "GET", "/v1/dashboard/live?follow=0", timeout=timeout)
    except (OSError, http.client.HTTPException, ValueError):
        return None
    if st != 200 or not raw:
        return None
    try:
        doc = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("counts"), dict) or \
            not isinstance(doc.get("now"), dict):
        return None
    return raw


def fetch_system_snapshot(svc, fleet=None, *, timeout: float = LIVE_TIMEOUT_S) -> dict | None:
    """Fetch `/v1/dashboard/system` from the selected TandemLLM engine so the System view and
    unified TelemetryHub report real engine memory, GPU, cache, and queue figures instead of
    the standalone proxy placeholder."""
    b = select_backend(svc, fleet)
    if b is None or _skip_known_down(svc, b):
        return None
    try:
        st, raw = chatengine.call(svc, b, "GET", "/v1/dashboard/system", timeout=timeout)
    except (OSError, http.client.HTTPException, ValueError):
        return None
    if st != 200 or not raw:
        return None
    try:
        doc = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("engine"), dict):
        return None
    return doc


def _pipe_live(resp, conn, sock, write, gone, *,
               read_timeout: float = LIVE_READ_TIMEOUT_S, every: float = 1.0) -> None:
    """Stream SSE chunks with a bounded read timeout (engine pings every 15 s) and fast
    teardown when the client leaves or the controller drains."""
    done = threading.Event()
    target_sock = sock or getattr(resp, "sock", None) or conn.sock

    def watch() -> None:
        while not done.wait(every):
            if gone():
                try:
                    target_sock.shutdown(socket.SHUT_RDWR)
                except (OSError, AttributeError):
                    pass
                return

    if target_sock is not None:
        target_sock.settimeout(read_timeout)
    threading.Thread(target=watch, daemon=True).start()
    try:
        while True:
            piece = resp.read1(65536)
            if not piece:
                return
            write(piece)
    finally:
        done.set()


def stream_live(handler, svc, fleet, draining_fn, *,
                connect_timeout: float = LIVE_TIMEOUT_S,
                read_timeout: float = LIVE_READ_TIMEOUT_S) -> bool:
    """Stream `/v1/dashboard/live?follow=1` from the selected TandemLLM engine.

    Returns True if the stream was handed off to the client (even if it later ended), raises
    `dashboard_api.ApiError(429, "too_many", ...)` if the engine refused due to its stream
    limit (preventing silent downgrade to empty proxy data), or returns False before sending
    any response headers so the caller can fall back to the proxy's LiveRegistry.
    """
    b = select_backend(svc, fleet)
    if b is None or _skip_known_down(svc, b):
        return False
    conn = None
    resp = None
    sock = None
    headers_sent = False
    try:
        conn, target = chatengine._conn(
            canary_mod.engine_url(b["url"], "/v1/dashboard/live?follow=1"), connect_timeout)
        hdrs = chatengine._headers(svc, b, {"Accept": "text/event-stream"})
        conn.request("GET", target, headers=hdrs)
        sock = conn.sock
        resp = conn.getresponse()
        if getattr(resp, "sock", None) is None and sock is not None:
            resp.sock = sock
        ctype = (resp.getheader("Content-Type") or "").lower()
        if resp.status == 429:
            raise dashboard_api.ApiError(429, "too_many",
                                         "the engine is at its live stream limit")
        if resp.status != 200 or "text/event-stream" not in ctype:
            return False
        headers_sent = True
        handler._sse_head()

        def write(piece: bytes) -> None:
            handler.wfile.write(piece)
            handler.wfile.flush()

        _pipe_live(resp, conn, sock, write,
                   lambda: bool(draining_fn()) or handler._reader_gone(),
                   read_timeout=read_timeout)
        return True
    except dashboard_api.ApiError:
        raise
    except (BrokenPipeError, ConnectionResetError, OSError, http.client.HTTPException, ValueError):
        if headers_sent:
            handler.close_connection = True
            return True
        return False
    finally:
        if resp is not None:
            try:
                resp.close()
            except Exception:                                        # noqa: BLE001
                pass
        if conn is not None:
            conn.close()
