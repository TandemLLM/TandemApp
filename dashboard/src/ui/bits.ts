// Small shared templates: panel chrome, skeletons, error/empty states, stat tiles, icons.

import { html, nothing, svg, type TemplateResult } from 'lit';
import type { Loadable } from './base';

export function icon(name: string): TemplateResult {
  const p = ICONS[name] ?? '';
  return svg`<svg class="icon" viewBox="0 0 20 20" aria-hidden="true" width="18" height="18">${p}</svg>`;
}

/** a stroked glyph, the style of the TandemApp icons */
const g = (p: TemplateResult) => svg`<g fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">${p}</g>`;

const ICONS: Record<string, TemplateResult> = {
  usage: svg`<rect x="2" y="3" width="3.5" height="3.5" rx=".8" fill="currentColor"/><rect x="7" y="3" width="3.5" height="3.5" rx=".8" fill="currentColor" opacity=".55"/><rect x="12" y="3" width="3.5" height="3.5" rx=".8" fill="currentColor"/><rect x="2" y="8" width="3.5" height="3.5" rx=".8" fill="currentColor" opacity=".35"/><rect x="7" y="8" width="3.5" height="3.5" rx=".8" fill="currentColor"/><rect x="12" y="8" width="3.5" height="3.5" rx=".8" fill="currentColor" opacity=".7"/><rect x="2" y="13" width="3.5" height="3.5" rx=".8" fill="currentColor" opacity=".8"/><rect x="7" y="13" width="3.5" height="3.5" rx=".8" fill="currentColor" opacity=".3"/><rect x="12" y="13" width="3.5" height="3.5" rx=".8" fill="currentColor"/>`,
  performance: svg`<path d="M2.5 14.5 7 8.5l3.5 3.5 6.5-8" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/><path d="M2.5 17.5h15" stroke="currentColor" stroke-width="1.2" opacity=".5"/>`,
  dev: svg`<path d="m6.5 6-4 4 4 4M13.5 6l4 4-4 4" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/><path d="M11.5 3.5 8.5 16.5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" opacity=".6"/>`,
  playground: svg`<path d="M3 4.5h14v9H8.5L5 16.5v-3H3z" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/><path d="M6.5 8h7M6.5 10.5h4" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" opacity=".7"/><circle cx="15.5" cy="6.5" r="1.6" fill="currentColor"/>`,
  system: svg`<rect x="2.5" y="3.5" width="15" height="9" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.6"/><path d="M6 16.5h8M10 12.5v4" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/><circle cx="6" cy="8" r="1.2" fill="currentColor"/><path d="M9 8h5.5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" opacity=".6"/>`,
  conductor: svg`<circle cx="10" cy="10" r="2.2" fill="currentColor"/><path d="M10 3v3.5M10 13.5V17M3 10h3.5M13.5 10H17" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/><path d="m5.2 5.2 2.3 2.3M12.5 12.5l2.3 2.3M14.8 5.2l-2.3 2.3M7.5 12.5l-2.3 2.3" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" opacity=".55"/>`,
  backends: svg`<rect x="2.5" y="3" width="15" height="4.5" rx="1.2" fill="none" stroke="currentColor" stroke-width="1.6"/><rect x="2.5" y="12.5" width="15" height="4.5" rx="1.2" fill="none" stroke="currentColor" stroke-width="1.6"/><circle cx="5.5" cy="5.25" r="1" fill="currentColor"/><circle cx="5.5" cy="14.75" r="1" fill="currentColor"/><path d="M10 7.5v5" stroke="currentColor" stroke-width="1.6" opacity=".6"/>`,
  setup: svg`<path d="M3 16.5h4.2v-4.2h4.2V8.1h4.2V3.9" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/><circle cx="15.6" cy="3.9" r="1.6" fill="currentColor"/><path d="M3 16.5h14" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" opacity=".45"/>`,
  sun: svg`<circle cx="10" cy="10" r="3.2" fill="none" stroke="currentColor" stroke-width="1.6"/><path d="M10 2.5v2M10 15.5v2M2.5 10h2M15.5 10h2M4.7 4.7l1.4 1.4M13.9 13.9l1.4 1.4M4.7 15.3l1.4-1.4M13.9 6.1l1.4-1.4" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>`,
  moon: svg`<path d="M15.5 12.4A6.5 6.5 0 0 1 7.6 4.5a6.5 6.5 0 1 0 7.9 7.9Z" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/>`,
  out: svg`<path d="M12 3.5h3.5a1 1 0 0 1 1 1v11a1 1 0 0 1-1 1H12M3.5 10h9M9.5 6.5 13 10l-3.5 3.5" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>`,
  copy: svg`<rect x="7" y="7" width="10" height="10" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.6"/><path d="M13 7V4.5a1.5 1.5 0 0 0-1.5-1.5h-7A1.5 1.5 0 0 0 3 4.5v7A1.5 1.5 0 0 0 4.5 13H7" fill="none" stroke="currentColor" stroke-width="1.6"/>`,
  x: svg`<path d="m5 5 10 10M15 5 5 15" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>`,
  external: svg`<path d="M11 3.5h5.5V9M16.5 3.5 9 11M14.5 11.5v4a1 1 0 0 1-1 1h-9a1 1 0 0 1-1-1v-9a1 1 0 0 1 1-1h4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>`,
  play: svg`<path d="M6 4.5v11l9-5.5z" fill="currentColor"/>`,
  pause: svg`<rect x="5" y="4.5" width="3.5" height="11" rx=".8" fill="currentColor"/><rect x="11.5" y="4.5" width="3.5" height="11" rx=".8" fill="currentColor"/>`,
  down: svg`<path d="M10 3.5v12M5.5 11 10 15.5 14.5 11" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>`,
  trash: svg`<path d="M4 5.5h12M8 5.5V4a1 1 0 0 1 1-1h2a1 1 0 0 1 1 1v1.5M6 5.5l.7 10a1 1 0 0 0 1 .9h4.6a1 1 0 0 0 1-.9l.7-10" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>`,
  warn: svg`<path d="M10 3 2.5 16h15L10 3Z" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/><path d="M10 8v3.5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/><circle cx="10" cy="13.8" r="1" fill="currentColor"/>`,
  info: svg`<circle cx="10" cy="10" r="7.2" fill="none" stroke="currentColor" stroke-width="1.6"/><path d="M10 9v5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/><circle cx="10" cy="6.3" r="1" fill="currentColor"/>`,
  check: svg`<path d="m4 10.5 4 4 8-9" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>`,
  wrap: svg`<path d="M3 5h14M3 10h9.5a2.5 2.5 0 0 1 0 5H10M3 15h4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/><path d="m11.5 13 -1.8 2 1.8 2" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>`,
  search: svg`<circle cx="8.5" cy="8.5" r="5" fill="none" stroke="currentColor" stroke-width="1.7"/><path d="m12.5 12.5 4.5 4.5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>`,
  stop: svg`<rect x="5" y="5" width="10" height="10" rx="1.5" fill="currentColor"/>`,
  send: svg`<path d="M3 10 17 3.5 13.5 17 10 11.5z" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/>`,
  edit: svg`<path d="M4 16h3.5L16 7.5a1.5 1.5 0 0 0 0-2.1l-1.4-1.4a1.5 1.5 0 0 0-2.1 0L4 12.5z" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/><path d="m11.5 5 3.5 3.5" stroke="currentColor" stroke-width="1.6"/>`,
  plus: svg`<path d="M10 4v12M4 10h12" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>`,
  sliders: svg`<path d="M3 6h14M3 10h14M3 14h14" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" opacity=".5"/><circle cx="7" cy="6" r="2" fill="var(--bg-2, #1c242d)" stroke="currentColor" stroke-width="1.6"/><circle cx="13" cy="10" r="2" fill="var(--bg-2, #1c242d)" stroke="currentColor" stroke-width="1.6"/><circle cx="8.5" cy="14" r="2" fill="var(--bg-2, #1c242d)" stroke="currentColor" stroke-width="1.6"/>`,
  refresh: svg`<path d="M16 10a6 6 0 1 1-1.8-4.3" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/><path d="M16.5 3v4h-4" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/>`,
  // the Chat tab (VIS-99)
  chat: svg`<path d="M3.5 5.5A2 2 0 0 1 5.5 3.5h9a2 2 0 0 1 2 2v6a2 2 0 0 1-2 2H9l-3.8 3v-3H5.5a2 2 0 0 1-2-2z" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/><path d="M7 7.5h6M7 10h3.5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" opacity=".7"/>`,
  menu: svg`<path d="M3.5 6h13M3.5 10h13M3.5 14h13" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/>`,
  panel: svg`<rect x="2.5" y="3.5" width="15" height="13" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.6"/><path d="M12.5 3.5v13" stroke="currentColor" stroke-width="1.6"/><path d="M14.3 7h1.5M14.3 9.5h1.5M14.3 12h1.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" opacity=".7"/>`,
  terminal: svg`<rect x="2.5" y="3.5" width="15" height="13" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.6"/><path d="m5.5 7.5 3 2.5-3 2.5M10 13h4.5" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>`,
  preview: svg`<rect x="2.5" y="3.5" width="15" height="13" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.6"/><path d="M2.5 7h15" stroke="currentColor" stroke-width="1.6"/><circle cx="5" cy="5.3" r=".9" fill="currentColor"/><circle cx="7.5" cy="5.3" r=".9" fill="currentColor"/><path d="m8 13.5 2-2.5 1.5 1.5 2-3 2 4" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round" opacity=".75"/>`,
  folder: svg`<path d="M2.5 6a1.5 1.5 0 0 1 1.5-1.5h3.6l1.8 2H16a1.5 1.5 0 0 1 1.5 1.5v6.5a1.5 1.5 0 0 1-1.5 1.5H4a1.5 1.5 0 0 1-1.5-1.5z" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/>`,
  file: svg`<path d="M5.5 2.5h6l4 4v10a1 1 0 0 1-1 1h-9a1 1 0 0 1-1-1v-13a1 1 0 0 1 1-1z" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/><path d="M11.5 2.5v4h4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/>`,
  doc: svg`<path d="M5.5 2.5h6l4 4v10a1 1 0 0 1-1 1h-9a1 1 0 0 1-1-1v-13a1 1 0 0 1 1-1z" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/><path d="M7 10h6M7 13h4" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" opacity=".7"/>`,
  diff: svg`<path d="M6 3.5v13M3 6.5h6M3 13.5h6" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/><path d="M11 13.5h6M14 3.5v6" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" opacity=".6"/>`,
  image: svg`<rect x="2.5" y="3.5" width="15" height="13" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.6"/><circle cx="7" cy="8" r="1.5" fill="currentColor" opacity=".7"/><path d="m4 15 4-4.5 3 3 2.5-3 3.5 4.5" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/>`,
  pin: svg`<path d="M8 3h4l-.5 5 2.5 2.5V12H6v-1.5L8.5 8z" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/><path d="M10 12v5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>`,
  more: svg`<circle cx="4.5" cy="10" r="1.5" fill="currentColor"/><circle cx="10" cy="10" r="1.5" fill="currentColor"/><circle cx="15.5" cy="10" r="1.5" fill="currentColor"/>`,
  left: svg`<path d="m12 4.5-5.5 5.5 5.5 5.5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>`,
  right: svg`<path d="m8 4.5 5.5 5.5L8 15.5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>`,
  'dock-right': svg`<rect x="2.5" y="3.5" width="15" height="13" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.6"/><path d="M11.5 3.5v13" stroke="currentColor" stroke-width="1.6"/><rect x="12.5" y="5" width="4" height="10" fill="currentColor" opacity=".35"/>`,
  'dock-bottom': svg`<rect x="2.5" y="3.5" width="15" height="13" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.6"/><path d="M2.5 11h15" stroke="currentColor" stroke-width="1.6"/><rect x="4" y="12" width="12" height="3.5" fill="currentColor" opacity=".35"/>`,
  // TandemApp's menu (VIS-242): the sections that are new, the two sidebars' toggles, the windows
  overview: g(svg`<rect x="3" y="3" width="6" height="6" rx="1"/><rect x="11" y="3" width="6" height="6" rx="1"/><rect x="3" y="11" width="6" height="6" rx="1"/><rect x="11" y="11" width="6" height="6" rx="1"/>`),
  hardware: g(svg`<rect x="5" y="5" width="10" height="10" rx="1.5"/><path d="M8 2v3M12 2v3M8 15v3M12 15v3M2 8h3M2 12h3M15 8h3M15 12h3"/>`),
  events: g(svg`<path d="M10 3a4.5 4.5 0 0 0-4.5 4.5V11L4 13.5h12L14.5 11V7.5A4.5 4.5 0 0 0 10 3zM8.3 16a1.8 1.8 0 0 0 3.4 0"/>`),
  health: g(svg`<path d="M2.5 10.5h3.2l1.9-5 3.4 9.5 2-4.5h4.5"/>`),
  sparks: g(svg`<rect x="3" y="4" width="14" height="5" rx="1"/><rect x="3" y="11" width="14" height="5" rx="1"/><path d="M6 6.5h.01M6 13.5h.01"/>`),
  models: g(svg`<path d="M10 2.5 17 6v8l-7 3.5L3 14V6z"/><path d="M3 6l7 3.5L17 6M10 9.5v8"/>`),
  omni: g(svg`<path d="M2 8v4m4-8v12m4-14v16m4-13v10m4-7v4"/>`),
  ocr: g(svg`<path d="M3 6.5V4.5A1.5 1.5 0 0 1 4.5 3h2M13.5 3h2A1.5 1.5 0 0 1 17 4.5v2M17 13.5v2a1.5 1.5 0 0 1-1.5 1.5h-2M6.5 17h-2A1.5 1.5 0 0 1 3 15.5v-2"/><path d="M4.5 10h11M7 7h6M7 13h4"/>`),
  api: g(svg`<path d="M7 3v4M13 3v4M5 7h10v3a5 5 0 0 1-10 0zM10 15v3"/>`),
  'add-spark': g(svg`<circle cx="10" cy="10" r="7"/><path d="M10 7v6M7 10h6"/>`),
  'add-engine': g(svg`<rect x="3.5" y="3.5" width="13" height="13" rx="2.5"/><path d="M10 7v6M7 10h6"/>`),
  start: g(svg`<path d="M4 16V4M4 5h10l-2.5 3L14 11H4"/>`),
  // TandemLLM Lab: a flask (an experiment)
  lab: g(svg`<path d="M7.5 3h5M8.5 3v4.2L4.2 15a1.6 1.6 0 0 0 1.4 2.4h8.8a1.6 1.6 0 0 0 1.4-2.4L11.5 7.2V3"/><path d="M6.3 12.5h7.4"/>`),
  // SRV-875: a person (one's own account), a key (who may get in)
  account: g(svg`<circle cx="10" cy="7" r="3.2"/><path d="M3.5 17c.6-3.4 3.2-5.2 6.5-5.2s5.9 1.8 6.5 5.2"/>`),
  access: g(svg`<circle cx="6.8" cy="13.2" r="3.3"/><path d="m9.3 10.7 7.2-7.2M13.5 6.5l2.5 2.5M11.5 8.5l1.8 1.8"/>`),
  app: g(svg`<circle cx="10" cy="10" r="2.6"/><path d="M10 2.5v2.2M10 15.3v2.2M2.5 10h2.2M15.3 10h2.2M4.7 4.7l1.6 1.6M13.7 13.7l1.6 1.6M4.7 15.3l1.6-1.6M13.7 6.3l1.6-1.6"/>`),
  'side-left': g(svg`<rect x="2.5" y="3.5" width="15" height="13" rx="2"/><path d="M7.5 3.5v13"/>`),
  'side-right': g(svg`<rect x="2.5" y="3.5" width="15" height="13" rx="2"/><path d="M12.5 3.5v13"/>`),
  window: g(svg`<rect x="2.5" y="3.5" width="15" height="13" rx="2"/><path d="M2.5 7h15"/>`),
  layout: g(svg`<rect x="2.5" y="3.5" width="15" height="13" rx="2"/><path d="M8 3.5v13M8 11h9.5"/>`),
  float: g(svg`<rect x="2.5" y="6.5" width="11" height="9" rx="1.5"/><path d="M6.5 6.5V4.5a1 1 0 0 1 1-1h9a1 1 0 0 1 1 1v7a1 1 0 0 1-1 1h-3"/>`),
  max: g(svg`<path d="M11.5 3.5h5v5M8.5 16.5h-5v-5M16.5 3.5 11 9M3.5 16.5 9 11"/>`),
  unmax: g(svg`<path d="M16.5 8.5h-5v-5M3.5 11.5h5v5M11.5 8.5l5-5M8.5 11.5l-5 5"/>`),
  min: g(svg`<path d="M4.5 14.5h11"/>`),
};

