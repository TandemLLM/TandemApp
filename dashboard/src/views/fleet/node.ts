// <qse-spark-node>: one Spark's page (VIS-250, concept §8.6 Node detail, the v3 prototype's node page).
// The header with its colour, alias, status, icon and tags, edited in place (an alias or a colour
// another Spark has is refused); its drain or alert said above everything; quick charts of its decode,
// GPU temperature, power and memory with the fleet's events marked; its memory split; the actions
// (drain or undrain, restart the engine, reboot, update, logs, forget or release the lease), each
// through the controller's plan in <qse-node-action>; its links with their last test; what it
// serves; its inventory as its agent read it (absent fields said so, never 0); its latest events.

import { html, nothing, type TemplateResult } from 'lit';
import { customElement, property, state } from 'lit/decorators.js';
import { describeError } from '../../api/client';
import { fleet, METRICS, type EngineUpdateChannel, type EngineUpdatePlan, type EngineUpdateView, type EngineUpgradeWhen, type FleetEvent, type FleetLink, type FleetNode, type MetricKey, type MetricSeries, type NodeMemory, type Range } from '../../api/fleet';
import type { ChartEvent } from '../../charts/fleet-chart';
import '../../charts/fleet-chart';
import { refreshContext, type ContextContent } from '../../lib/context';
import { engineChannelChoices, engineControlBadge, engineCurrentLine, engineJobSteps, engineJobSummary, engineUpdateButtonLabel, isEngineJobActive, planVersionTransition } from '../../lib/engine-update';
import { refreshFleet } from '../../lib/fleet-state';
import { segments } from '../../lib/engine-words';
import { lastValue } from '../../lib/monitor';
import type { View } from '../../lib/router';
import { colourChoices, drainLine, editPatch, leaseWords, linksOf, nodeActions, type EditDraft } from '../../lib/sparks';
import { openWindow } from '../../ui/workspace';
import { icon } from '../../ui/bits';
import { isHollow, nodeChip, nodeColour, statusWords, STATUS_GLYPH } from '../../ui/node-chip';
import { MonitorPage } from '../monitor/base';
import { clock, eventRow, fmt, memBar, memLegend, since, signInCard, span, typeBadge } from '../monitor/bits';
import { chartEvents, checkSession, fromFleet, needsSignIn, onSession } from '../monitor/data';
import './action-dialog';
import type { QseNodeAction } from './action-dialog';

const CHARTS: MetricKey[] = ['tps', 'temp', 'power', 'mem'];
const RANGES: Range[] = ['5m', '1h', '24h'];
const ICONS: FleetNode['icon'][] = ['desk', 'cloud', 'rack'];
const NOT_READ = 'not read from this Spark';
const STEP_GLYPH = { done: '✓', running: '●', failed: '✕', todo: '○' } as const;

function sayText(text: string): TemplateResult {
  return html`${segments(text).map((s) => (s.code ? html`<code>${s.text}</code>` : s.text))}`;
}

@customElement('qse-spark-node')
export class QseSparkNode extends MonitorPage {
  protected machines = true;
  protected readonly view: View = 'sparks';
  @property({ type: String }) nodeId = '';
  @state() private range: Range = '1h';
  @state() private charts: Partial<Record<MetricKey, MetricSeries>> = {};
  @state() private marks: ChartEvent[] = [];
  @state() private memory: NodeMemory | null = null;
  @state() private links: FleetLink[] = [];
  @state() private events: FleetEvent[] = [];
  @state() private gone = false;
  @state() private edit: EditDraft | null = null;
  @state() private editErr = '';
  @state() private saving = false;
  @state() private testing = '';
  @state() private testErr: Record<string, string> = {};
  @state() private engineUpd: EngineUpdateView | null = null;
  @state() private engChannel: EngineUpdateChannel = 'release';
  @state() private engChecking = false;
  @state() private engErr = '';
  @state() private engPlan: EngineUpdatePlan | null = null;
  @state() private engPlanning = false;
  @state() private engApplying = false;
  @state() private engPlanErr = '';
  @state() private engWhen: EngineUpgradeWhen = 'idle';
  @state() private engSignIn = false;
  private get dialog(): QseNodeAction | null {
    return this.querySelector('qse-node-action');
  }
  private get engDialog(): HTMLDialogElement | null {
    return this.querySelector('dialog[data-dialog="engine-update"]');
  }
  private offSession: (() => void) | null = null;
  private engPoll: ReturnType<typeof setTimeout> | null = null;
  private engViewSeq = 0;
  private engCheckSeq = 0;
  private engPlanSeq = 0;
  private engApplySeq = 0;

  connectedCallback(): void {
    super.connectedCallback();
    void checkSession();
    this.offSession = onSession(() => this.requestUpdate());
    window.addEventListener('qse-signed-in', this.onSignedIn);
  }
  disconnectedCallback(): void {
    this.offSession?.();
    window.removeEventListener('qse-signed-in', this.onSignedIn);
    this.stopEngPoll();
    this.engViewSeq++;
    this.engCheckSeq++;
    this.engPlanSeq++;
    this.engApplySeq++;
    super.disconnectedCallback();
  }
  private onSignedIn = (): void => {
    if (this.engSignIn) {
      this.engSignIn = false;
      if (this.engDialog?.open) void this.fetchEnginePlan();
    }
  };
  private stopEngPoll(): void {
    if (this.engPoll) clearTimeout(this.engPoll);
    this.engPoll = null;
  }
  protected updated(ch: Map<string, unknown>): void {
    if (ch.has('nodeId') && ch.get('nodeId') !== undefined) {
      this.edit = null;
      this.charts = {};
      this.stopEngPoll();
      this.engViewSeq++;
      this.engCheckSeq++;
      this.engPlanSeq++;
      this.engApplySeq++;
      this.engDialog?.close();
      this.engineUpd = null;
      this.engPlan = null;
      this.engErr = '';
      this.engPlanErr = '';
      this.engSignIn = false;
      this.engChecking = false;
      this.engPlanning = false;
      this.engApplying = false;
      this.reload();
    }
  }

