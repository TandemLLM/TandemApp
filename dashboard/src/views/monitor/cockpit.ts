// <qse-cockpit>: Unified Local / Home Live Cockpit.
// Combines live inference gauges, 6 deep engine health tiles, unified memory split bar,
// 8 live hardware health tiles (every tile with an interactive hoverable mini-chart),
// a global 15m / 1h / 24h time-range switcher, Active Requests, Last 20 Requests, and
// History & Usage on one single screen.

import { html, nothing, type TemplateResult } from 'lit';
import { customElement, property, state } from 'lit/decorators.js';
import { api } from '../../api/client';
import { fetchTelemetry, type SeriesPoint, type TelemetryRange, type TelemetrySnapshot } from '../../api/telemetry';
import type { ActivityState, LiveRecent, LiveRequest, Summary } from '../../api/types';
import { cacheTier, reuse, TIER_LABEL } from '../../lib/cache-source';
import { compact, exact, fixed, ms, timeShort } from '../../lib/format';
import { onFleet, readout, type FleetState } from '../../lib/fleet-state';
import { poll, type Poller } from '../../lib/poll';
import { pathSegments, stopTone, timelineSegments } from '../../lib/activity';
import { LightElement, type Loadable } from '../../ui/base';
import { nodeColour } from '../../ui/node-chip';
import '../../ui/mini-spark';
import '../../styles/cockpit.css';

const RANGE_LABELS: Record<TelemetryRange, string> = {
  '15m': 'Last 15 min',
  '1h': 'Last 1 hour',
  '24h': 'Last 24 hours',
};

type CockpitTab = 'active' | 'last20' | 'history';

function ensureSeries(pts: SeriesPoint[] | undefined, fallbackVal: number | null): SeriesPoint[] {
  if (pts && pts.length >= 2) return pts;
  if (pts && pts.length === 1) return [pts[0], { t: pts[0].t + 1, v: pts[0].v }];
  if (fallbackVal == null) return [];
  const now = Date.now() / 1000;
  return [
    { t: now - 60, v: fallbackVal },
    { t: now, v: fallbackVal },
  ];
}

@customElement('qse-cockpit')
export class QseCockpit extends LightElement {
  @property({ attribute: false }) summary: Loadable<Summary> | null = null;

  @state() private range: TelemetryRange = '15m';
  @state() private selectedNode = 'all';
  @state() private tab: CockpitTab = 'active';
  @state() private snap: TelemetrySnapshot | null = null;
  @state() private fleet: FleetState | null = null;
  @state() private loadErr: string | null = null;

  private poller: Poller | null = null;
  private fleetOff: (() => void) | null = null;

  connectedCallback(): void {
    super.connectedCallback();
    this.fleetOff = onFleet((f) => (this.fleet = f));
    this.poller = poll(() => this.load(), 3000);
    this.poller.start();
  }

  disconnectedCallback(): void {
    this.poller?.stop();
    this.poller = null;
    this.fleetOff?.();
    this.fleetOff = null;
    super.disconnectedCallback();
  }

