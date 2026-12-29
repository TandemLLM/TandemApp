"""Unified TelemetryHub (`GET /v1/telemetry/live?range=15m|1h|24h&node=all|<id>`).

Merges live inference and hardware telemetry into one normalized response consumed by every
dashboard tab (Live Cockpit, top-bar readout, Datacenter views):

  1. Co-located / selected TandemLLM engine (`/v1/dashboard/live?follow=0`, `/metrics`,
     `/v1/dashboard/system`) — includes direct-to-engine (:8000) calls and Last 20 Requests.
  2. Fleet controller & TandemNode metrics (`/v1/fleet/*`) when present.
  3. Local host collector (`proxy/hostcollect.py` via NVML/psutil/`/proc`/`nvidia-smi`).
  4. Proxy's own `LiveRegistry` and usage ledger as final fallback.

Also keeps an in-memory rolling ring buffer (up to 24 h) so every metric tile has real
15m / 1h / 24h time-series points with timestamps even on a single-machine local setup
running without TandemNode.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections import deque
from typing import Any

from proxy import dashboard_engine

RANGES: dict[str, int] = {
    "15m": 15 * 60,
    "1h": 60 * 60,
    "24h": 24 * 60 * 60,
}

SERIES_KEYS = (
    "decode_tps",
    "prefill_tps",
    "ttft_p50_s",
    "draft_acceptance_pct",
    "kv_reuse_pct",
    "active_requests",
    "verify_round_ms",
    "stream_ok_pct",
    "gpu_util_pct",
    "gpu_temp_c",
    "fan_rpm",
    "power_w",
    "cpu_util_pct",
    "mem_bw_gbs",
    "nvme_io_mbs",
    "link_rtt_ms",
)

_PROM_NUM_RE = re.compile(
    r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{[^}]*\})?\s+([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)"
)


def parse_engine_metrics(prom_text: str | None) -> dict[str, float | None]:
    """Extract key live inference health figures from Prometheus `/metrics` text."""
    out: dict[str, float | None] = {
        "tokens_per_block": None,
        "draft_acceptance_pct": None,
        "ttft_p50_s": None,
    }
    if not prom_text:
        return out
    draft_total = None
    accept_total = None
    ttft_sum = None
    ttft_count = None
    for raw in prom_text.splitlines():
        ln = raw.strip()
        if not ln or ln.startswith("#"):
            continue
        m = _PROM_NUM_RE.match(ln)
        if not m:
            continue
        name, val_s = m.group(1), m.group(2)
        try:
            val = float(val_s)
        except ValueError:
            continue
        if name == "qse_spec_accept_per_block":
            out["tokens_per_block"] = round(val, 2)
        elif name == "qse_spec_decode_num_draft_tokens_total":
            draft_total = (draft_total or 0.0) + val
        elif name == "qse_spec_decode_num_accepted_tokens_total":
            accept_total = (accept_total or 0.0) + val
        elif name == "qse_time_to_first_token_seconds_sum":
            ttft_sum = (ttft_sum or 0.0) + val
        elif name == "qse_time_to_first_token_seconds_count":
            ttft_count = (ttft_count or 0.0) + val
    if draft_total and draft_total > 0 and accept_total is not None:
        out["draft_acceptance_pct"] = round(min(100.0, max(0.0, (accept_total / draft_total) * 100.0)), 1)
    if ttft_count and ttft_count > 0 and ttft_sum is not None:
        out["ttft_p50_s"] = round(ttft_sum / ttft_count, 3)
    return out


class TelemetryRing:
    """Thread-safe 24-hour rolling ring buffer for per-metric sparklines."""

    def __init__(self, max_points: int = 2880, min_interval_s: float = 5.0) -> None:
        self._lock = threading.Lock()
        self._max_points = max_points
        self._min_interval_s = min_interval_s
        self._last_ts: dict[str, float] = {}
        self._buf: dict[str, deque[tuple[float, dict[str, float | None]]]] = {}

    def record(self, scope: str, point: dict[str, float | None], now: float | None = None) -> None:
        ts = time.time() if now is None else now
        with self._lock:
            last = self._last_ts.get(scope, 0.0)
            dq = self._buf.setdefault(scope, deque(maxlen=self._max_points))
            if ts - last < self._min_interval_s and dq:
                dq[-1] = (ts, point)
            else:
                dq.append((ts, point))
                self._last_ts[scope] = ts

    def series(self, scope: str, range_key: str, *, max_out: int = 32, now: float | None = None) -> dict[str, list[dict[str, Any]]]:
        ts_now = time.time() if now is None else now
        window = RANGES.get(range_key, RANGES["15m"])
        cutoff = ts_now - window
        with self._lock:
            raw = [item for item in self._buf.get(scope, ()) if item[0] >= cutoff]
        if len(raw) > max_out:
            step = (len(raw) - 1) / (max_out - 1)
            raw = [raw[int(round(i * step))] for i in range(max_out)]
        out: dict[str, list[dict[str, Any]]] = {k: [] for k in SERIES_KEYS}
        for t, pt in raw:
            for k in SERIES_KEYS:
                v = pt.get(k)
                if v is not None:
                    out[k].append({"t": round(t, 1), "v": round(v, 3)})
        return out

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()
            self._last_ts.clear()


HUB_RING = TelemetryRing()


def _extract_host_hw(sys_doc: dict | None) -> dict[str, Any]:
    """Normalize GPU, memory, CPU, disk, and thermal figures from `/v1/dashboard/system`."""
    hw: dict[str, Any] = {
        "mem_used_gib": None,
        "mem_total_gib": None,
        "mem_free_gib": None,
        "mem_weights_gib": None,
        "mem_kv_gib": None,
        "mem_cache_gib": None,
        "mem_other_gib": None,
        "mem_page_gib": None,
        "gpu_util_pct": None,
        "gpu_clock_mhz": None,
        "gpu_temp_c": None,
        "gpu_throttle": "None",
        "fan_rpm": None,
        "nvme_temp_c": None,
        "power_w": None,
        "cpu_util_pct": None,
        "load_1m": None,
        "mem_bw_gbs": None,
        "swap_used_gib": None,
        "disk_free_gb": None,
        "nvme_io_mbs": None,
    }
    if not isinstance(sys_doc, dict):
        return hw

    gib = 1024 ** 3
    gb = 1000 ** 3

    mem = sys_doc.get("memory") or {}
    if isinstance(mem, dict):
        tot = mem.get("total_bytes") or mem.get("total")
        used = mem.get("used_bytes") or mem.get("used")
        avail = mem.get("available_bytes") or mem.get("available")
        if isinstance(tot, (int, float)) and tot > 0:
            hw["mem_total_gib"] = round(tot / gib, 1)
        if isinstance(used, (int, float)):
            hw["mem_used_gib"] = round(used / gib, 1)
        if isinstance(avail, (int, float)):
            hw["mem_free_gib"] = round(avail / gib, 1)
        elif hw["mem_total_gib"] is not None and hw["mem_used_gib"] is not None:
            hw["mem_free_gib"] = round(max(0.0, hw["mem_total_gib"] - hw["mem_used_gib"]), 1)
        for src_k, dst_k in (
            ("weights_bytes", "mem_weights_gib"),
            ("kv_bytes", "mem_kv_gib"),
            ("cache_bytes", "mem_cache_gib"),
            ("other_bytes", "mem_other_gib"),
            ("page_cache_bytes", "mem_page_gib"),
        ):
            v = mem.get(src_k)
            if isinstance(v, (int, float)):
                hw[dst_k] = round(v / gib, 1)

    hosts = sys_doc.get("hosts")
    host0 = hosts[0] if isinstance(hosts, list) and hosts and isinstance(hosts[0], dict) else None
    if host0:
        hmem = host0.get("memory") or {}
        if hw["mem_total_gib"] is None and isinstance(hmem.get("total"), (int, float)):
            hw["mem_total_gib"] = round(hmem["total"] / gib, 1)
        if hw["mem_used_gib"] is None and isinstance(hmem.get("used"), (int, float)):
            hw["mem_used_gib"] = round(hmem["used"] / gib, 1)
        if hw["mem_free_gib"] is None and isinstance(hmem.get("available"), (int, float)):
            hw["mem_free_gib"] = round(hmem["available"] / gib, 1)
        swap = hmem.get("swap_used")
        if isinstance(swap, (int, float)):
            hw["swap_used_gib"] = round(swap / gib, 2)

        hcpu = host0.get("cpu") or {}
        if isinstance(hcpu.get("utilization"), (int, float)):
            hw["cpu_util_pct"] = round(hcpu["utilization"], 1)
        load = hcpu.get("load")
        if isinstance(load, (list, tuple)) and load and isinstance(load[0], (int, float)):
            hw["load_1m"] = round(load[0], 2)

        gpus = host0.get("gpus")
        if isinstance(gpus, list) and gpus and isinstance(gpus[0], dict):
            g0 = gpus[0]
            if isinstance(g0.get("utilization"), (int, float)):
                hw["gpu_util_pct"] = round(g0["utilization"], 1)
            if isinstance(g0.get("temperature_c"), (int, float)):
                hw["gpu_temp_c"] = round(g0["temperature_c"], 1)
            if isinstance(g0.get("power_w"), (int, float)):
                hw["power_w"] = round(g0["power_w"], 1)
            if isinstance(g0.get("sm_clock_mhz"), (int, float)):
                hw["gpu_clock_mhz"] = int(round(g0["sm_clock_mhz"]))
            if isinstance(g0.get("fan_rpm"), (int, float)):
                hw["fan_rpm"] = int(round(g0["fan_rpm"]))

        fs = host0.get("fs")
        if isinstance(fs, list) and fs and isinstance(fs[0], dict):
            free_b = fs[0].get("free")
            if isinstance(free_b, (int, float)):
                hw["disk_free_gb"] = int(round(free_b / gb))

        disks = host0.get("disks")
        if isinstance(disks, list) and disks:
            io_bps = sum(
                (d.get("read_bps") or 0) + (d.get("write_bps") or 0)
                for d in disks if isinstance(d, dict)
            )
            if io_bps > 0:
                hw["nvme_io_mbs"] = round(io_bps / (1024 * 1024), 1)

    gpu_blk = sys_doc.get("gpu") or {}
    if isinstance(gpu_blk, dict):
        if hw["gpu_util_pct"] is None and isinstance(gpu_blk.get("utilization_pct"), (int, float)):
            hw["gpu_util_pct"] = round(gpu_blk["utilization_pct"], 1)
        if hw["gpu_temp_c"] is None and isinstance(gpu_blk.get("temperature_c"), (int, float)):
            hw["gpu_temp_c"] = round(gpu_blk["temperature_c"], 1)
        if hw["power_w"] is None and isinstance(gpu_blk.get("power_w"), (int, float)):
            hw["power_w"] = round(gpu_blk["power_w"], 1)

    return hw


def snapshot(state: dict, *, range_key: str = "15m", node: str = "all",
             ring: TelemetryRing | None = None) -> dict[str, Any]:
    """Assemble a unified TelemetryHub snapshot across engine, fleet, and local host sources."""
    if range_key not in RANGES:
        range_key = "15m"
    ring = HUB_RING if ring is None else ring
    svc = state.get("svc")
    fleet = state.get("fleet")
    t0 = time.monotonic()

    sources: list[str] = []

    # 1. Live inference snapshot (prefer bridged TandemLLM engine, fallback to proxy LiveRegistry)
    live_doc: dict[str, Any] = {}
    if svc is not None:
        raw_live = dashboard_engine.fetch_live_snapshot(svc, fleet)
        if raw_live is not None:
            try:
                live_doc = json.loads(raw_live)
                sources.append("engine_live")
            except ValueError:
                live_doc = {}
    if not live_doc and state.get("live") is not None:
        live_doc = state["live"].snapshot()
        sources.append("proxy_live")

    # 2. Engine Prometheus /metrics (TTFT, tokens/block, draft acceptance)
    prom_text = dashboard_engine.fetch_metrics(svc, fleet) if svc is not None else None
    if prom_text:
        sources.append("engine_metrics")
    prom_vals = parse_engine_metrics(prom_text)

    # 3. System snapshot (prefer bridged TandemLLM engine, merge proxy hostcollect hosts)
    sys_doc: dict[str, Any] | None = None
    if svc is not None:
        sys_doc = dashboard_engine.fetch_system_snapshot(svc, fleet)
        if sys_doc is not None:
            sources.append("engine_system")
    proxy_sys: dict[str, Any] | None = None
    api = state.get("dashboard_api")
    if api is not None:
        try:
            proxy_sys = api.system()
        except Exception:                                            # noqa: BLE001
            proxy_sys = None
    if sys_doc is None:
        sys_doc = proxy_sys
        if proxy_sys is not None:
            sources.append("proxy_system")
    elif proxy_sys and not sys_doc.get("hosts") and proxy_sys.get("hosts"):
        sys_doc = dict(sys_doc, hosts=proxy_sys["hosts"])
        sources.append("local_host")

    link_rtt_ms = round((time.monotonic() - t0) * 1000.0, 2)
    hw = _extract_host_hw(sys_doc)

    now_blk = live_doc.get("now") or {}
    counts = live_doc.get("counts") or {}
    decode_tps = float(now_blk.get("decode_tps") or 0.0)
    prefill_tps = float(now_blk.get("prefill_tps") or 0.0)
    active_req = int(counts.get("active") or counts.get("running") or len(live_doc.get("requests") or []))
    queued_req = int(counts.get("queued") or 0)

    # Extract verify round ms & KV reuse from engine block when available
    eng_blk = live_doc.get("engine") or {}
    verify_ms = eng_blk.get("round_ms") if isinstance(eng_blk, dict) else None
    kv_reuse_pct = None
    reqs = live_doc.get("requests") or []
    recent = live_doc.get("recent") or []
    cached_sum = 0
    prompt_sum = 0
    for item in (*reqs, *recent):
        if isinstance(item, dict):
            pt = item.get("prompt_tokens")
            ct = item.get("cached_tokens")
            if isinstance(pt, (int, float)) and pt > 0 and isinstance(ct, (int, float)):
                prompt_sum += pt
                cached_sum += ct
    if prompt_sum > 0:
        kv_reuse_pct = round(min(100.0, (cached_sum / prompt_sum) * 100.0), 1)

    sample = {
        "decode_tps": decode_tps,
        "prefill_tps": prefill_tps,
        "ttft_p50_s": prom_vals["ttft_p50_s"],
        "draft_acceptance_pct": prom_vals["draft_acceptance_pct"],
        "kv_reuse_pct": kv_reuse_pct,
        "active_requests": float(active_req),
        "verify_round_ms": float(verify_ms) if isinstance(verify_ms, (int, float)) else None,
        "stream_ok_pct": 100.0,
        "gpu_util_pct": hw["gpu_util_pct"],
        "gpu_temp_c": hw["gpu_temp_c"],
        "fan_rpm": float(hw["fan_rpm"]) if hw["fan_rpm"] is not None else None,
        "power_w": hw["power_w"],
        "cpu_util_pct": hw["cpu_util_pct"],
        "mem_bw_gbs": hw["mem_bw_gbs"],
        "nvme_io_mbs": hw["nvme_io_mbs"],
        "link_rtt_ms": link_rtt_ms,
    }
    scope_key = node or "all"
    ring.record(scope_key, sample)

    return {
        "ts": round(time.time(), 1),
        "range": range_key,
        "node": scope_key,
        "sources": sources,
        "inference": {
            "decode_tps": round(decode_tps, 1),
            "prefill_tps": round(prefill_tps, 1),
            "active_requests": active_req,
            "queued_requests": queued_req,
            "tokens_per_block": prom_vals["tokens_per_block"],
            "draft_acceptance_pct": prom_vals["draft_acceptance_pct"],
            "ttft_p50_s": prom_vals["ttft_p50_s"],
            "kv_reuse_pct": kv_reuse_pct,
            "verify_round_ms": verify_ms,
            "engine": eng_blk if isinstance(eng_blk, dict) else {},
        },
        "hardware": {
            **hw,
            "link_rtt_ms": link_rtt_ms,
        },
        "requests": reqs,
        "recent": recent,
        "series": ring.series(scope_key, range_key),
    }