  private get node(): FleetNode | null {
    return this.fleetState?.nodes.find((n) => n.id === this.nodeId) ?? null;
  }

  protected async load(isCurrent: () => boolean): Promise<void> {
    const id = this.nodeId;
    if (!id) return;
    const src = `node:${id}`;
    const readEng = !this.engChecking;
    const viewSeq = readEng ? ++this.engViewSeq : -1;
    const [series, mem, topo, evs, engUpd] = await Promise.all([
      Promise.all(CHARTS.map((k) => fleet.metrics({ source: src, metric: k, range: this.range }).catch(() => null))),
      fleet.memory().catch(() => null),
      fromFleet(() => fleet.topology()).catch(() => null),
      fleet.events({ node: id, limit: 8 }).catch(() => null),
      readEng ? fleet.engineUpdate(id).catch(() => null) : Promise.resolve(null),
    ]);
    const t0 = series.find(Boolean)?.t0;
    const marks = t0 != null ? await chartEvents(t0).catch(() => []) : [];
    if (!isCurrent() || id !== this.nodeId) return;
    const charts: Partial<Record<MetricKey, MetricSeries>> = {};
    CHARTS.forEach((k, i) => {
      if (series[i]) charts[k] = series[i]!;
    });
    this.charts = charts;
    this.marks = marks;
    this.memory = mem?.nodes.find((m) => m.node === id) ?? null;
    if (topo && topo !== 'absent') this.links = linksOf(id, topo.links);
    if (evs) this.events = evs.events;
    if (engUpd && viewSeq === this.engViewSeq) {
      this.engineUpd = engUpd;
      if (isEngineJobActive(engUpd.job)) this.scheduleEngPoll();
      else this.stopEngPoll();
    }
    this.gone = !!this.fleetState && !this.node;
    refreshContext();
  }

  protected context(): ContextContent {
    const n = this.node;
    if (!n) return { title: 'Spark', body: html`<p class="small muted">${this.gone ? 'This Spark is not in the fleet any more.' : 'Reading the fleet…'}</p>` };
    const now = (k: MetricKey) => lastValue(this.charts[k]?.series[0]?.values ?? []);
    return {
      title: n.alias,
      body: html`<section class="csec"><div class="csec-h"><span class="eyebrow">Now</span></div>
          <div class="insp-figs">
            <div><span>tok/s</span><b class="num">${n.status === 'off' ? '—' : fmt(now('tps'))}</b></div>
            <div><span>GPU °C</span><b class="num">${n.status === 'off' ? '—' : fmt(now('temp'))}</b></div>
            <div><span>W</span><b class="num">${n.status === 'off' ? '—' : fmt(now('power'))}</b></div>
            <div><span>GiB</span><b class="num">${n.status === 'off' ? '—' : fmt(now('mem'), 1)}</b></div>
          </div></section>
        <section class="csec"><div class="csec-h"><span class="eyebrow">Latest events</span><a class="small" href="#/events">All</a></div>${this.events.length ? html`<div class="ev-list is-compact">${this.events.slice(0, 5).map((e) => eventRow(e, this.fleetState!.nodes, this.fleetState!.deployments))}</div>` : html`<p class="small muted">No events of ${n.alias} yet.</p>`}</section>`,
    };
  }

  // ---- edit in place -------------------------------------------------------------------------------
  private startEdit(): void {
    const n = this.node!;
    this.edit = { alias: n.alias, colour: n.colour, icon: n.icon, tags: n.tags.join(', ') };
    this.editErr = '';
  }

  private async save(): Promise<void> {
    const n = this.node;
    const d = this.edit;
    if (!n || !d || this.saving) return;
    const { patch, error } = editPatch(n, d, this.fleetState!.nodes);
    if (error) {
      this.editErr = error;
      return;
    }
    if (!patch) {
      this.edit = null;
      return;
    }
    this.saving = true;
    try {
      await fleet.patchNode(n.id, patch);
      this.edit = null;
      this.editErr = '';
      refreshFleet();
    } catch (e) {
      const x = describeError(e);
      if (x.status === 401) await checkSession(true);
      this.editErr = x.status === 401 ? 'Sign in with the admin password to change a Spark.' : x.message;
    } finally {
      this.saving = false;
    }
  }