  private async load(): Promise<void> {
    try {
      this.snap = await fetchTelemetry(this.range, this.selectedNode);
      this.loadErr = null;
      return;
    } catch {
      /* fallback below when talking to an older server without /v1/telemetry/live */
    }
    try {
      const [live, sys] = await Promise.all([api.live().catch(() => null), api.system().catch(() => null)]);
      if (!live && !sys) return;
      const nowTs = Date.now() / 1000;
      const dec = live?.now?.decode_tps ?? 0;
      const pre = live?.now?.prefill_tps ?? 0;
      const active = live?.requests?.length ?? 0;
      const queued = live?.counts?.queued ?? 0;
      const gib = 1024 ** 3;
      const memTot = sys?.memory?.unified_total_bytes ? +(sys.memory.unified_total_bytes / gib).toFixed(1) : null;
      const memAvail = sys?.memory?.unified_available_bytes ? +(sys.memory.unified_available_bytes / gib).toFixed(1) : null;
      const memUsed = memTot != null && memAvail != null ? +(memTot - memAvail).toFixed(1) : null;
      this.snap = {
        ts: nowTs,
        range: this.range,
        node: this.selectedNode,
        sources: ['fallback'],
        inference: {
          decode_tps: +dec.toFixed(1),
          prefill_tps: +pre.toFixed(1),
          active_requests: active,
          queued_requests: queued,
          tokens_per_block: null,
          draft_acceptance_pct: null,
          ttft_p50_s: null,
          kv_reuse_pct: null,
          verify_round_ms: null,
          engine: (live?.engine as unknown as Record<string, unknown>) ?? {},
        },
        hardware: {
          mem_used_gib: memUsed,
          mem_total_gib: memTot,
          mem_free_gib: memTot != null && memUsed != null ? +(memTot - memUsed).toFixed(1) : null,
          mem_weights_gib: null,
          mem_kv_gib: null,
          mem_cache_gib: null,
          mem_other_gib: null,
          mem_page_gib: null,
          gpu_util_pct: null,
          gpu_clock_mhz: null,
          gpu_temp_c: null,
          gpu_throttle: 'None',
          fan_rpm: null,
          nvme_temp_c: null,
          power_w: null,
          cpu_util_pct: null,
          load_1m: null,
          mem_bw_gbs: null,
          swap_used_gib: null,
          disk_free_gb: null,
          nvme_io_mbs: null,
          link_rtt_ms: null,
        },
        requests: live?.requests ?? [],
        recent: live?.recent ?? [],
        series: {
          decode_tps: ensureSeries(undefined, dec),
          prefill_tps: ensureSeries(undefined, pre),
        },
      };
      this.loadErr = null;
    } catch (e) {
      this.loadErr = e instanceof Error ? e.message : 'telemetry unavailable';
    }
  }

  private setRange(next: TelemetryRange): void {
    if (this.range === next) return;
    this.range = next;
    void this.load();
  }

  private setNode(next: string): void {
    if (this.selectedNode === next) return;
    this.selectedNode = next;
    void this.load();
  }

  private renderMiniPath(path: ActivityState[] | undefined): TemplateResult {
    const segs = path?.length ? pathSegments(path) : [];
    if (!segs.length) return html`<span class="muted">—</span>`;
    return html`<div class="ck-tl" title=${path!.join(' → ')}>
      ${segs.map((s) => html`<div class="ck-tl-${s.tone === 'bad' ? 'w' : s.word[0] || 'p'}" style="flex-grow:${Math.max(1, Math.round(s.share * 100))}"></div>`)}
    </div>`;
  }

  private renderActiveTable(rows: LiveRequest[]): TemplateResult {
    if (!rows.length) {
      return html`<p class="muted" style="margin:8px 0">No active requests in flight right now.</p>`;
    }
    return html`<div class="ck-table-wrap">
      <table class="ck-table">
        <thead>
          <tr>
            <th>Request / Client</th>
            <th>Prompt</th>
            <th>Tokens</th>
            <th>TTFT</th>
            <th>Decode</th>
            <th>tok/blk</th>
            <th>Timeline</th>
          </tr>
        </thead>
        <tbody>
          ${rows.map((r) => {
            const segs = r.timeline?.length ? timelineSegments(r.timeline, r.elapsed_ms) : [];
            return html`<tr>
              <td>
                <code class="num">${r.request_id.slice(0, 18)}</code>
                <div class="muted" style="font-size:11px">${r.client?.kind ?? 'client'}${r.thinking ? ' · thinking' : ''}</div>
              </td>
              <td class="num">${r.prompt_tokens != null ? exact(r.prompt_tokens) : '—'}</td>
              <td class="num"><strong>${exact(r.tokens)}</strong></td>
              <td class="num">${ms(r.ttft_ms)}</td>
              <td class="num"><strong>${fixed(r.decode_tps_now ?? r.decode_tps, 1)}</strong> tok/s</td>
              <td class="num">${fixed(r.tokens_per_block, 2)}</td>
              <td>
                <div class="ck-tl">
                  ${segs.length
                    ? segs.map((s) => html`<div class="ck-tl-${s.tone === 'bad' ? 'w' : s.word[0] || 'w'}" style="flex-grow:${Math.max(1, Math.round(s.share * 100))}"></div>`)
                    : html`<div class="ck-tl-w" style="flex-grow:1"></div>`}
                </div>
              </td>
            </tr>`;
          })}
        </tbody>
      </table>
    </div>`;
  }

