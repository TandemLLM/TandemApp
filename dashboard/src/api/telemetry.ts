// Typed client for the unified TelemetryHub endpoint (`GET /v1/telemetry/live`).

import { apiBase } from './client';
import type { LiveRecent, LiveRequest } from './types';

export type TelemetryRange = '15m' | '1h' | '24h';

export interface SeriesPoint {
  t: number;
  v: number;
}

export interface TelemetrySnapshot {
  ts: number;
  range: TelemetryRange;
  node: string;
  sources: string[];
  inference: {
    decode_tps: number;
    prefill_tps: number;
    active_requests: number;
    queued_requests: number;
    tokens_per_block: number | null;
    draft_acceptance_pct: number | null;
    ttft_p50_s: number | null;
    kv_reuse_pct: number | null;
    verify_round_ms: number | null;
    engine: Record<string, unknown>;
  };
  hardware: {
    mem_used_gib: number | null;
    mem_total_gib: number | null;
    mem_free_gib: number | null;
    mem_weights_gib: number | null;
    mem_kv_gib: number | null;
    mem_cache_gib: number | null;
    mem_other_gib: number | null;
    mem_page_gib: number | null;
    gpu_util_pct: number | null;
    gpu_clock_mhz: number | null;
    gpu_temp_c: number | null;
    gpu_throttle: string | null;
    fan_rpm: number | null;
    nvme_temp_c: number | null;
    power_w: number | null;
    cpu_util_pct: number | null;
    load_1m: number | null;
    mem_bw_gbs: number | null;
    swap_used_gib: number | null;
    disk_free_gb: number | null;
    nvme_io_mbs: number | null;
    link_rtt_ms: number | null;
  };
  requests: LiveRequest[];
  recent: LiveRecent[];
  series: Record<string, SeriesPoint[]>;
}

export async function fetchTelemetry(range: TelemetryRange = '15m', node = 'all'): Promise<TelemetrySnapshot> {
  const q = new URLSearchParams({ range, node });
  const r = await fetch(`${apiBase()}/v1/telemetry/live?${q.toString()}`, {
    cache: 'no-store',
    credentials: 'same-origin',
  });
  if (!r.ok) throw new Error(`telemetry ${r.status}`);
  return (await r.json()) as TelemetrySnapshot;
}