  private editPanel(n: FleetNode): TemplateResult {
    const d = this.edit!;
    const set = (p: Partial<EditDraft>) => ((this.edit = { ...d, ...p }), (this.editErr = ''));
    return html`<form class="panel sp-edit" data-sp-edit @submit=${(e: Event) => (e.preventDefault(), void this.save())}>
      <div class="sp-edit-grid">
        <label class="field"><span>Alias, used in every chart, log line and the x-tandem-node header</span><input data-edit-alias maxlength="40" .value=${d.alias} @input=${(e: Event) => set({ alias: (e.target as HTMLInputElement).value })} /></label>
        <label class="field"><span>Tags, comma-separated</span><input data-edit-tags .value=${d.tags} placeholder="desk, rented, provider" @input=${(e: Event) => set({ tags: (e.target as HTMLInputElement).value })} /></label>
        <fieldset class="field sp-swatches"><legend>Colour, its identity only: status is never a colour</legend>
          <div class="sp-sw-row">${colourChoices(this.fleetState!.nodes, n.id).map(
            (c) => html`<button type="button" class="sp-sw ${isHollow(c.colour) ? 'is-hollow' : ''} ${d.colour === c.colour ? 'is-on' : ''}" style=${`--c:${nodeColour(c.colour)}`} data-colour=${c.colour} aria-pressed=${d.colour === c.colour} ?disabled=${!!c.usedBy} title=${c.usedBy ? `colour ${c.colour}: ${c.usedBy}’s` : `colour ${c.colour}${isHollow(c.colour) ? ', hollow, dashed in charts' : ''}`} aria-label=${c.usedBy ? `colour ${c.colour}, ${c.usedBy}’s` : `colour ${c.colour}`} @click=${() => set({ colour: c.colour })}></button>`,
          )}</div>
          <span class="xs faint">Colours 5 to 8 repeat the four hues hollow; their chart lines are dashed.</span>
        </fieldset>
        <label class="field"><span>Icon</span><select data-edit-icon @change=${(e: Event) => set({ icon: (e.target as HTMLSelectElement).value as FleetNode['icon'] })}>${ICONS.map((i) => html`<option value=${i} ?selected=${d.icon === i}>${i}</option>`)}</select></label>
      </div>
      ${this.editErr ? html`<p class="small err-ink" data-edit-error>${this.editErr}</p>` : nothing}
      ${needsSignIn() ? signInCard('Changing a Spark', false) : nothing}
      <div class="row"><button type="submit" class="btn btn-primary" data-edit-save ?disabled=${this.saving}>${this.saving ? 'Saving…' : 'Save'}</button><button type="button" class="btn btn-ghost" @click=${() => (this.edit = null)}>Cancel</button></div>
    </form>`;
  }

  // ---- parts ---------------------------------------------------------------------------------------
  private header(n: FleetNode): TemplateResult {
    const st = n.status;
    const tone = st === 'off' ? 'err-ink' : st === 'alert' ? 'warn-ink' : st === 'draining' ? 'drain-ink' : 'ok-ink';
    const lease = n.lease_end != null ? html` · lease <span class=${n.lease_end - Date.now() / 1000 < 3 * 86400 ? 'warn-ink' : ''}>${leaseWords(n)}</span>${n.cost_per_hour ? ` (${n.cost_per_hour.toFixed(2)} an hour)` : ''}` : nothing;
    return html`<nav class="xs muted sp-crumb" aria-label="Breadcrumb"><a href="#/sparks">Sparks</a> / <span>${n.alias}</span></nav>
      <header class="page-head sp-node-head" data-page="spark" data-node=${n.id}>
        <span class="sp-node-sw ${isHollow(n.colour) ? 'is-hollow' : ''}" style=${`--c:${nodeColour(n.colour)}`} aria-hidden="true"></span>
        <div class="sp-node-t">
          <div class="eyebrow">Fleet · Spark · ${n.icon}</div>
          <div class="row sp-node-title">
            <h1 data-node-alias>${n.alias}</h1>
            <span class="sp-status ${tone}" data-status=${st}><span aria-hidden="true">${STATUS_GLYPH[st]}</span> ${statusWords(n)}</span>
            ${n.tags.map((t) => html`<span class="tag">${t}</span>`)}
          </div>
          <p class="page-sub">${n.dmi || n.hw} · ${n.transport === 'tunnel' ? 'SSH tunnel' : n.transport === 'ssh' ? 'SSH' : 'LAN'} <span class="num">${n.address}</span> · TandemLLM <span class="num">${n.version || '—'}</span>${lease}</p>
        </div>
        ${this.edit ? nothing : html`<button type="button" class="btn btn-sm" data-edit @click=${() => this.startEdit()}>${icon('edit')} Edit alias, colour, icon, tags</button>`}
      </header>`;
  }

