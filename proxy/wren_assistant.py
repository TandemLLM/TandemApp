"""Wren's model on demand: turning Chat on fetches the Setup Guide's assistant model.

A fresh install downloads no model (the engine's `install.sh --setup --no-assistant`). Wren, the
Setup Guide's assistant, is Qwen3.5-2B (about 4.3 GB) and the engine fetches it on request:
`POST /v1/setup/assistant/install` (TandemEngine `server/setup/wren.py`). TandemApp sends that
request when the user turns Chat on, waits for the model, then loads it
(`POST /v1/setup/assistant/load`) so the Setup Guide's assistant can answer. Nothing downloads
until that explicit switch: a fresh install, the engine link and the Setup Guide itself all work
without Wren's model.

The selected TandemLLM backend is asked (`dashboard_engine.select_backend`, the same choice the
TelemetryHub and the bridged `/v1/dashboard/system` make). An engine without the route (an older
TandemEngine) or one that refuses it (setup locked, no memory) is one log line and skipped; the
Chat switch itself is not held up: `ensure_wren` runs in a daemon thread.
"""

from __future__ import annotations

import json
import threading
import time

from proxy import chatengine, dashboard_engine

POLL_S = 2.0
MAX_WAIT_S = 4 * 3600.0
STATE: dict = {"thread": None, "state": "idle"}


def _log(line: str) -> None:
    print(line, flush=True)


def run(svc, fleet=None, *, select=None, call=None, sleep=time.sleep, log=_log,
        timeout: float = MAX_WAIT_S, poll: float = POLL_S) -> str:
    """Ensure Wren's model on the selected engine. Returns 'ready' (downloaded and loaded),
    'present' (on disk, not loaded), 'failed', 'timeout', 'unsupported' (no route), 'refused',
    'skipped' (no TandemLLM backend) or 'error'."""
    select = select or dashboard_engine.select_backend
    call = call or chatengine.call
    try:
        b = select(svc, fleet)
    except Exception:                                                # noqa: BLE001
        b = None
    if not b or b.get("kind") != "tandemllm":
        log("[wren] no TandemLLM engine backend to ask for Wren's model; skipped")
        return "skipped"
    st, raw = call(svc, b, "POST", "/v1/setup/assistant/install", b"{}", 30.0)
    if st == 404:
        log("[wren] the engine has no assistant install route (older TandemEngine); skipped")
        return "unsupported"
    if st not in (200, 202):
        log(f"[wren] the engine refused the assistant install (HTTP {st}); skipped")
        return "refused"
    try:
        doc = json.loads(raw or b"{}")
    except (TypeError, ValueError):
        doc = {}
    state = str((doc or {}).get("state") or "").lower()
    if state != "present":
        log("[wren] downloading Wren's model (Qwen3.5-2B, about 4.3 GB) for the selected engine")
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            sleep(poll)
            st, raw = call(svc, b, "GET", "/v1/setup/assistant/status", None, 10.0)
            if st != 200:
                continue
            try:
                info = (json.loads(raw).get("model_install") or {})
            except (TypeError, ValueError):
                continue
            s = str(info.get("state") or "").lower()
            if s == "present":
                state = "present"
                break
            if s == "failed":
                log(f"[wren] the download failed: {info.get('error') or 'unknown error'}")
                return "failed"
        if state != "present":
            log("[wren] Wren's model did not finish downloading in time; it continues on the engine")
            return "timeout"
    st, _ = call(svc, b, "POST", "/v1/setup/assistant/load", b"{}", 30.0)
    if st == 200:
        log("[wren] Wren's model is ready and loaded: the Setup Guide's assistant can answer")
        return "ready"
    log(f"[wren] Wren's model is on disk, but the engine did not load it (HTTP {st})")
    return "present"


def ensure_wren(svc, fleet=None, *, background: bool = True, **kw):
    """Start `run` for the selected engine (a daemon thread by default; one at a time).
    Returns the thread, or the state string when background is False."""
    log = kw.get("log", _log)

    def _go() -> None:
        try:
            STATE["state"] = run(svc, fleet, **kw)
        except Exception as exc:                                     # noqa: BLE001
            log(f"[wren] could not prepare Wren's model: {type(exc).__name__}: {exc}")
            STATE["state"] = "error"

    if not background:
        _go()
        return STATE["state"]
    t = STATE.get("thread")
    if t is not None and t.is_alive():
        return t
    t = threading.Thread(target=_go, name="wren-assistant", daemon=True)
    STATE["thread"] = t
    t.start()
    return t
