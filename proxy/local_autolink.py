"""Zero-friction same-machine local TandemEngine auto-link.

When TandemApp and TandemEngine run on the same host, users should not have to copy a
6-digit pairing code or SHA256 fingerprint over loopback. On startup (when no local
`tandemllm` backend is configured yet and `TANDEM_LOCAL_AUTOLINK` is not disabled):

  1. Check `~/.tandemllm/local.json` (owned by the current user, not group/world writable)
     for a local engine descriptor (`url`, optional `token`, optional `label`).
  2. Otherwise probe `http://127.0.0.1:8000/health` (fast 0.8 s timeout) and confirm it
     speaks TandemEngine's `/v1/dashboard/live?follow=0` or `/v1/models` contract.
  3. Register it as a local `tandemllm` backend (`id="local-engine"`).

Important invariants:
  * NEVER enables Chat (`chatd`) automatically — Chat remains opt-in.
  * NEVER downloads or installs any model automatically — disk space stays under user control.
  * Remote machines continue to use the explicit 6-digit pairing wizard.
"""

from __future__ import annotations

import http.client
import json
import os
import stat
from typing import Any
from urllib.parse import urlsplit

from proxy import config as config_mod

DEFAULT_LOCAL_FILE = "~/.tandemllm/local.json"
DEFAULT_PROBE_URL = "http://127.0.0.1:8000/v1"
DEFAULT_BACKEND_ID = "local-engine"
PROBE_TIMEOUT_S = 0.8


def _is_enabled(env: dict[str, str] | None = None) -> bool:
    e = os.environ if env is None else env
    raw = (e.get("TANDEM_LOCAL_AUTOLINK", "1") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def read_local_descriptor(path: str = DEFAULT_LOCAL_FILE) -> dict[str, Any] | None:
    """Read `~/.tandemllm/local.json` if it exists, is owned by this UID, and is not
    group/world-writable."""
    full = os.path.expanduser(path)
    try:
        st = os.stat(full)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        return None
    if st.st_mode & 0o022:
        return None
    try:
        with open(full, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    url = doc.get("url")
    if not isinstance(url, str) or not url.strip():
        return None
    host = config_mod.url_host(url) or ""
    if not config_mod.is_loopback_host(host):
        return None
    return {
        "url": config_mod.norm_url(url),
        "token": doc.get("token") if isinstance(doc.get("token"), str) else None,
        "label": doc.get("label") if isinstance(doc.get("label"), str) else "This Machine (Local Engine)",
    }


def probe_loopback_engine(base_url: str = DEFAULT_PROBE_URL, *,
                          token: str | None = None,
                          timeout: float = PROBE_TIMEOUT_S) -> bool:
    """Fast loopback probe: returns True when a TandemEngine (or OpenAI-compatible local
    engine) responds 200 on `/health` or `/v1/dashboard/live?follow=0`."""
    norm = config_mod.norm_url(base_url)
    parts = urlsplit(norm)
    host = parts.hostname or "127.0.0.1"
    if not config_mod.is_loopback_host(host):
        return False
    port = parts.port or (443 if parts.scheme == "https" else 80)
    hdrs = {"Accept": "application/json"}
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    for target in ("/v1/dashboard/live?follow=0", "/health"):
        conn = None
        try:
            cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
            conn = cls(host, port, timeout=timeout)
            conn.request("GET", target, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read(65536)
            if resp.status == 200 and raw:
                return True
        except (OSError, http.client.HTTPException, ValueError):
            continue
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:                                    # noqa: BLE001
                    pass
    return False


def has_local_tandem_backend(cfg) -> bool:
    for b in cfg.backends():
        if b.get("kind") == "tandemllm" and config_mod.is_loopback_host(
            config_mod.url_host(b.get("url") or "") or ""
        ):
            return True
    return False


def autolink_local_engine(cfg, *, env: dict[str, str] | None = None,
                          local_file: str = DEFAULT_LOCAL_FILE,
                          probe_url: str = DEFAULT_PROBE_URL,
                          probe_fn=probe_loopback_engine) -> dict[str, Any] | None:
    """Detect and register a co-located TandemEngine without pairing code friction.

    Returns the created backend dict if linked, or None if disabled, already configured,
    or no local engine is listening. Never enables Chat and never downloads any model.
    """
    if not _is_enabled(env):
        return None
    if has_local_tandem_backend(cfg):
        return None

    desc = read_local_descriptor(local_file)
    if desc is not None:
        url = desc["url"]
        token = desc["token"]
        label = desc["label"]
        if not probe_fn(url, token=token):
            return None
    else:
        url = config_mod.norm_url(probe_url)
        token = None
        label = "This Machine (Local Engine)"
        if not probe_fn(url, token=None):
            return None

    bid = DEFAULT_BACKEND_ID
    suffix = 2
    while cfg.backend(bid) is not None:
        bid = f"{DEFAULT_BACKEND_ID}-{suffix}"
        suffix += 1

    doc: dict[str, Any] = {
        "id": bid,
        "kind": "tandemllm",
        "url": url,
        "label": label,
        "enabled": True,
    }
    if token:
        doc["key"] = token
    try:
        created = cfg.create_backend(doc, who="local-autolink")
    except config_mod.ConfigError:
        return None
    return created