  private banners(n: FleetNode): TemplateResult {
    const d = drainLine(n);
    const op = n.operational;
    const hasEngineIssue = !!op?.engines?.some((e) => e.http !== 'up');
    const hasAgentIssue = op?.agent?.state === 'unreachable' || op?.agent?.state === 'auth_refused' || op?.agent?.state === 'identity_mismatch';
    const showRecovery = hasEngineIssue || hasAgentIssue || !!op?.duplicate_of;
    const targetId = n.transport === 'ssh' ? (op?.duplicate_of ? `node:${op.duplicate_of}` : n.id) : `node:${n.id}`;
    const healthHref = `#/health/${encodeURIComponent(targetId)}`;
    return html`${d ? html`<div class="panel sp-banner is-drain" data-drain=${n.drain!.state} role="status"><span class="sp-banner-g" aria-hidden="true">◐</span><div><b>${d.title}</b><p class="small muted">${d.text}${n.drain!.by ? ` Drained by ${n.drain!.by} at ${clock(n.drain!.since)}.` : ''}</p></div>${n.drain!.state === 'drained' ? html`<button type="button" class="btn btn-sm" @click=${() => this.dialog?.open(n, 'undrain')}>Undrain</button>` : nothing}</div>` : nothing}
      ${n.status === 'alert' ? html`<div class="panel sp-banner is-alert" role="status"><span class="sp-banner-g" aria-hidden="true">⚠</span><div><b>${sayText(n.status_text)}</b><p class="small muted">See the alert in <a href="#/events">Events &amp; Alerts</a>${n.drain ? '' : `, or drain ${n.alias} until it is fixed`}.</p></div></div>` : nothing}
      ${n.status === 'off' && !n.drain ? html`<div class="panel sp-banner is-off" role="status"><span class="sp-banner-g" aria-hidden="true">○</span><div><b>${n.alias} is off</b><p class="small muted">${sayText(n.status_text)}</p></div></div>` : nothing}
      ${showRecovery
        ? html`<div class="panel sp-banner is-alert" data-operational-banner role="status"><span class="sp-banner-g" aria-hidden="true">⚠</span><div><b>Operational status</b><p class="small muted">${[
            op?.agent ? `Agent: ${op.agent.state.replace(/_/g, ' ')}` : '',
            op?.engines?.length ? `Engine: ${op.engines.map((e) => `${e.http}${e.port ? ` (:${e.port})` : ''}`).join(', ')}` : '',
            op?.duplicate_of ? 'Duplicate SSH entry for this local machine' : '',
          ]
            .filter(Boolean)
            .join(' · ')}</p></div><a class="btn btn-sm btn-primary" href=${healthHref} data-recover-health>Recover in Health</a></div>`
        : nothing}`;
  }

  private chartsPanel(n: FleetNode): TemplateResult {
    return html`<section class="panel" data-panel="quick-charts">
      <header class="panel-head"><div class="panel-titles"><h2 class="panel-title">Quick charts</h2><p class="panel-sub">${n.alias} only · ◆ events</p></div>
        <div class="panel-tools"><div class="seg" role="radiogroup" aria-label="Range">${RANGES.map((r) => html`<button type="button" role="radio" class="seg-btn ${this.range === r ? 'is-on' : ''}" aria-checked=${this.range === r} data-range=${r} @click=${() => ((this.range = r), (this.charts = {}), this.reload())}>${r}</button>`)}</div></div></header>
      <div class="sp-charts">${CHARTS.map((k) => {
        const m = this.charts[k];
        const info = METRICS[k];
        return html`<div class="sp-chart" data-chart=${k}><div class="row-between xs muted"><span>${info.label}</span><span>${info.unit}</span></div>
          ${m
            ? html`<qse-fleet-chart chart-id=${`node-${k}`} .series=${m.series.map((s) => ({ id: s.node, alias: n.alias, colour: n.colour, values: s.values }))} agg=${m.agg} unit=${m.unit} .t0=${m.t0} .step=${m.step_s} .decimals=${info.decimals} .cap=${m.cap} .max=${info.max ?? null} .events=${this.marks} mode="lines" no-switch .height=${130} aria-label=${`${n.alias} ${info.label} over ${m.range}`}></qse-fleet-chart>`
            : html`<div class="skeleton" style="height:130px"></div>`}</div>`;
      })}</div>
      ${this.memory ? html`<div class="sp-memory"><div class="small muted">Unified memory</div>${memBar(this.memory)}${memLegend(this.memory)}</div>` : html`<p class="small muted">No memory split from ${n.alias}${n.status === 'off' ? ' while it is off' : ''}.</p>`}
    </section>`;
  }

  private actionsPanel(n: FleetNode): TemplateResult {
    const acts = nodeActions(n);
    return html`<section class="panel" data-panel="actions">
      <header class="panel-head"><div class="panel-titles"><h2 class="panel-title">Actions</h2><p class="panel-sub">Each one says first what it stops, removes and keeps.</p></div></header>
      <div class="sp-acts">
        ${acts.filter((a) => !a.danger).map((a) => html`<button type="button" class="btn" data-action=${a.action} @click=${() => this.dialog?.open(n, a.action)}>${a.label}</button>`)}
        <button type="button" class="btn" data-action="logs" @click=${() => openWindow('logs', { node: n.id })}>${icon('doc')} Logs</button>
        <span class="grow"></span>
        ${acts.filter((a) => a.danger).map((a) => html`<button type="button" class="btn btn-danger-ghost" data-action=${a.action} @click=${() => this.dialog?.open(n, a.action)}>${a.label}</button>`)}
      </div>
    </section>`;
  }

  private async runTest(l: FleetLink): Promise<void> {
    this.testing = l.id;
    this.testErr = { ...this.testErr, [l.id]: '' };
    try {
      const r = await fleet.testLink(l.id);
      this.links = this.links.map((x) => (x.id === l.id ? r.link : x));
    } catch (e) {
      const d = describeError(e);
      if (d.status === 401) await checkSession(true);
      this.testErr = { ...this.testErr, [l.id]: d.status === 401 ? 'Sign in first: a link test is a write.' : d.message };
    } finally {
      this.testing = '';
    }
  }