export function skeleton(lines = 3, cls = ''): TemplateResult {
  return html`<div class="skeleton ${cls}" aria-busy="true" aria-live="polite">
    ${Array.from({ length: lines }, (_, i) => html`<div class="skeleton-line" style="width:${[92, 68, 80, 55, 74][i % 5]}%"></div>`)}
  </div>`;
}

export function errorState(endpoint: string, message: string, retry?: () => void): TemplateResult {
  return html`<div class="state state-error" role="alert">
    <div class="state-title">${icon('warn')} <span>Could not load <code>${endpoint || 'the engine'}</code></span></div>
    <div class="state-body">${message}</div>
    ${retry ? html`<button class="btn" @click=${retry}>${icon('refresh')} Try again</button>` : nothing}
  </div>`;
}

export function emptyState(title: string, body?: string | TemplateResult): TemplateResult {
  return html`<div class="state state-empty">
    <div class="state-title">${title}</div>
    ${body ? html`<div class="state-body">${body}</div>` : nothing}
  </div>`;
}

/** Renders a loadable with the panel's own content function. */
export function whenReady<T>(l: Loadable<T>, ready: (d: T) => TemplateResult, opts: { lines?: number; retry?: () => void; emptyTitle?: string } = {}): TemplateResult {
  switch (l.state) {
    case 'loading':
      return skeleton(opts.lines ?? 3);
    case 'error':
      return errorState(l.endpoint, l.message, opts.retry);
    case 'empty':
      return emptyState(opts.emptyTitle ?? 'Nothing here yet', l.note);
    case 'ready':
      return ready(l.data);
  }
}