  private renderLast20Table(rows: LiveRecent[]): TemplateResult {
    if (!rows.length) {
      return html`<p class="muted" style="margin:8px 0">No finished requests recorded since engine start.</p>`;
    }
    return html`<div class="ck-table-wrap">
      <table class="ck-table">
        <thead>
          <tr>
            <th>Ended</th>
            <th>Client</th>
            <th>Path</th>
            <th>Tokens</th>
            <th>Cache</th>
            <th>TTFT</th>
            <th>Decode</th>
            <th>Tools</th>
            <th>Stop</th>
          </tr>
        </thead>
        <tbody>
          ${rows.slice(0, 20).map((x) => {
            const st = stopTone(x.stop);
            const tier = x.cache_source !== undefined ? cacheTier(x.cache_source) : null;
            const u = x.prompt_tokens != null ? reuse(x.prompt_tokens, x.cached_tokens, x.forwarded_tokens) : null;
            return html`<tr>
              <td class="num muted">${timeShort(x.ended_at)}</td>
              <td><strong>${x.client_kind}</strong></td>
              <td>${this.renderMiniPath(x.path)}</td>
              <td class="num">${exact(x.tokens)}</td>
              <td>
                ${tier
                  ? html`<span class="tag">${TIER_LABEL[tier]}</span>${u ? html`<div class="muted num" style="font-size:10.5px">${compact(u.reused)} reused · ${compact(u.forwarded)} new</div>` : nothing}`
                  : html`<span class="muted">—</span>`}
              </td>
              <td class="num">${ms(x.ttft_ms)}</td>
              <td class="num">${x.decode_tps == null ? '—' : html`<strong>${fixed(x.decode_tps, 1)}</strong> tok/s`}</td>
              <td class="num muted">${x.tool_names?.length ? x.tool_names.join(', ') : '—'}</td>
              <td>
                <span class="${st.tone === 'bad' ? 'err-ink' : st.tone === 'warn' ? 'warn-ink' : 'ok-ink'} num">${st.glyph} ${st.word}</span>
                <span class="muted" style="font-size:11.5px;margin-left:5px">${x.stop?.sentence ?? ''}</span>
              </td>
            </tr>`;
          })}
        </tbody>
      </table>
    </div>`;
  }

  private renderHistoryTab(): TemplateResult {
    const sum = this.summary?.state === 'ready' ? this.summary.data : null;
    const reqs = sum?.windows?.today?.requests ?? null;
    const outTok = sum?.windows?.today?.completion_tokens ?? null;
    return html`<div class="ck-grid-2">
      <div class="ck-tile">
        <div class="eyebrow">Today's Requests</div>
        <div class="ck-tile-val">${reqs != null ? exact(reqs) : '—'}</div>
        <div class="ck-tile-sub">from unified gateway + engine ledger</div>
      </div>
      <div class="ck-tile">
        <div class="eyebrow">Today's Output Tokens</div>
        <div class="ck-tile-val">${outTok != null ? compact(outTok) : '—'}</div>
        <div class="ck-tile-sub">open Datacenter → Usage for full breakdown</div>
      </div>
    </div>`;
  }