  private linksPanel(n: FleetNode): TemplateResult {
    const nodes = this.fleetState!.nodes;
    const end = (id: string) => {
      const x = nodes.find((k) => k.id === id);
      return x ? nodeChip(x, { status: false }) : html`<span class="sp-end">${id === 'lan' ? 'LAN' : id === 'gw' ? 'rental gateway' : id === 'sw' ? 'fabric switch' : id}</span>`;
    };
    const own = (l: FleetLink) => l.kind === 'lan' && l.rtt_ms == null && (l.note ?? '').includes('controller runs');
    return html`<section class="panel" data-panel="links">
      <header class="panel-head"><div class="panel-titles"><h2 class="panel-title">Links</h2><p class="panel-sub">${n.inventory.cx7 == null ? 'No ConnectX network interface detected' : n.inventory.cx7}</p></div><div class="panel-tools"><a class="btn btn-ghost btn-sm" href="#/sparks/topology">Topology</a></div></header>
      ${this.links.length
        ? this.links.map((l) => {
            const t = l.test;
            return html`<div class="sp-lrow" data-link=${l.id}>
              <div class="row small">${end(l.a === n.id ? l.b : l.a)}<span class="muted">${l.kind === 'wan' ? l.speed : `${l.kind === 'fabric' ? 'fabric' : 'LAN'} · ${l.speed}`} · <span class=${l.state === 'up' ? 'ok-ink' : 'warn-ink'}>${l.state}</span></span></div>
              <div class="xs muted">${t ? html`last test <b class="num">${t.gbps == null ? 'no bandwidth' : `${t.gbps} Gb/s`}</b>${t.rtt_ms != null ? ` · RTT ${t.rtt_ms} ms` : ''} · ${since(t.at)}${t.note ? html` · ${t.note}` : nothing}` : own(l) ? 'the controller runs on this Spark: no wire between them to test' : 'not tested yet'}</div>
              ${own(l) ? nothing : html`<button type="button" class="btn btn-sm" data-run-test=${l.id} ?disabled=${this.testing === l.id} @click=${() => void this.runTest(l)}>${this.testing === l.id ? 'Testing…' : t ? 'Run again' : 'Link test'}</button>`}
              ${this.testErr[l.id] ? html`<p class="xs err-ink" data-test-error>${this.testErr[l.id]}</p>` : nothing}
            </div>`;
          })
        : html`<p class="small muted">No link reported for ${n.alias}.</p>`}
    </section>`;
  }

  private servesPanel(n: FleetNode): TemplateResult {
    const f = this.fleetState!;
    const deps = f.deployments.filter((d) => d.members.includes(n.id));
    return html`<section class="panel" data-panel="serves">
      <header class="panel-head"><div class="panel-titles"><h2 class="panel-title">Serves</h2></div><div class="panel-tools"><a class="btn btn-ghost btn-sm" href="#/models">Models</a></div></header>
      ${deps.length
        ? deps.map((d) => {
            const i = d.members.indexOf(n.id);
            const others = d.members.filter((m) => m !== n.id).map((m) => f.nodes.find((x) => x.id === m)?.alias ?? m);
            const where = d.type === 'split' ? `stage ${i + 1} of ${d.members.length}${d.stages?.[i] ? ` · ${d.stages[i].layers} · ${d.stages[i].gib} GiB` : ''}` : d.type === 'replicas' ? `member ${i + 1} of ${d.members.length}, with ${others.join(', ')}` : d.type === 'role' ? (d.role ?? 'a role') : 'on this Spark alone';
            return html`<div class="sp-dep" data-dep=${d.id}><div class="row">${typeBadge(d.type)}<b>${d.name}</b></div><div class="xs muted">${where} · ${d.pack || d.model} · <span class=${d.status === 'serving' ? 'ok-ink' : 'warn-ink'}>${d.status_text}</span></div></div>`;
          })
        : html`<p class="small muted">${n.alias} serves nothing.</p>`}
    </section>`;
  }

  private inventoryPanel(n: FleetNode): TemplateResult {
    const inv = n.inventory;
    const v = (x: string | null) => (x == null ? html`<span class="muted">${NOT_READ}</span>` : x);
    const p = n.pairing;
    const trust = p.state === 'local' ? 'this machine: the controller runs on it' : p.state === 'paired' ? html`paired by ${p.via}${p.paired_at ? ` ${since(p.paired_at)}` : ''}<div class="xs faint num">${p.fingerprint ? `${p.fingerprint.slice(0, 16)}…` : ''}${p.host_key ? ` · ${p.host_key}` : ''}</div>` : html`<span class="warn-ink">not paired</span>`;
    const invSub =
      n.inventory_source === 'agent'
        ? 'Reported by TandemNode'
        : n.inventory_source === 'process'
          ? 'Read locally by TandemApp'
          : n.inventory_source === 'none'
            ? 'Inventory unavailable'
            : 'as its TandemNode agent read it';
    return html`<section class="panel" data-panel="inventory">
      <header class="panel-head"><div class="panel-titles"><h2 class="panel-title">Inventory</h2><p class="panel-sub">${invSub}</p></div></header>
      <dl class="kv">
        <div><dt>DMI model</dt><dd>${n.dmi || NOT_READ}</dd></div>
        <div><dt>hardware</dt><dd>${n.hw}</dd></div>
        <div><dt>serial</dt><dd class="num">${v(inv.serial)}</dd></div>
        <div><dt>node id</dt><dd class="num">${n.id}</dd></div>
        <div><dt>OS</dt><dd>${v(inv.os)}</dd></div>
        <div><dt>kernel</dt><dd class="num">${v(inv.kernel)}</dd></div>
        <div><dt>driver / CUDA</dt><dd class="num">${v(inv.driver)} / ${v(inv.cuda)}</dd></div>
        <div><dt>TandemLLM</dt><dd class="num">${n.version || NOT_READ}</dd></div>
        <div><dt>disks</dt><dd>${v(inv.disk)}</dd></div>
        <div><dt>NICs</dt><dd>${v(inv.nics)}</dd></div>
        <div><dt>CX7</dt><dd>${inv.cx7 ?? html`<span class="muted">No ConnectX network interface detected</span>`}</dd></div>
        <div><dt>trust</dt><dd>${trust}</dd></div>
        <div><dt>in the fleet</dt><dd>since ${new Date(n.since * 1000).toLocaleDateString('en-GB')} (${span(Date.now() / 1000 - n.since)})</dd></div>
      </dl>
    </section>`;
  }