export function panel(title: string | TemplateResult, body: TemplateResult | typeof nothing, opts: { sub?: string | TemplateResult; tools?: TemplateResult; cls?: string; id?: string } = {}): TemplateResult {
  return html`<section class="panel ${opts.cls ?? ''}" id=${opts.id ?? nothing}>
    <header class="panel-head">
      <div class="panel-titles">
        <h2 class="panel-title">${title}</h2>
        ${opts.sub ? html`<p class="panel-sub">${opts.sub}</p>` : nothing}
      </div>
      ${opts.tools ? html`<div class="panel-tools">${opts.tools}</div>` : nothing}
    </header>
    <div class="panel-body">${body}</div>
  </section>`;
}

export interface StatTileProps {
  label: string;
  value: string;
  unit?: string;
  title?: string; // exact value tooltip
  sub?: TemplateResult | string;
  warn?: boolean;
  na?: boolean;
}

export function statTile(p: StatTileProps): TemplateResult {
  return html`<div class="stat ${p.warn ? 'is-warn' : ''} ${p.na ? 'is-na' : ''}" title=${p.title ?? nothing}>
    <div class="stat-label">${p.label}</div>
    <div class="stat-value"><span class="num">${p.value}</span>${p.unit ? html`<span class="stat-unit">${p.unit}</span>` : nothing}</div>
    ${p.sub ? html`<div class="stat-sub">${p.sub}</div>` : nothing}
  </div>`;
}

export function copyButton(text: string, label = 'Copy'): TemplateResult {
  return html`<button
    class="btn btn-ghost btn-sm"
    aria-label=${label}
    title=${label}
    @click=${async (e: Event) => {
      const b = e.currentTarget as HTMLButtonElement;
      try {
        await navigator.clipboard.writeText(text);
        b.classList.add('is-done');
        setTimeout(() => b.classList.remove('is-done'), 1200);
      } catch {
        /* clipboard blocked */
      }
    }}
  >
    ${icon('copy')}<span class="copy-done">${icon('check')}</span>
  </button>`;
}