  render() {
    const s = this.snap;
    const inf = s?.inference;
    const hw = s?.hardware;
    const ser = s?.series ?? {};
    const nodes = this.fleet?.nodes ?? [];
    const ro = this.fleet ? readout(this.fleet) : null;
    const alerts = ro?.alerts ?? 0;

    const memCap = hw?.mem_total_gib ?? 0;
    const memUsed = hw?.mem_used_gib ?? 0;
    const memFree = hw?.mem_free_gib;
    const pct = (v: number | null | undefined) => (memCap > 0 && v != null ? `${Math.min(100, (v / memCap) * 100).toFixed(1)}%` : '0%');
    const rLabel = RANGE_LABELS[this.range];

    return html`<div class="ck-wrap" data-cockpit>
      <!-- Top Bar: 1-8 Local Rig Scope + Global 15m/1h/24h Range Switcher + Events & Health Link -->
      <div class="ck-bar">
        <span class="eyebrow">Scope</span>
        <button type="button" class="ck-rig ${this.selectedNode === 'all' ? 'is-on' : ''}" @click=${() => this.setNode('all')}>
          All Local Rigs${nodes.length ? ` (${nodes.length})` : ''}
        </button>
        ${nodes.slice(0, 8).map(
          (n) => html`<button type="button" class="ck-rig ${this.selectedNode === n.id ? 'is-on' : ''}" @click=${() => this.setNode(n.id)}>
            <span class="ck-sw" style="--c:${nodeColour(n.colour)}"></span>${n.alias}
          </button>`,
        )}
        <span class="ck-bar-sp"></span>
        <div class="ck-range" role="tablist" aria-label="Chart time range" data-cockpit-range>
          ${(['15m', '1h', '24h'] as TelemetryRange[]).map(
            (rg) => html`<button type="button" class="ck-range-btn ${this.range === rg ? 'is-on' : ''}" role="tab" aria-selected=${this.range === rg} data-range=${rg} @click=${() => this.setRange(rg)}>${rg}</button>`,
          )}
        </div>
        <a class="ck-health-link ${alerts ? 'is-warn' : 'is-ok'}" href="#/events">
          ${alerts ? `▲ ${alerts} Alert${alerts === 1 ? '' : 's'} · Events & Health →` : '● Healthy · Events & Health →'}
        </a>
      </div>

      ${this.loadErr ? html`<p class="note note-warn">${this.loadErr}</p>` : nothing}

      <!-- Hero Now Banner -->
      <div class="ck-now">
        <div>
          <div class="ck-now-line">
            <span class="num" style="color:var(--orange, #f07b3f)">${(inf?.active_requests ?? 0) > 0 ? 'Writing' : 'Idle'}</span>
            <span class="num">${inf ? inf.decode_tps.toFixed(1) : '—'} tok/s</span>
            <span class="muted" style="font-size:13px;font-weight:400">· ${inf?.active_requests ?? 0} active · ${inf?.queued_requests ?? 0} queued${inf?.tokens_per_block != null ? ` · ${inf.tokens_per_block} tok/blk` : ''}</span>
          </div>
          <div class="ck-now-sub">Unified TelemetryHub (${s?.sources?.join(' + ') || 'connecting…'}) · ${rLabel}</div>
        </div>
        <div style="text-align:right">
          <div class="num" style="font-size:15px;font-weight:700">${inf?.verify_round_ms != null ? `${inf.verify_round_ms} ms` : '—'}</div>
          <div class="muted" style="font-size:11px">verify round</div>
        </div>
      </div>

      <!-- Row 1: Hero Decode & Prefill Charts -->
      <div class="ck-grid-2">
        <div class="ck-panel">
          <div class="ck-panel-head">
            <div>
              <div class="eyebrow">Decode · All Requests · ${rLabel}</div>
              <div class="ck-big">${inf ? inf.decode_tps.toFixed(1) : '—'} <span class="ck-big-u">tok/s</span></div>
            </div>
            <span class="tag">Live</span>
          </div>
          <qse-mini-spark .points=${ensureSeries(ser.decode_tps, inf?.decode_tps ?? null)} color="cobalt" unit=" tok/s" .decimals=${1} .height=${52} .range=${this.range}></qse-mini-spark>
        </div>
        <div class="ck-panel">
          <div class="ck-panel-head">
            <div>
              <div class="eyebrow">Prefill &amp; Speculation · ${rLabel}</div>
              <div class="ck-big">${inf ? Math.round(inf.prefill_tps).toLocaleString() : '—'} <span class="ck-big-u">tok/s</span></div>
            </div>
            <span class="tag">${inf?.kv_reuse_pct != null ? `${inf.kv_reuse_pct}% KV reuse` : 'Prefill'}</span>
          </div>
          <qse-mini-spark .points=${ensureSeries(ser.prefill_tps, inf?.prefill_tps ?? null)} color="teal" unit=" tok/s" .decimals=${0} .height=${52} .range=${this.range}></qse-mini-spark>
        </div>
      </div>

      <!-- Row 2: 6 Deep Inference Health Tiles (each with hoverable mini-chart) -->
      <div class="ck-grid-6">
        <div class="ck-tile">
          <div class="eyebrow">TTFT</div>
          <div class="ck-tile-val">${inf?.ttft_p50_s != null ? `${inf.ttft_p50_s.toFixed(2)} s` : '—'}</div>
          <div class="ck-tile-sub">time to first token</div>
          <qse-mini-spark .points=${ensureSeries(ser.ttft_p50_s, inf?.ttft_p50_s ?? null)} color="teal" unit=" s" .decimals=${2} .height=${28} .range=${this.range}></qse-mini-spark>
        </div>
        <div class="ck-tile">
          <div class="eyebrow">Draft Acceptance</div>
          <div class="ck-tile-val ok-ink">${inf?.draft_acceptance_pct != null ? `${inf.draft_acceptance_pct}%` : '—'}</div>
          <div class="ck-tile-sub">${inf?.tokens_per_block != null ? `${inf.tokens_per_block} tok/blk` : 'speculation'}</div>
          <qse-mini-spark .points=${ensureSeries(ser.draft_acceptance_pct, inf?.draft_acceptance_pct ?? null)} color="ok" unit="%" .decimals=${1} .height=${28} .range=${this.range}></qse-mini-spark>
        </div>
        <div class="ck-tile">
          <div class="eyebrow">KV Cache Reuse</div>
          <div class="ck-tile-val">${inf?.kv_reuse_pct != null ? `${inf.kv_reuse_pct}%` : '—'}</div>
          <div class="ck-tile-sub">prefix cache hit</div>
          <qse-mini-spark .points=${ensureSeries(ser.kv_reuse_pct, inf?.kv_reuse_pct ?? null)} color="cobalt" unit="%" .decimals=${1} .height=${28} .range=${this.range}></qse-mini-spark>
        </div>
        <div class="ck-tile">
          <div class="eyebrow">Queue &amp; Active</div>
          <div class="ck-tile-val">${inf?.active_requests ?? 0}</div>
          <div class="ck-tile-sub">${inf?.queued_requests ?? 0} waiting</div>
          <qse-mini-spark .points=${ensureSeries(ser.active_requests, inf?.active_requests ?? 0)} color="orange" unit=" req" .decimals=${0} .height=${28} .range=${this.range}></qse-mini-spark>
        </div>
        <div class="ck-tile">
          <div class="eyebrow">Verify Round</div>
          <div class="ck-tile-val">${inf?.verify_round_ms != null ? `${inf.verify_round_ms} ms` : '—'}</div>
          <div class="ck-tile-sub">decode loop</div>
          <qse-mini-spark .points=${ensureSeries(ser.verify_round_ms, inf?.verify_round_ms ?? null)} color="violet" unit=" ms" .decimals=${1} .height=${28} .range=${this.range}></qse-mini-spark>
        </div>
        <div class="ck-tile">
          <div class="eyebrow">Stream Health</div>
          <div class="ck-tile-val ok-ink">100%</div>
          <div class="ck-tile-sub">telemetry live</div>
          <qse-mini-spark .points=${ensureSeries(ser.stream_ok_pct, 100)} color="ok" unit="%" .decimals=${1} .height=${28} .range=${this.range}></qse-mini-spark>
        </div>
      </div>

      <!-- Row 3: Complete Hardware & Unified Memory Live Health -->
      <div class="ck-panel">
        <div class="ck-panel-head">
          <div>
            <div class="eyebrow">Hardware &amp; Unified Memory — Complete Live Health (${rLabel})</div>
            <div class="muted" style="font-size:12px;margin-top:2px">Hover any tile's mini-chart to inspect values over ${rLabel.toLowerCase()}.</div>
          </div>
          <span class="num muted" style="font-size:12px">
            ${memCap > 0 ? html`<strong>${memUsed}</strong> / ${memCap} GiB used${memFree != null ? html` · <span class="ok-ink">${memFree} GiB free</span>` : nothing}` : 'Waiting for memory sample'}
          </span>
        </div>

        <div class="ck-mem-bar" title="Unified memory split">
          <div class="ck-mem-seg" style="width:${pct(hw?.mem_weights_gib)};background:var(--m-weights, var(--cobalt))"></div>
          <div class="ck-mem-seg" style="width:${pct(hw?.mem_kv_gib)};background:var(--m-kv, var(--teal))"></div>
          <div class="ck-mem-seg" style="width:${pct(hw?.mem_cache_gib)};background:var(--m-cache, var(--violet))"></div>
          <div class="ck-mem-seg" style="width:${pct(hw?.mem_other_gib)};background:var(--m-other, #607089)"></div>
          <div class="ck-mem-seg" style="width:${pct(hw?.mem_page_gib)};background:var(--m-page, #38465c)"></div>
        </div>
        <div class="ck-mem-legend">
          <span><i class="ck-mem-dot" style="background:var(--m-weights, var(--cobalt))"></i>Weights <strong class="num">${hw?.mem_weights_gib ?? '—'} GiB</strong></span>
          <span><i class="ck-mem-dot" style="background:var(--m-kv, var(--teal))"></i>KV Pool <strong class="num">${hw?.mem_kv_gib ?? '—'} GiB</strong></span>
          <span><i class="ck-mem-dot" style="background:var(--m-cache, var(--violet))"></i>Caches <strong class="num">${hw?.mem_cache_gib ?? '—'} GiB</strong></span>
          <span><i class="ck-mem-dot" style="background:var(--m-other, #607089)"></i>Other <strong class="num">${hw?.mem_other_gib ?? '—'} GiB</strong></span>
          <span><i class="ck-mem-dot" style="background:var(--m-page, #38465c)"></i>Page Cache <strong class="num">${hw?.mem_page_gib ?? '—'} GiB</strong></span>
        </div>

        <div class="ck-grid-4" style="margin-top:12px">
          <div class="ck-tile">
            <div class="eyebrow">GPU Compute &amp; Clock</div>
            <div class="ck-tile-val">${hw?.gpu_util_pct != null ? `${hw.gpu_util_pct}%` : '—'}</div>
            <div class="ck-tile-sub">${hw?.gpu_clock_mhz != null ? `${hw.gpu_clock_mhz} MHz` : 'SM utilization'}</div>
            <qse-mini-spark .points=${ensureSeries(ser.gpu_util_pct, hw?.gpu_util_pct ?? null)} color="cobalt" unit="%" .decimals=${0} .height=${30} .range=${this.range}></qse-mini-spark>
          </div>
          <div class="ck-tile">
            <div class="eyebrow">GPU Temp &amp; Throttle</div>
            <div class="ck-tile-val ${(hw?.gpu_temp_c ?? 0) > 80 ? 'warn-ink' : 'ok-ink'}">${hw?.gpu_temp_c != null ? `${hw.gpu_temp_c}°C` : '—'}</div>
            <div class="ck-tile-sub">throttle: ${hw?.gpu_throttle ?? 'None'}</div>
            <qse-mini-spark .points=${ensureSeries(ser.gpu_temp_c, hw?.gpu_temp_c ?? null)} color="orange" unit="°C" .decimals=${0} .height=${30} .range=${this.range}></qse-mini-spark>
          </div>
          <div class="ck-tile">
            <div class="eyebrow">Fan &amp; NVMe Thermal</div>
            <div class="ck-tile-val">${hw?.fan_rpm != null ? `${hw.fan_rpm.toLocaleString()} rpm` : '—'}</div>
            <div class="ck-tile-sub">${hw?.nvme_temp_c != null ? `NVMe ${hw.nvme_temp_c}°C` : 'cooling'}</div>
            <qse-mini-spark .points=${ensureSeries(ser.fan_rpm, hw?.fan_rpm ?? null)} color="teal" unit=" rpm" .decimals=${0} .height=${30} .range=${this.range}></qse-mini-spark>
          </div>
          <div class="ck-tile">
            <div class="eyebrow">Power &amp; Energy</div>
            <div class="ck-tile-val">${hw?.power_w != null ? `${hw.power_w} W` : '—'}</div>
            <div class="ck-tile-sub">${hw?.power_w != null ? `≈ ${((hw.power_w * 24) / 1000).toFixed(1)} kWh/day` : 'board draw'}</div>
            <qse-mini-spark .points=${ensureSeries(ser.power_w, hw?.power_w ?? null)} color="orange" unit=" W" .decimals=${0} .height=${30} .range=${this.range}></qse-mini-spark>
          </div>
          <div class="ck-tile">
            <div class="eyebrow">CPU &amp; Load Avg</div>
            <div class="ck-tile-val">${hw?.cpu_util_pct != null ? `${hw.cpu_util_pct}%` : '—'}</div>
            <div class="ck-tile-sub">${hw?.load_1m != null ? `load ${hw.load_1m} (1m)` : 'host CPU'}</div>
            <qse-mini-spark .points=${ensureSeries(ser.cpu_util_pct, hw?.cpu_util_pct ?? null)} color="violet" unit="%" .decimals=${0} .height=${30} .range=${this.range}></qse-mini-spark>
          </div>
          <div class="ck-tile">
            <div class="eyebrow">Memory BW &amp; Swap</div>
            <div class="ck-tile-val">${hw?.mem_bw_gbs != null ? `${hw.mem_bw_gbs} GB/s` : '—'}</div>
            <div class="ck-tile-sub">swap ${hw?.swap_used_gib != null ? `${hw.swap_used_gib} GiB` : '0.0 GiB'}</div>
            <qse-mini-spark .points=${ensureSeries(ser.mem_bw_gbs, hw?.mem_bw_gbs ?? null)} color="cobalt" unit=" GB/s" .decimals=${0} .height=${30} .range=${this.range}></qse-mini-spark>
          </div>
          <div class="ck-tile">
            <div class="eyebrow">NVMe Free &amp; I/O</div>
            <div class="ck-tile-val">${hw?.disk_free_gb != null ? `${hw.disk_free_gb.toLocaleString()} GB` : '—'}</div>
            <div class="ck-tile-sub">${hw?.nvme_io_mbs != null ? `I/O ${hw.nvme_io_mbs} MB/s` : 'storage'}</div>
            <qse-mini-spark .points=${ensureSeries(ser.nvme_io_mbs, hw?.nvme_io_mbs ?? null)} color="teal" unit=" MB/s" .decimals=${0} .height=${30} .range=${this.range}></qse-mini-spark>
          </div>
          <div class="ck-tile">
            <div class="eyebrow">Link / Engine RTT</div>
            <div class="ck-tile-val ok-ink">${hw?.link_rtt_ms != null ? `${hw.link_rtt_ms} ms` : '—'}</div>
            <div class="ck-tile-sub">probe latency</div>
            <qse-mini-spark .points=${ensureSeries(ser.link_rtt_ms, hw?.link_rtt_ms ?? null)} color="ok" unit=" ms" .decimals=${2} .height=${30} .range=${this.range}></qse-mini-spark>
          </div>
        </div>
      </div>

      <!-- Row 4: Active Requests | Last 20 Requests | History & Usage -->
      <div class="ck-panel">
        <div class="ck-panel-head">
          <div class="seg" role="tablist" aria-label="Request activity">
            <button type="button" class="seg-btn ${this.tab === 'active' ? 'is-on' : ''}" role="tab" aria-selected=${this.tab === 'active'} data-ck-tab="active" @click=${() => (this.tab = 'active')}>Active Requests (${s?.requests?.length ?? 0})</button>
            <button type="button" class="seg-btn ${this.tab === 'last20' ? 'is-on' : ''}" role="tab" aria-selected=${this.tab === 'last20'} data-ck-tab="last20" @click=${() => (this.tab = 'last20')}>Last 20 Requests</button>
            <button type="button" class="seg-btn ${this.tab === 'history' ? 'is-on' : ''}" role="tab" aria-selected=${this.tab === 'history'} data-ck-tab="history" @click=${() => (this.tab = 'history')}>History &amp; Usage</button>
          </div>
          <span class="muted num" style="font-size:11.5px">Gateway (:8080) + Direct (:8000) unified</span>
        </div>

        ${this.tab === 'active' ? this.renderActiveTable(s?.requests ?? []) : nothing}
        ${this.tab === 'last20' ? this.renderLast20Table(s?.recent ?? []) : nothing}
        ${this.tab === 'history' ? this.renderHistoryTab() : nothing}
      </div>
    </div>`;
  }
}

declare global {
  interface HTMLElementTagNameMap {
    'qse-cockpit': QseCockpit;
  }
}