  // ---- TandemEngine per-Spark update ---------------------------------------------------------------
  private scheduleEngPoll(): void {
    this.stopEngPoll();
    if (!this.isConnected) return;
    this.engPoll = setTimeout(() => void this.loadEngineUpdate(false), 2000);
  }

  private async loadEngineUpdate(refresh: boolean): Promise<void> {
    const id = this.nodeId;
    if (!id) return;
    const seq = ++this.engViewSeq;
    const checkSeq = refresh ? ++this.engCheckSeq : -1;
    if (refresh) {
      this.engChecking = true;
      this.engErr = '';
    }
    try {
      const wasActive = isEngineJobActive(this.engineUpd?.job);
      const u = await fleet.engineUpdate(id, refresh);
      if (!this.isConnected || seq !== this.engViewSeq || id !== this.nodeId) return;
      this.engineUpd = u;
      this.engErr = '';
      if (isEngineJobActive(u.job)) {
        this.scheduleEngPoll();
      } else {
        this.stopEngPoll();
        if (wasActive) {
          refreshFleet();
          this.reload();
        }
      }
    } catch (e) {
      if (!this.isConnected || seq !== this.engViewSeq || id !== this.nodeId) return;
      const d = describeError(e);
      if (d.status !== 404) this.engErr = d.message;
      if (isEngineJobActive(this.engineUpd?.job)) this.scheduleEngPoll();
    } finally {
      if (refresh && checkSeq === this.engCheckSeq) this.engChecking = false;
    }
  }

  private openEnginePlan(): void {
    this.engPlanSeq++;
    this.engPlanning = false;
    this.engApplying = false;
    this.engPlan = null;
    this.engPlanErr = '';
    this.engSignIn = false;
    this.engWhen = (this.engineUpd?.inflight ?? 0) > 0 ? 'idle' : 'now';
    void this.updateComplete.then(() => {
      if (this.engDialog && !this.engDialog.open) this.engDialog.showModal();
    });
    void this.fetchEnginePlan();
  }

  private closeEngineDialog(): void {
    this.engPlanSeq++;
    this.engApplySeq++;
    this.engPlanning = false;
    this.engApplying = false;
    this.engDialog?.close();
    this.engPlanErr = '';
    this.engSignIn = false;
  }

  private async fetchEnginePlan(): Promise<void> {
    const id = this.nodeId;
    if (!id || this.engPlanning) return;
    const seq = ++this.engPlanSeq;
    this.engPlanning = true;
    this.engPlan = null;
    this.engPlanErr = '';
    this.engSignIn = false;
    try {
      const p = await fleet.engineUpdatePlan(id, { channel: this.engChannel });
      if (!this.isConnected || seq !== this.engPlanSeq || id !== this.nodeId) return;
      this.engPlan = p;
      this.engWhen = p.default_when;
    } catch (e) {
      if (!this.isConnected || seq !== this.engPlanSeq || id !== this.nodeId) return;
      const d = describeError(e);
      if (d.status === 401) {
        await checkSession(true);
        this.engSignIn = true;
      } else {
        this.engPlanErr = d.message;
      }
    } finally {
      if (seq === this.engPlanSeq) this.engPlanning = false;
    }
  }

  private async applyEngineUpdate(): Promise<void> {
    const id = this.nodeId;
    const p = this.engPlan;
    if (!id || !p?.plan?.confirm || this.engApplying) return;
    const seq = ++this.engApplySeq;
    this.engApplying = true;
    this.engPlanErr = '';
    this.engSignIn = false;
    try {
      const r = await fleet.engineUpdateApply(id, { ref: p.ref, confirm: p.plan.confirm, when: this.engWhen });
      if (!this.isConnected || seq !== this.engApplySeq || id !== this.nodeId) return;
      // Bump view seq so any in-flight 10s MonitorPage.load() cannot clobber the newly started job.
      this.engViewSeq++;
      if (this.engineUpd && r.job) this.engineUpd = { ...this.engineUpd, job: r.job };
      this.closeEngineDialog();
      refreshFleet();
      this.scheduleEngPoll();
    } catch (e) {
      if (!this.isConnected || seq !== this.engApplySeq || id !== this.nodeId) return;
      const d = describeError(e);
      if (d.status === 401) {
        await checkSession(true);
        this.engSignIn = true;
      } else {
        this.engPlanErr = d.message;
        // Confirm tokens are single-use or time-limited: clear stale plan on 409 so user refreshes.
        if (d.status === 409) this.engPlan = null;
      }
    } finally {
      if (seq === this.engApplySeq) this.engApplying = false;
    }
  }

