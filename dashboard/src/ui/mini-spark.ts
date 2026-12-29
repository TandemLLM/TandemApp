// <qse-mini-spark>: interactive hoverable sparkline used inside every Live Cockpit tile.
// Shows a vertical crosshair, highlighted sample dot, and floating tooltip with the exact
// value + timestamp as the user scrubs horizontally across the chart.

import { html, nothing, svg } from 'lit';
import { customElement, property, state } from 'lit/decorators.js';
import type { SeriesPoint, TelemetryRange } from '../api/telemetry';
import { LightElement } from './base';

let seq = 0;

export function formatSparkTime(t: number, idx: number, total: number, range: TelemetryRange): string {
  if (idx === total - 1) return 'now';
  if (t > 1_000_000_000) {
    const d = new Date(t * 1000);
    return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }
  const stepMin = range === '24h' ? 96 : range === '1h' ? 4 : 1;
  const back = (total - 1 - idx) * stepMin;
  return range === '24h' ? `-${Math.max(1, Math.round(back / 60))}h` : `-${back}m`;
}

export function formatSparkValue(v: number, unit: string, decimals: number): string {
  const num = decimals === 0 ? Math.round(v).toLocaleString() : v.toFixed(decimals);
  return `${num}${unit}`;
}

@customElement('qse-mini-spark')
export class QseMiniSpark extends LightElement {
  @property({ attribute: false }) points: SeriesPoint[] = [];
  @property({ type: String }) color = 'cobalt';
  @property({ type: String }) unit = '';
  @property({ type: Number }) decimals = 1;
  @property({ type: Number }) height = 30;
  @property({ type: String }) range: TelemetryRange = '15m';

  @state() private hoverIdx: number | null = null;
  @state() private tipLeftPx = 0;

  private readonly gradId = `qse-sp-${++seq}`;

  private onMove(e: MouseEvent): void {
    const pts = this.points;
    if (!pts.length) return;
    const svgEl = (e.currentTarget as HTMLElement).querySelector('svg');
    if (!svgEl) return;
    const rect = svgEl.getBoundingClientRect();
    if (rect.width <= 0) return;
    const rel = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    this.hoverIdx = Math.round(rel * (pts.length - 1));
    this.tipLeftPx = Math.max(36, Math.min(rect.width - 36, rel * rect.width));
  }

  private onLeave(): void {
    this.hoverIdx = null;
  }

  render() {
    const pts = this.points;
    const h = this.height;
    const w = 160;
    if (!pts.length) {
      return html`<div class="ck-spark-empty" style="height:${h}px"></div>`;
    }
    const vals = pts.map((p) => p.v);
    const min = Math.min(...vals);
    const max = Math.max(...vals);
    const span = max - min || 1;
    const padY = 4;
    const coords = pts.map((p, i) => {
      const x = pts.length === 1 ? w : +((i * w) / (pts.length - 1)).toFixed(1);
      const y = +(h - padY - ((p.v - min) / span) * (h - padY * 2)).toFixed(1);
      return { x, y, v: p.v, t: p.t };
    });
    const pathD = coords.map((c, i) => `${i === 0 ? 'M' : 'L'}${c.x},${c.y}`).join(' ');
    const areaD = `${pathD} L${w},${h} L0,${h} Z`;
    const last = coords[coords.length - 1];
    const hov = this.hoverIdx !== null ? coords[this.hoverIdx] : null;
    const strokeVar = `var(--${this.color}, var(--cobalt))`;

    return html`<div class="ck-spark" @mousemove=${(e: MouseEvent) => this.onMove(e)} @mouseleave=${() => this.onLeave()}>
      ${hov
        ? html`<div class="ck-sp-tip" style="left:${this.tipLeftPx}px">
            <span>${formatSparkValue(hov.v, this.unit, this.decimals)}</span>
            <span class="ck-sp-t">${formatSparkTime(hov.t, this.hoverIdx!, coords.length, this.range)}</span>
          </div>`
        : nothing}
      <svg viewBox="0 0 ${w} ${h}" height="${h}" preserveAspectRatio="none" aria-hidden="true">
        <defs>
          <linearGradient id=${this.gradId} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color=${strokeVar} stop-opacity="0.30"></stop>
            <stop offset="100%" stop-color=${strokeVar} stop-opacity="0"></stop>
          </linearGradient>
        </defs>
        ${svg`
          <path d=${areaD} fill="url(#${this.gradId})"></path>
          <path d=${pathD} fill="none" stroke=${strokeVar} stroke-width="1.8" stroke-linecap="round" vector-effect="non-scaling-stroke"></path>
          ${hov ? svg`<line x1=${hov.x} y1="0" x2=${hov.x} y2=${h} stroke="var(--ink-3)" stroke-width="1" stroke-dasharray="2 2" opacity="0.8" vector-effect="non-scaling-stroke"></line>` : nothing}
          <circle cx=${last.x} cy=${last.y} r="2.8" fill="var(--orange, #f07b3f)"></circle>
          ${hov ? svg`<circle cx=${hov.x} cy=${hov.y} r="3.4" fill=${strokeVar} stroke="var(--bg-0)" stroke-width="1.5"></circle>` : nothing}
        `}
      </svg>
    </div>`;
  }
}

declare global {
  interface HTMLElementTagNameMap {
    'qse-mini-spark': QseMiniSpark;
  }
}