  private engineUpdatePanel(n: FleetNode): TemplateResult | typeof nothing {
    const u = this.engineUpd;
    if (!u || !u.detected) return nothing;
    const choices = engineChannelChoices(u);
    const picked = choices.find((c) => c.id === this.engChannel) ?? choices[0];
    const ctl = engineControlBadge(u.current.control_kind);
    const active = isEngineJobActive(u.job);
    const j = u.job;
    const helpLink =
      u.current.control_kind === 'agent' || (u.current.control_kind === 'none' && n.pairing.state !== 'local')
        ? html` <a href="#/add-engine">Add engine</a>`
        : html` <a href="#/health">Health</a>`;
    return html`<section class="panel" data-panel="engine-update">
      <header class="panel-head">
        <div class="panel-titles">
          <div class="row eng-upd-head">
            <h2 class="panel-title">TandemEngine</h2>
            <span class="app-state is-${ctl.tone}" data-eng-control=${u.current.control_kind}>${ctl.label}</span>
          </div>
          <p class="panel-sub" data-eng-upd-current>${engineCurrentLine(u)}</p>
        </div>
        <button type="button" class="btn btn-ghost btn-sm" data-act="eng-upd-check" ?disabled=${this.engChecking || active} @click=${() => void this.loadEngineUpdate(true)}>${this.engChecking ? 'Checking…' : 'Check now'}</button>
      </header>
      <div class="app-upd-channels" role="radiogroup" aria-label="TandemEngine update channel">
        ${choices.map(
          (c) => html`<label class="app-upd-ch ${this.engChannel === c.id ? 'is-on' : ''} ${c.ready ? '' : 'is-dis'}" data-eng-channel=${c.id}>
            <input type="radio" name="eng-upd-ch" .checked=${this.engChannel === c.id} ?disabled=${active} @change=${() => (this.engChannel = c.id)} />
            <div class="app-upd-ch-head">
              <span class="app-upd-ch-title">${c.title}</span>
              <span class="app-state is-${c.tone}">${c.badge}</span>
            </div>
            <div class="app-upd-ch-target num">${c.target}${c.linkUrl ? html` · <a href=${c.linkUrl} target="_blank" rel="noopener noreferrer">${c.linkLabel}</a>` : nothing}</div>
            <div class="xs muted">${c.sub}</div>
          </label>`,
        )}
      </div>
      ${!u.current.can_upgrade && u.current.why_not
        ? html`<p class="xs warn-ink eng-upd-note" data-eng-why-not>⚠ ${sayText(u.current.why_not)}${helpLink}</p>`
        : nothing}
      ${u.check_error ? html`<p class="xs warn-ink" data-eng-check-err>⚠ ${u.check_error}</p>` : nothing}
      <div class="app-acts eng-upd-acts">
        <button type="button" class="btn btn-primary" data-act="eng-upd-review" ?disabled=${!picked.ready || active || this.engPlanning} @click=${() => this.openEnginePlan()}>${engineUpdateButtonLabel(u, this.engChannel, this.engPlanning)}</button>
        ${u.inflight > 0 ? html`<span class="xs muted">${u.inflight} request${u.inflight === 1 ? '' : 's'} in flight</span>` : u.deployments.length ? html`<span class="xs muted">Serving ${u.deployments.length} model${u.deployments.length === 1 ? '' : 's'} · idle</span>` : nothing}
      </div>
      ${this.engErr ? html`<p class="small err-ink" role="alert" data-eng-upd-error>${this.engErr}</p>` : nothing}
      ${j
        ? html`<div class="app-job app-upd-job" data-eng-upd-job=${j.state}>
            <ol class="app-steps">${engineJobSteps(j).map((s) => html`<li class="is-${s.state}" data-eng-step=${s.id} data-state=${s.state}><span aria-hidden="true">${STEP_GLYPH[s.state]}</span><span>${s.label}${s.detail ? html` <span class="muted xs">· ${s.detail}</span>` : nothing}</span></li>`)}</ol>
            <p class="small ${j.state === 'done' ? 'ok-ink' : j.state === 'failed' || j.state === 'lost' ? 'err-ink' : ''}" data-eng-upd-summary>${engineJobSummary(j)}</p>
          </div>`
        : nothing}
    </section>`;
  }

  private engineUpdateDialog(n: FleetNode): TemplateResult {
    const p = this.engPlan;
    const tr = p?.plan ? planVersionTransition(p.plan) : null;
    return html`<dialog class="act-dialog" data-dialog="engine-update" aria-labelledby="eng-upd-title" @cancel=${() => this.closeEngineDialog()}>
      <form method="dialog" class="act-body" @submit=${(e: Event) => (e.preventDefault(), void this.applyEngineUpdate())}>
        <header class="act-head">
          <h2 id="eng-upd-title">Update TandemEngine on ${n.alias}</h2>
          ${nodeChip(n, { lg: true })}
        </header>
        ${this.engPlanning
          ? html`<p class="small muted">Reading upgrade plan from ${n.alias}…</p><div class="skeleton" style="height:120px"></div>`
          : p && p.plan
            ? html`<div class="eng-plan-diff" data-eng-plan-diff>
                <div class="eng-plan-ver num"><span>${tr!.from}</span><span class="muted" aria-hidden="true">→</span><b>${tr!.to}</b></div>
                <div class="row">
                  <span class="app-state is-${p.plan.venv === 'kept' ? 'ok' : 'warn'}">${p.plan.venv === 'kept' ? 'Python env kept' : 'Python env synced'}</span>
                  ${p.plan.to.engine_api ? html`<span class="xs muted num">API ${p.plan.to.engine_api}</span>` : nothing}
                </div>
              </div>
              <section class="act-sec is-impact">
                <h3 class="eyebrow">Traffic safety</h3>
                <ul>
                  <li>${p.inflight > 0 ? `${p.inflight} request${p.inflight === 1 ? '' : 's'} currently in flight on ${n.alias}.` : `No active requests in flight on ${n.alias}.`}</li>
                  ${p.deployments.map((d) => html`<li><b>${d.name}</b> (${d.type}): ${d.covered_elsewhere ? `new requests shift to ${d.covered_elsewhere}` : 'brief pause while the engine restarts'}.</li>`)}
                </ul>
              </section>
              ${p.plan.steps.length ? html`<section class="act-sec"><h3 class="eyebrow">Upgrade steps</h3><ul>${p.plan.steps.map((s) => html`<li>${s}</li>`)}</ul></section>` : nothing}
              ${p.plan.keeps.length ? html`<section class="act-sec is-keeps"><h3 class="eyebrow">Preserved</h3><ul>${p.plan.keeps.map((k) => html`<li>${k}</li>`)}</ul></section>` : nothing}
              ${p.plan.rollback ? html`<p class="xs ok-ink" data-eng-plan-rollback>✓ ${p.plan.rollback}</p>` : nothing}
              ${p.plan.warnings.length ? html`<section class="act-sec is-removes"><h3 class="eyebrow">Warnings</h3><ul>${p.plan.warnings.map((w) => html`<li>${w}</li>`)}</ul></section>` : nothing}
              <fieldset class="app-modes">
                <legend class="eyebrow">Restart timing</legend>
                <label class="app-mode ${this.engWhen === 'idle' ? 'is-on' : ''}">
                  <input type="radio" name="eng-when" value="idle" .checked=${this.engWhen === 'idle'} @change=${() => (this.engWhen = 'idle')} />
                  <b>When idle (recommended)</b>
                  <span class="xs muted">Waits for active generations to finish before restarting.</span>
                </label>
                <label class="app-mode ${this.engWhen === 'now' ? 'is-on' : ''}">
                  <input type="radio" name="eng-when" value="now" .checked=${this.engWhen === 'now'} @change=${() => (this.engWhen = 'now')} />
                  <b>Restart now</b>
                  <span class="xs muted">Restarts immediately after staging the revision.</span>
                </label>
              </fieldset>`
            : nothing}
        ${this.engSignIn ? signInCard('Updating TandemEngine') : nothing}
        ${this.engPlanErr ? html`<p class="small err-ink" role="alert" data-eng-plan-err>${this.engPlanErr}</p>` : nothing}
        <footer class="act-foot">
          <button type="button" class="btn btn-ghost" data-eng-cancel @click=${() => this.closeEngineDialog()}>Cancel</button>
          ${!p?.plan?.confirm && this.engPlanErr && !this.engPlanning ? html`<button type="button" class="btn" data-eng-retry @click=${() => void this.fetchEnginePlan()}>Refresh plan</button>` : nothing}
          ${p?.plan?.confirm ? html`<button type="submit" class="btn btn-primary" data-eng-apply ?disabled=${this.engApplying}>${this.engApplying ? 'Starting upgrade…' : `Update to ${p.target_label}`}</button>` : nothing}
        </footer>
      </form>
    </dialog>`;
  }

  private page(): TemplateResult {
    const n = this.node;
    if (!this.fleetState) return html`<div class="skeleton" style="height:240px"></div>`;
    if (!n)
      return html`<nav class="xs muted sp-crumb"><a href="#/sparks">Sparks</a></nav><header class="page-head" data-page="spark-gone"><div class="eyebrow">Fleet · Spark</div><h1>Not in the fleet</h1><p class="page-sub">No Spark ${this.nodeId} is paired with this controller: it was forgotten or released.</p></header><a class="btn" href="#/sparks">All Sparks</a>`;
    return html`${this.header(n)}${this.edit ? this.editPanel(n) : nothing}${this.banners(n)}
      <div class="g-wide">
        <div class="mon-col">${this.chartsPanel(n)}${this.actionsPanel(n)}${this.linksPanel(n)}</div>
        <div class="mon-col">${this.servesPanel(n)}${this.engineUpdatePanel(n)}${this.inventoryPanel(n)}</div>
      </div>
      <p class="xs faint mon-foot">read ${clock(Date.now() / 1000)} · every 10 s while live</p>`;
  }

  render() {
    const n = this.node;
    // the dialog stays when the Spark leaves the fleet (forget, release): its result is read there
    return html`${this.page()}<qse-node-action @qse-action-done=${() => this.reload()}></qse-node-action>${n ? this.engineUpdateDialog(n) : nothing}`;
  }
}

declare global {
  interface HTMLElementTagNameMap {
    'qse-spark-node': QseSparkNode;
  }
}
