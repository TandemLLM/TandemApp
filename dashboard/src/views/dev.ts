// Dev — the LM Studio-style developer view: a live log console, the recent requests
// with a to-scale timing bar, the server's effective configuration, and a test request box
// that goes through the public chat endpoint like every other client.
//
// VIS-254: with a fleet (two Sparks or more) a source picker leads the page (`?node=`): This server
// (all of the above, as before), All Sparks or one Spark. A Spark's log is its agent's and engines'
// lines through the controller (/v1/fleet/logs, read every 2 s), All Sparks interleaves them by
// time with each line's Spark chip; the requests then come from the controller's ledger, filtered
// to that Spark, with Spark and deployment columns (this server's own rows are attributed to its
// Spark, lib/where.ts); the configuration is what the controller knows of that Spark (its
// inventory, its release, what it serves with which pack and window).

import { html, nothing, type TemplateResult } from 'lit';
import { customElement, property, state } from 'lit/decorators.js';
import { repeat } from 'lit/directives/repeat.js';
import { api, describeError } from '../api/client';
import type { ChatMetrics, ChatTimings, ChatUsage, LogLevel, LogLine, RequestRow, ServerSystem } from '../api/types';
import { fleet as fleetApi, type FleetNode, type LogLevel as FleetLevel } from '../api/fleet';
import { onFleet, type FleetState } from '../lib/fleet-state';
import { hereNode, isFleet, rowWhere } from '../lib/where';
import { nodeChip } from '../ui/node-chip';
import { setParams } from '../lib/router';
import { exact, fixed, money, ms, NOT_REPORTED, pct, tps, timeShort, dateTimeShort } from '../lib/format';
import { poll, type Poller } from '../lib/poll';
import { isReplay } from '../lib/cache-source';
import { CannotSave, canSave, exportName, LOGS_EXPORT, saveFile, sentence } from '../lib/log-export';
import '../ui/speed-check';
import { readJsonStream, ResumableStream, type StreamState } from '../lib/sse';
import { badge } from '../lib/supervisor';
import { LightElement, type Loadable } from '../ui/base';
import { copyButton, icon, panel, skeleton, errorState, emptyState } from '../ui/bits';
import { supBadge } from '../ui/sup-events';

const ROW_H = 22;
const MAX_LINES = 10_000;
const LEVELS: LogLevel[] = ['debug', 'info', 'warning', 'error'];

/** a line of the console; a Spark's (VIS-254) names it */
type ConsoleLine = (LogLine & { node?: string }) | { seq: number; gap: number };
const FLEET_LEVEL: Record<LogLevel, FleetLevel> = { debug: 'debug', info: 'info', warning: 'warn', error: 'error' };
const FROM_FLEET: Record<FleetLevel, LogLevel> = { debug: 'debug', info: 'info', warn: 'warning', error: 'error' };

@customElement('qse-dev')
export class QseDev extends LightElement {
  @property({ attribute: false }) params: URLSearchParams = new URLSearchParams();

  // console
  @state() private lines: ConsoleLine[] = [];
  @state() private level: LogLevel = 'info';
  @state() private grep = '';
  @state() private follow = true;
  @state() private pending = 0;
  @state() private wrap = false;
  @state() private streamState: StreamState = 'closed';
  @state() private scrollY = 0;
  @state() private viewportH = 420;
  @state() private selectedLog: (LogLine & { node?: string }) | null = null;
  private stream: ResumableStream | null = null;
  private maxSeq = 0;
  private grepTimer: ReturnType<typeof setTimeout> | null = null;
  // the export of the whole log (SRV-803)
  @state() private exporting = false;
  @state() private exportError: { endpoint: string; message: string; cannotSave: boolean } | null = null;
  /** the name of the file the last good export handed to the browser */
  @state() private exportSaved: string | null = null;
  /** VIS-254: the fleet, and the Sparks' log read every 2 s when one or all are picked */
  @state() private fleet: FleetState | null = null;
  private offFleet: (() => void) | null = null;
  private fleetLog: Poller | null = null;
  private fleetSeen = new Set<string>();

  // requests
  @state() private requests: Loadable<RequestRow[]> = { state: 'loading' };
  @state() private expanded: number | null = null;
  @state() private nextBefore: number | null = null;
  /** VIS-60: list TandemLLM's own calls too (each names the request it served) */
  @state() private showInternal = false;
  @state() private loadingMore = false;
  private reqPoll: Poller | null = null;

  // config
  @state() private system: Loadable<ServerSystem> = { state: 'loading' };
  @state() private cfgSearch = '';

  // test box
  @state() private prompt = 'Say hi in one line.';
  @state() private maxTokens = 256;
  @state() private thinking = false;
  @state() private testState: 'idle' | 'running' | 'done' | 'error' = 'idle';
  @state() private reasoning = '';
  @state() private answer = '';
  @state() private testResult: { usage?: ChatUsage; timings?: ChatTimings; metrics?: ChatMetrics } | null = null;
  @state() private testError: string | null = null;
  private testCtrl: AbortController | null = null;

  connectedCallback(): void {
    super.connectedCallback();
    this.source = this.pickedSource();
    this.openLog();
    this.reqPoll = poll(() => this.loadRequests(), 10_000);
    this.reqPoll.start();
    void this.loadSystem();
    this.offFleet = onFleet((f) => {
      const was = isFleet(this.fleet);
      this.fleet = f;
      // a fleet that shrank to one Spark is this server again
      if (was !== isFleet(f) && this.source !== 'here') this.switchSource();
    });
  }
  disconnectedCallback(): void {
    if (this.grepTimer) clearTimeout(this.grepTimer);
    this.grepTimer = null;
    this.stream?.close();
    this.fleetLog?.stop();
    this.reqPoll?.stop();
    this.reqSeq += 1;
    this.resetSeq += 1;
    this.loadingMore = false;
    this.testCtrl?.abort();
    this.offFleet?.();
    super.disconnectedCallback();
  }

  // ---- VIS-254: the source ----------------------------------------------------------------------
  /** `here` (this server), `all` (every Spark, interleaved) or a Spark's id */
  private source = 'here';
  private pickedSource(): string {
    const n = this.params.get('node');
    return n && /^[a-z0-9][a-z0-9._-]{0,63}$/i.test(n) ? n : 'here';
  }
  private get fleetSource(): boolean {
    return this.source !== 'here' && isFleet(this.fleet);
  }
  private switchSource(): void {
    this.source = isFleet(this.fleet) ? this.pickedSource() : 'here';
    this.resetSeq += 1;
    this.loadingMore = false;
    this.requests = { state: 'loading' };
    this.nextBefore = null;
    this.expanded = null;
    this.openLog();
    void this.reqPoll?.refresh();
  }
  /** the console's feed: this server's stream, or the Sparks' lines through the controller */
  private openLog(resume = false): void {
    this.fleetLog?.stop();
    this.fleetLog = null;
    if (!this.fleetSource) return this.openStream(resume);
    this.stream?.close();
    this.stream = null;
    this.streamState = 'connecting';
    if (!resume) {
      this.lines = [];
      this.maxSeq = 0;
      this.pending = 0;
      this.fleetSeen.clear();
    }
    this.fleetLog = poll((cur) => this.loadFleetLog(cur), 2000);
    this.fleetLog.start();
  }
  private async loadFleetLog(isCurrent: () => boolean): Promise<void> {
    const node = this.source;
    try {
      const r = await fleetApi.logs({ node, level: FLEET_LEVEL[this.level], q: this.grep || undefined, limit: 500 });
      if (!isCurrent() || node !== this.source) return;
      this.streamState = 'open';
      for (const x of r.lines) {
        const key = `${x.t}|${x.node}|${x.source}|${x.msg}`;
        if (this.fleetSeen.has(key)) continue;
        if (this.fleetSeen.size >= MAX_LINES) {
          const oldest = this.fleetSeen.values().next().value;
          if (oldest !== undefined) this.fleetSeen.delete(oldest);
        }
        this.fleetSeen.add(key);
        this.maxSeq += 1;
        this.push({ seq: this.maxSeq, ts: new Date(x.t * 1000).toISOString(), level: FROM_FLEET[x.level], source: x.source, msg: x.msg, request_id: null, node: x.node });
      }
    } catch {
      if (isCurrent()) this.streamState = 'reconnecting';
    }
  }

  /** `#/dev?request=<id>` (the Live panel's Last 20 list): open that request's detail. */
  updated(changed: Map<string, unknown>): void {
    if (changed.has('params')) {
      if (this.pickedSource() !== this.source && isFleet(this.fleet)) this.switchSource();
      const rid = this.params.get('request');
      if (rid && rid !== this.jumped) {
        this.jumped = rid;
        void this.jumpToRequest(rid);
      }
    }
  }
  private jumped: string | null = null;

  // ---- console ------------------------------------------------------------------------------
  private openStream(resume = false): void {
    this.stream?.close();
    if (!resume) {
      this.lines = [];
      this.maxSeq = 0;
      this.pending = 0;
    }
    const s = new ResumableStream({
      url: (lastId) => api.logsUrl({ level: this.level, grep: this.grep || null, since: lastId, backlog: 500 }),
      onEvent: (ev) => {
        if (ev.event === 'log') {
          try {
            const line = JSON.parse(ev.data) as LogLine;
            if (line.seq <= this.maxSeq) return; // a duplicate after a reconnect
            this.maxSeq = line.seq;
            this.push(line);
          } catch {
            /* skip a malformed line */
          }
        } else if (ev.event === 'gap') {
          try {
            const g = JSON.parse(ev.data) as { dropped: number };
            this.push({ seq: this.maxSeq + 0.5, gap: g.dropped });
          } catch {
            /* ignore */
          }
        }
      },
      onState: (st) => {
        this.streamState = st;
        if (st === 'unauthorized') window.dispatchEvent(new CustomEvent('qse-unauthorized'));
      },
    });
    if (resume && this.stream?.lastId) s.lastId = this.stream.lastId;
    this.stream = s;
    s.start();
  }

  private push(line: ConsoleLine): void {
    const next = this.lines.length >= MAX_LINES ? this.lines.slice(this.lines.length - MAX_LINES + 1) : this.lines.slice();
    next.push(line);
    this.lines = next;
    if (this.follow) this.updateComplete.then(() => this.scrollToEnd());
    else this.pending++;
  }

  private scrollToEnd(): void {
    const el = this.querySelector<HTMLElement>('.console-scroll');
    if (el) el.scrollTop = el.scrollHeight;
  }

  private onConsoleScroll = (e: Event) => {
    const el = e.currentTarget as HTMLElement;
    this.scrollY = el.scrollTop;
    this.viewportH = el.clientHeight;
    const atEnd = el.scrollHeight - el.scrollTop - el.clientHeight < ROW_H * 2;
    if (!atEnd && this.follow) this.follow = false;
    if (atEnd && !this.follow && this.pending === 0) this.follow = true;
  };

  private resume(): void {
    this.follow = true;
    this.pending = 0;
    this.updateComplete.then(() => this.scrollToEnd());
  }

  private setLevel(l: LogLevel): void {
    this.level = l;
    this.openLog();
  }
  private setGrep(v: string): void {
    this.grep = v;
    if (this.grepTimer) clearTimeout(this.grepTimer);
    this.grepTimer = setTimeout(() => this.openLog(), 350);
  }

  /** SRV-803: save the engine's whole log as one text file. The engine builds it: a build header
   *  and every line its ring holds at every level, whatever this view's level, search and pause
   *  are. A refusal or an engine that does not answer shows in the panel and saves nothing. A good
   *  export leaves one line with the file's name: the page cannot see whether the browser kept the
   *  file, so the line also offers the engine's own copy. */
  private async exportLog(): Promise<void> {
    if (this.exporting) return;
    this.exporting = true;
    this.exportError = null;
    this.exportSaved = null;
    try {
      if (!canSave()) throw new CannotSave();
      const { name, blob } = await api.logsExport();
      const file = name ?? exportName(this.system.state === 'ready' ? this.system.data.engine.version : null);
      saveFile(blob, file);
      this.exportSaved = file;
    } catch (e) {
      if (e instanceof CannotSave) this.exportError = { endpoint: LOGS_EXPORT, message: 'This browser cannot save a file that the page hands it. Open the file from the engine instead.', cannotSave: true };
      else {
        const d = describeError(e);
        this.exportError = { endpoint: d.endpoint || LOGS_EXPORT, message: d.message, cannotSave: false };
      }
    } finally {
      this.exporting = false;
    }
  }

  /** The link to the engine's own attachment. The page holds no token: it is let in by where it
   *  runs or by its same-site session cookie, and a link to the same origin carries either. */
  private exportLink(cls = ''): TemplateResult {
    return html`<a class=${cls} href=${api.logsExportUrl()} target="_blank" rel="noopener" title="Get the log from the engine directly" data-log-export-link>${icon('external')} Open the file</a>`;
  }

  private renderExportSaved(): TemplateResult | typeof nothing {
    if (!this.exportSaved) return nothing;
    return html`<div class="console-export" data-log-export-saved>
      <div class="console-export-saved" role="status">
        <span>${icon('check')} Saved as <code>${this.exportSaved}</code></span>
        ${this.exportLink()}
        <button class="btn btn-ghost btn-sm" @click=${() => (this.exportSaved = null)}>Dismiss</button>
      </div>
    </div>`;
  }

  private renderExportError(): TemplateResult | typeof nothing {
    const x = this.exportError;
    if (!x) return nothing;
    return html`<div class="console-export" data-log-export-error>
      <div class="state state-error" role="alert">
        <div class="state-title">${icon('warn')} <span>Could not export the log from <code>${x.endpoint}</code></span></div>
        <div class="state-body">${sentence(x.message)} No file was saved.</div>
        <div class="console-export-actions">
          ${x.cannotSave
            ? this.exportLink('btn')
            : html`<button class="btn" @click=${() => this.exportLog()}>${icon('refresh')} Try again</button>`}
          <button class="btn btn-ghost" @click=${() => (this.exportError = null)}>Dismiss</button>
        </div>
      </div>
    </div>`;
  }

  private highlight(msg: string): TemplateResult | string {
    if (!this.grep) return msg;
    const q = this.grep.toLowerCase();
    const parts: (string | TemplateResult)[] = [];
    let i = 0;
    const lower = msg.toLowerCase();
    for (;;) {
      const j = lower.indexOf(q, i);
      if (j < 0) break;
      parts.push(msg.slice(i, j), html`<mark>${msg.slice(j, j + q.length)}</mark>`);
      i = j + q.length;
    }
    parts.push(msg.slice(i));
    return html`${parts}`;
  }

  private renderConsole(): TemplateResult {
    const total = this.lines.length;
    const virtual = !this.wrap;
    let first = 0;
    let last = total;
    if (virtual) {
      first = Math.max(0, Math.floor(this.scrollY / ROW_H) - 10);
      last = Math.min(total, Math.ceil((this.scrollY + this.viewportH) / ROW_H) + 10);
    } else if (total > 600) first = total - 600;
    const slice = this.lines.slice(first, last);
    const stateLabel: Record<StreamState, string> = { connecting: 'connecting', open: 'live', reconnecting: 'reconnecting', closed: 'closed', unauthorized: 'refused (401)', error: 'reconnecting' };

    const tools = html`
      <div class="seg" role="radiogroup" aria-label="level">
        ${LEVELS.map((l) => html`<button role="radio" aria-checked=${this.level === l} class="seg-btn ${this.level === l ? 'is-on' : ''}" @click=${() => this.setLevel(l)}>${l}</button>`)}
      </div>
      <label class="field field-search"><span class="sr-only">Search</span>${icon('search')}<input type="search" placeholder="search (server-side)" .value=${this.grep} @input=${(e: Event) => this.setGrep((e.target as HTMLInputElement).value)} /></label>
      <button class="btn btn-ghost btn-sm ${this.follow ? 'is-on' : ''}" title=${this.follow ? 'Pause' : 'Follow'} aria-pressed=${this.follow} @click=${() => (this.follow ? (this.follow = false) : this.resume())}>${this.follow ? icon('pause') : icon('play')} ${this.follow ? 'following' : 'paused'}</button>
      <button class="btn btn-ghost btn-sm ${this.wrap ? 'is-on' : ''}" title="Wrap long lines" aria-pressed=${this.wrap} @click=${() => (this.wrap = !this.wrap)}>${icon('wrap')}</button>
      <button class="btn btn-ghost btn-sm" title="Clear view" @click=${() => ((this.lines = []), (this.pending = 0))}>${icon('trash')}</button>
      <button class="btn btn-ghost btn-sm" title="Export the whole log as a text file" aria-busy=${this.exporting} ?disabled=${this.exporting} data-log-export @click=${() => this.exportLog()}>${icon('down')} Export</button>
    `;
    const body = html`
      ${this.renderExportSaved()}${this.renderExportError()}
      <div class="console ${this.wrap ? 'is-wrap' : ''}" data-state=${this.streamState}>
        <div class="console-status"><span class="dot dot-${this.streamState}"></span>${stateLabel[this.streamState]} · <span class="num">${total}</span> lines${this.streamState === 'reconnecting' || this.streamState === 'error' ? html` · resuming after <code>${this.stream?.lastId ?? '—'}</code>` : nothing}</div>
        <div class="console-scroll" @scroll=${this.onConsoleScroll} tabindex="0" role="log" aria-live="off">
          <div class="console-spacer" style="height:${virtual ? total * ROW_H : 'auto'}px">
            <div class="console-rows" style="transform:translateY(${virtual ? first * ROW_H : 0}px)">
              ${repeat(
                slice,
                (l) => l.seq,
                (l) =>
                  'gap' in l
                    ? html`<div class="log-line log-gap" style="height:${ROW_H}px">gap: ${l.gap} lines dropped</div>`
                    : html`<div class="log-line level-${l.level} ${this.selectedLog?.seq === l.seq ? 'is-selected' : ''}" data-seq=${l.seq} data-node=${l.node ?? nothing} style=${virtual ? `height:${ROW_H}px` : ''} @click=${(e: Event) => !(e.target as HTMLElement).closest('a,button') && (this.selectedLog = this.selectedLog?.seq === l.seq ? null : l)}>
                        <span class="log-ts">${timeShort(l.ts)}</span>
                        ${l.node ? html`<span class="log-node">${this.chipOf(l.node)}</span>` : nothing}
                        <span class="log-tag tag-${l.source}">${l.source}</span>
                        <span class="log-msg">${l.request_id && l.source === 'req'
                          ? html`<a href="#/dev" class="log-req" @click=${(e: Event) => {
                              e.preventDefault();
                              this.jumpToRequest(l.request_id as string);
                            }}>${this.highlight(l.msg)}</a>`
                          : this.highlight(l.msg)}</span>
                        <span class="log-copy">${copyButton(`${l.ts} ${l.level} ${l.msg}`, 'Copy line')}</span>
                      </div>`,
              )}
            </div>
          </div>
        </div>
        ${this.selectedLog
          ? html`<div class="wm-log-detail" data-dev-log-detail>
              <div class="wm-log-detail-h">
                <span class="xs muted num">${this.selectedLog.ts} · ${this.selectedLog.source} · ${this.selectedLog.level}</span>
                <span class="grow"></span>
                ${copyButton(`${this.selectedLog.ts} ${this.selectedLog.level} ${this.selectedLog.msg}`, 'Copy full message')}
                <button type="button" class="btn btn-ghost btn-sm" @click=${() => (this.selectedLog = null)}>Close</button>
              </div>
              <pre class="wm-log-detail-msg xs">${this.selectedLog.msg}</pre>
            </div>`
          : nothing}
        ${!this.follow && this.pending > 0 ? html`<button class="chip chip-float" @click=${() => this.resume()}>${icon('down')} ${this.pending} new line${this.pending === 1 ? '' : 's'}</button>` : nothing}
        ${total === 0 && this.streamState === 'open' ? html`<div class="console-empty">No lines at this level yet.</div>` : nothing}
      </div>
    `;
    const sub = !this.fleetSource ? "the engine's log, live; no prompt or answer text is ever logged" : this.source === 'all' ? "every Spark's agent and engines, interleaved by time, read every 2 s through the controller" : `${this.chipAlias(this.source)}'s agent and engines, read every 2 s through the controller`;
    return panel('Log', body, { sub, tools, cls: 'panel-console', id: 'console' });
  }

  private async jumpToRequest(rid: string): Promise<void> {
    const find = () => (this.requests.state === 'ready' ? this.requests.data.find((r) => r.request_id === rid) : undefined);
    let row = find();
    if (!row) {
      // A request that just finished is not in the table until the next poll: fetch now.
      await this.reqPoll?.refresh();
      row = find();
    }
    if (row) {
      this.expanded = row.id;
      await this.updateComplete;
      this.querySelector(`[data-req="${row.id}"]`)?.scrollIntoView({ block: 'center', behavior: 'smooth' });
    }
  }

  // ---- requests -----------------------------------------------------------------------------
  private reqSeq = 0;
  private moreSeq = 0;
  private resetSeq = 0;

  private setShowInternal(checked: boolean): void {
    this.showInternal = checked;
    this.resetSeq += 1;
    this.loadingMore = false;
    this.requests = { state: 'loading' };
    this.nextBefore = null;
    void this.loadRequests();
  }

  private async loadRequests(): Promise<void> {
    // reachable both from the poll and from the 'show internal' toggle calling loadRequests()
    // directly: the newest call owns the table, a response whose internal flag was since toggled is discarded.
    const my = ++this.reqSeq;
    const resetGen = this.resetSeq;
    const internal = this.showInternal; // captured before the await
    const mine = () => my === this.reqSeq && resetGen === this.resetSeq && internal === this.showInternal;
    const from = this.ledgerQuery();
    try {
      const r = await api.requests({ limit: 25, internal, ...from });
      if (!mine()) return;
      if (this.requests.state === 'ready') {
        // Keep the older pages already loaded: merge newest-first by id.
        const seen = new Set(r.requests.map((x) => x.id));
        const older = this.requests.data.filter((x) => !seen.has(x.id) && x.id < (r.requests[r.requests.length - 1]?.id ?? Infinity));
        this.requests = { state: 'ready', data: [...r.requests, ...older] };
      } else {
        this.requests = { state: 'ready', data: r.requests };
        this.nextBefore = r.next_before;
      }
      if (this.nextBefore == null && r.next_before != null && this.requests.data.length <= 25) this.nextBefore = r.next_before;
    } catch (e) {
      if (!mine()) return;
      const d = describeError(e);
      this.requests = { state: 'error', endpoint: d.endpoint, message: d.message };
    }
  }

  private async loadMore(): Promise<void> {
    if (this.requests.state !== 'ready' || this.nextBefore == null) return;
    const my = ++this.moreSeq;
    const resetGen = this.resetSeq;
    const source = this.source;
    const from = this.ledgerQuery();
    const fromKey = JSON.stringify(from);
    const before = this.nextBefore;
    const internal = this.showInternal;
    this.loadingMore = true;
    try {
      const r = await api.requests({ limit: 25, before, internal, ...from });
      if (
        my !== this.moreSeq ||
        resetGen !== this.resetSeq ||
        internal !== this.showInternal ||
        source !== this.source ||
        fromKey !== JSON.stringify(this.ledgerQuery()) ||
        this.requests.state !== 'ready'
      ) return;
      const seen = new Set(this.requests.data.map((x) => x.id));
      this.requests = { state: 'ready', data: [...this.requests.data, ...r.requests.filter((x) => !seen.has(x.id))] };
      this.nextBefore = r.next_before;
    } catch {
      /* the next poll shows the error state */
    } finally {
      if (my === this.moreSeq && resetGen === this.resetSeq) this.loadingMore = false;
    }
  }

  /** VIS-254: this server's ledger, or the controller's for a Spark or all of them */
  private ledgerQuery(): { ledger: 'here' | 'fleet'; node?: string | null } {
    if (!this.fleetSource) return { ledger: 'here' };
    return { ledger: 'fleet', node: this.source === 'all' ? null : this.source };
  }
  private chipAlias(id: string): string {
    return this.fleet?.nodes.find((n) => n.id === id)?.alias ?? id;
  }
  private chipOf(id: string | null): TemplateResult | typeof nothing {
    const n = id ? this.fleet?.nodes.find((x) => x.id === id) : null;
    return n ? nodeChip(n, { status: false }) : id ? html`<span class="muted small">${id}</span>` : nothing;
  }

  /** the source picker: This server, All Sparks, each Spark */
  private renderSource(): TemplateResult | typeof nothing {
    const f = this.fleet;
    if (!isFleet(f)) return nothing;
    const here = hereNode(f);
    const pick = (v: string) => setParams({ node: v === 'here' ? null : v, request: null });
    const on = (v: string) => this.source === v;
    return html`<div class="dev-source" role="radiogroup" aria-label="Log and requests of" data-dev-source>
      <span class="eyebrow">Of</span>
      <button type="button" role="radio" class="dev-src ${on('here') ? 'is-on' : ''}" aria-checked=${on('here')} data-src="here" @click=${() => pick('here')}>This server${here ? html` · ${nodeChip(here, { status: false })}` : nothing}</button>
      <button type="button" role="radio" class="dev-src ${on('all') ? 'is-on' : ''}" aria-checked=${on('all')} data-src="all" @click=${() => pick('all')}>All Sparks</button>
      ${f.nodes.map((n: FleetNode) => html`<button type="button" role="radio" class="dev-src ${on(n.id) ? 'is-on' : ''}" aria-checked=${on(n.id)} data-src=${n.id} @click=${() => pick(n.id)}>${nodeChip(n)}</button>`)}
    </div>`;
  }

  private renderRequests(): TemplateResult {
    const r = this.requests;
    const fleet = isFleet(this.fleet) ? this.fleet : null;
    const cols = fleet ? 13 : 11;
    const body = (() => {
      if (r.state === 'loading') return skeleton(6);
      if (r.state === 'error') return errorState(r.endpoint, r.message, () => this.reqPoll?.refresh());
      if (r.state === 'empty' || r.data.length === 0) return emptyState('No requests in the ledger yet', 'The first chat through the engine shows up here within ten seconds.');
      return html`<div class="table-scroll">
          <table class="table table-req">
            <thead>
              <tr><th>Time</th>${fleet ? html`<th>Spark</th><th>Deployment</th>` : nothing}<th>Client</th><th>Endpoint</th><th>Finish</th><th class="num-col">Prompt</th><th class="num-col">Cached</th><th class="num-col">Out</th><th class="num-col">Reasoning</th><th class="num-col">TTFT</th><th class="num-col">Decode</th><th class="num-col">tok/blk</th></tr>
            </thead>
            <tbody>
              ${repeat(
                r.data,
                (x) => x.id,
                (x) => html`<tr class="req-row ${this.expanded === x.id ? 'is-open' : ''} ${x.status >= 400 ? 'is-failed' : ''}" data-req=${x.id} tabindex="0" aria-expanded=${this.expanded === x.id}
                    @click=${() => (this.expanded = this.expanded === x.id ? null : x.id)}
                    @keydown=${(e: KeyboardEvent) => (e.key === 'Enter' || e.key === ' ') && (e.preventDefault(), (this.expanded = this.expanded === x.id ? null : x.id))}>
                    <td class="num">${timeShort(x.ts)}</td>
                    ${fleet ? this.whereCells(x) : nothing}
                    <td>${x.client.label ?? x.client.id}${x.client.label !== x.client.kind ? html`<span class="muted"> ${x.client.kind}</span>` : nothing}${x.parent_request ? html`<span class="muted live-sub clip" title=${`served ${x.parent_request}`}>for ${x.parent_request.slice(0, 18)}…</span>` : nothing}</td>
                    <td>${x.backend ? html`<span class="proxy-tag ${x.l2 ? 'is-l2' : ''}" data-backend=${x.backend.id} data-l2=${x.l2?.join ?? ''} title=${`relayed to ${x.backend.label ?? x.backend.id}, measured at the proxy${x.l2 ? `; queue, prefill and decode from the engine's plugin (${x.l2.join})${x.l2.preemptions ? `, ${x.l2.preemptions} preempted` : ''}` : ''}`}>${x.backend.label ?? x.backend.id}</span> ` : nothing}${x.endpoint}${x.stream ? '' : html`<span class="muted"> sync</span>`}${x.thinking ? html` <span class="tag tag-think">think</span>` : nothing}${x.tool_calls ? html` <span class="tag">tools ${x.tool_calls}</span>` : nothing} ${supBadge(badge(x.conductor), this.expanded === x.id, () => (this.expanded = this.expanded === x.id ? null : x.id))}</td>
                    <td><span class="finish finish-${x.finish_reason ?? 'none'}">${x.finish_reason ?? x.status}</span></td>
                    <td class="num-col num">${exact(x.prompt_tokens)}</td>
                    <td class="num-col num">${exact(x.cached_tokens)}</td>
                    <td class="num-col num">${exact(x.completion_tokens)}</td>
                    <td class="num-col num">${exact(x.reasoning_tokens)}</td>
                    <td class="num-col num">${ms(x.ttft_ms)}</td>
                    <td class="num-col num" title=${isReplay(x.cache_source) ? 'answered from memory, nothing decoded' : nothing}>${isReplay(x.cache_source) ? 'replay' : fixed(x.decode_tps, 1)}</td>
                    <td class="num-col num">${fixed(x.tokens_per_block, 2)}</td>
                  </tr>
                  ${this.expanded === x.id
                    ? html`<tr class="req-expand"><td colspan=${cols}>
                        <div class="req-detail">
                          <div class="req-detail-head"><code>${x.request_id}</code>${copyButton(x.request_id, 'Copy request id')}<span class="muted">${dateTimeShort(x.ts)} · status ${x.status} · max_tokens not recorded here · text is not recorded</span></div>
                          ${x.measured_at === 'proxy' ? proxyDetail(x) : html`<qse-timing-bar .queue=${x.queue_ms} .prefill=${x.prompt_ms} .decode=${x.decode_ms}></qse-timing-bar>`}
                          <dl class="kv kv-grid" ?hidden=${x.measured_at === 'proxy'}>
                            <div><dt>drafted</dt><dd class="num">${exact(x.draft_tokens)}</dd></div>
                            <div><dt>accepted</dt><dd class="num">${exact(x.draft_accepted)}</dd></div>
                            <div><dt>acceptance</dt><dd class="num">${x.draft_tokens ? pct((x.draft_accepted ?? 0) / x.draft_tokens) : '—'}</dd></div>
                            <div><dt>blocks</dt><dd class="num">${exact(x.blocks)}</dd></div>
                            <div><dt>prefill</dt><dd class="num">${tps(x.prefill_tps)}</dd></div>
                            <div><dt>cache</dt><dd>${x.cache_source ?? '—'}</dd></div>
                            <div><dt>tool calls</dt><dd class="num">${x.tool_calls}</dd></div>
                            <div><dt>thinking</dt><dd>${x.thinking ? 'on' : 'off'}</dd></div>
                            <div><dt>error</dt><dd>${x.error_type ?? '—'}</dd></div>
                          </dl>
                          ${badge(x.conductor)
                            ? html`<div class="req-sup" data-drawer=${x.request_id}>
                                <h4 class="req-sup-title">Supervisor <span class="muted small num">${x.conductor!.mode ?? ''} · ${x.conductor!.acts} acted · ${x.conductor!.shadow} shadow · ${exact(x.conductor!.hidden_tokens)} hidden tokens</span></h4>
                                <qse-sup-events .requestId=${x.request_id} .count=${x.conductor!.acts + x.conductor!.shadow}></qse-sup-events>
                              </div>`
                            : nothing}
                          <p class="muted small">The ledger keeps no prompt or answer text — only counts and timings.</p>
                        </div>
                      </td></tr>`
                    : nothing}`,
              )}
            </tbody>
          </table>
        </div>
        ${this.nextBefore != null ? html`<button class="btn btn-ghost" ?disabled=${this.loadingMore} @click=${() => this.loadMore()}>${this.loadingMore ? 'Loading…' : 'Load older'}</button>` : nothing}`;
    })();
    const tools = html`<label class="switch" data-filter="internal" title="TandemLLM's own calls to itself (the router's question to the engine)"><input type="checkbox" .checked=${this.showInternal} @change=${(e: Event) => this.setShowInternal((e.target as HTMLInputElement).checked)} /><span>show internal</span></label>`;
    const where = !this.fleetSource ? "this server's ledger" : this.source === 'all' ? "the controller's ledger, every Spark" : `the controller's ledger, ${this.chipAlias(this.source)}'s rows`;
    return panel('Recent requests', body, { sub: `newest first, refreshed every 10 s; click a row for its timing${fleet ? ` · ${where}` : ''}`, id: 'requests', tools });
  }

  /** a row's Spark and deployment: the controller's ledger names them, this server's own rows are
   *  attributed to its Spark */
  private whereCells(x: RequestRow): TemplateResult {
    const f = this.fleet!;
    const w = rowWhere(f, x);
    const d = w.deployment ? f.deployments.find((y) => y.id === w.deployment) : null;
    return html`<td data-col="node">${w.node ? this.chipOf(w.node) : html`<span class="muted small">no Spark</span>`}</td><td data-col="deployment" class="small">${d ? d.name : (w.deployment ?? html`<span class="muted">—</span>`)}</td>`;
  }

  // ---- config -------------------------------------------------------------------------------
  private async loadSystem(): Promise<void> {
    try {
      this.system = { state: 'ready', data: await api.system() };
    } catch (e) {
      const d = describeError(e);
      this.system = { state: 'error', endpoint: d.endpoint, message: d.message };
    }
  }

  /** VIS-254: what the controller knows of one Spark: its inventory, release and what it serves */
  private renderNodeConfig(n: FleetNode): TemplateResult {
    const f = this.fleet!;
    const deps = f.deployments.filter((d) => d.members.includes(n.id));
    const inv = n.inventory;
    const rows: [string, string][] = [
      ['release', n.version || '—'],
      ['hardware', n.hw],
      ['os', inv.os ?? '—'],
      ['kernel', inv.kernel ?? '—'],
      ['driver', inv.driver ?? '—'],
      ['cuda', inv.cuda ?? '—'],
      ['disk', inv.disk ?? '—'],
      ['network', inv.nics ?? '—'],
      ['reached', `${n.transport === 'tunnel' ? 'SSH tunnel' : 'LAN'} · ${n.address}`],
    ];
    const body = html`<div class="model-card">
        <dl class="kv kv-grid">${rows.map(([k, v]) => html`<div><dt>${k}</dt><dd class="num">${v}</dd></div>`)}</dl>
      </div>
      <table class="table table-cfg" data-node-deps>
        <thead><tr><th>Deployment</th><th>Type</th><th>Pack</th><th class="num-col">Window</th><th>Here</th></tr></thead>
        <tbody>
          ${deps.length
            ? deps.map((d) => {
                const m = d.member_states?.find((x) => x.node === n.id);
                return html`<tr><td>${d.name} <span class="muted small">${d.api_id}</span></td><td>${d.type}</td><td class="num">${d.pack}</td><td class="num-col num">${exact(d.ctx)}</td><td class="small">${m ? `${m.state} · ${m.engine ?? 'engine'}${m.managed ? '' : ', not managed'}` : d.status_text}</td></tr>`;
              })
            : html`<tr><td colspan="5" class="muted">serves nothing</td></tr>`}
        </tbody>
      </table>
      <p class="muted small">The engine's flags and environment are read from the server this page talks to; another Spark's come with its Setup Guide (<a href=${`#/models/serve?node=${encodeURIComponent(n.id)}`}>open ${n.alias}'s</a>).</p>`;
    return panel(`${n.alias}'s configuration`, body, { sub: 'what the controller knows of this Spark', id: 'config' });
  }

  private renderConfig(): TemplateResult {
    const node = this.fleetSource && this.source !== 'all' ? this.fleet?.nodes.find((n) => n.id === this.source) : null;
    if (node && node.id !== hereNode(this.fleet)?.id) return this.renderNodeConfig(node);
    const s = this.system;
    const body = (() => {
      if (s.state === 'loading') return skeleton(6);
      if (s.state === 'error') return errorState(s.endpoint, s.message, () => this.loadSystem());
      if (s.state === 'empty') return nothing;
      const sys = s.data;
      const q = this.cfgSearch.trim().toLowerCase();
      const groups: { name: string; rows: [string, string][] }[] = [
        { name: 'serving', rows: [] },
        { name: 'cache', rows: [] },
        { name: 'drafter', rows: [] },
        { name: 'kernels', rows: [] },
        { name: 'environment', rows: [] },
      ];
      for (const [k, v] of Object.entries(sys.flags.args)) {
        const g = /cache|prefix|session|response/.test(k) ? 1 : /draft|tree|len_|budget|deep/.test(k) ? 2 : 0;
        groups[g].rows.push([k, typeof v === 'string' ? v : JSON.stringify(v)]);
      }
      for (const [k, v] of Object.entries(sys.flags.env)) {
        const isNonKnob = k === 'TANDEM_ENGINE_INSTALL_SH' || k === 'TANDEM_ENGINE_REF';
        const g = isNonKnob ? 4 : /^(?:TANDEM_ENGINE|QWEN38)_(TREE|DEEP|DRAFT|VERIFY|DF2|LEN)/.test(k) ? 2 : (k.startsWith('TANDEM_ENGINE_') || k.startsWith('QWEN38_')) ? 3 : 4;
        groups[g].rows.push([k, v]);
      }
      const filtered = groups.map((g) => ({ ...g, rows: g.rows.filter(([k, v]) => !q || k.toLowerCase().includes(q) || v.toLowerCase().includes(q)) })).filter((g) => g.rows.length);
      const card = {
        model: sys.engine.model,
        max_len: sys.engine.max_len,
        drafter: sys.engine.drafter,
        tree: sys.engine.tree,
        reasoning_format: sys.engine.reasoning_format,
        reasoning_effort: sys.engine.reasoning_effort,
        version: sys.engine.version,
        git_sha: sys.engine.git_sha,
        code_sha256: sys.engine.code_sha256,
      };
      return html`
        <div class="model-card">
          <dl class="kv kv-grid">
            <div><dt>model</dt><dd>${card.model}</dd></div>
            <div><dt>max_len</dt><dd class="num">${exact(card.max_len)}</dd></div>
            <div><dt>drafter</dt><dd>${card.drafter ?? 'none'}${card.tree ? ', tree' : ''}</dd></div>
            <div><dt>reasoning</dt><dd>${card.reasoning_format}, ${card.reasoning_effort ?? 'template default'}</dd></div>
            <div><dt>version</dt><dd class="num">${card.version} <span class="muted">${card.git_sha}</span></dd></div>
            <div><dt>code hash</dt><dd class="num">${card.code_sha256.slice(0, 12)}</dd></div>
            <div><dt>speed check</dt><dd><qse-speed-check></qse-speed-check></dd></div>
          </dl>
          ${copyButton(JSON.stringify(card, null, 2), 'Copy as JSON')}
        </div>
        <label class="field field-search"><span class="sr-only">Search flags</span>${icon('search')}<input type="search" placeholder="search flags, e.g. DEEP" .value=${this.cfgSearch} @input=${(e: Event) => (this.cfgSearch = (e.target as HTMLInputElement).value)} /></label>
        ${filtered.length === 0 ? emptyState('No flag matches', `Nothing contains "${this.cfgSearch}".`) : nothing}
        <div class="cfg-scroll">
        ${filtered.map(
          (g) => html`<div class="cfg-group">
            <h3 class="cfg-group-title">${g.name}</h3>
            <table class="table table-cfg"><tbody>${g.rows.map(([k, v]) => html`<tr><td class="cfg-key">${k}</td><td class="cfg-val ${v === '<redacted>' ? 'is-secret' : ''}">${v}</td></tr>`)}</tbody></table>
          </div>`,
        )}
        </div>
      `;
    })();
    return panel('Server configuration', body, { sub: 'effective flags and environment; secrets are redacted by the engine', id: 'config' });
  }

  // ---- test request -------------------------------------------------------------------------
  private async send(): Promise<void> {
    this.testCtrl?.abort();
    const ctrl = new AbortController();
    this.testCtrl = ctrl;
    this.testState = 'running';
    this.reasoning = '';
    this.answer = '';
    this.testResult = null;
    this.testError = null;
    const body = {
      model: this.system.state === 'ready' ? this.system.data.engine.model : 'TandemLLM',
      messages: [{ role: 'user', content: this.prompt }],
      max_tokens: this.maxTokens,
      stream: true,
      stream_options: { include_usage: true },
      chat_template_kwargs: { enable_thinking: this.thinking },
    };
    try {
      const res = await fetch(api.chatUrl(), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'qse-dashboard' },
        body: JSON.stringify(body),
        signal: ctrl.signal,
        credentials: 'same-origin',
      });
      if (res.status === 503 || res.status === 429) {
        const retry = res.headers.get('Retry-After');
        let msg = `HTTP ${res.status}`;
        try {
          msg = (await res.json()).error?.message ?? msg;
        } catch {
          /* no body */
        }
        this.testError = `${res.status}: ${msg}${retry ? ` — retry after ${retry} s` : ''}`;
        this.testState = 'error';
        return;
      }
      if (!res.ok || !res.body) {
        this.testError = `HTTP ${res.status}`;
        this.testState = 'error';
        return;
      }
      let inThink = false;
      let buf = '';
      const flush = () => {
        // Route <think>…</think> to the reasoning pane; anything else to the answer.
        for (;;) {
          if (inThink) {
            const j = buf.indexOf('</think>');
            if (j < 0) {
              this.reasoning += buf;
              buf = '';
              return;
            }
            this.reasoning += buf.slice(0, j);
            buf = buf.slice(j + 8);
            inThink = false;
          } else {
            const i = buf.indexOf('<think>');
            if (i < 0) {
              // keep a possible partial tag in the buffer
              const keep = buf.lastIndexOf('<');
              if (keep >= 0 && buf.length - keep < 7 && '<think>'.startsWith(buf.slice(keep))) {
                this.answer += buf.slice(0, keep);
                buf = buf.slice(keep);
              } else {
                this.answer += buf;
                buf = '';
              }
              return;
            }
            this.answer += buf.slice(0, i);
            buf = buf.slice(i + 7);
            inThink = true;
          }
        }
      };
      for await (const chunk of readJsonStream(res.body)) {
        const c = chunk as { choices?: { delta?: { content?: string; reasoning_content?: string } }[]; usage?: ChatUsage; timings?: ChatTimings; metrics?: ChatMetrics };
        const d = c.choices?.[0]?.delta;
        if (d?.reasoning_content) this.reasoning += d.reasoning_content;
        if (d?.content) {
          buf += d.content;
          flush();
        }
        if (c.usage || c.timings || c.metrics) this.testResult = { usage: c.usage, timings: c.timings, metrics: c.metrics };
      }
      this.answer += buf;
      this.testState = 'done';
    } catch (e) {
      if ((e as Error).name === 'AbortError') {
        this.testState = 'done';
        return;
      }
      this.testError = (e as Error).message;
      this.testState = 'error';
    }
  }

  private renderTestBox(): TemplateResult {
    const t = this.testResult?.timings;
    const body = html`
      <form class="testbox" @submit=${(e: Event) => (e.preventDefault(), this.send())}>
        <label class="field field-block"><span>Prompt</span><textarea rows="3" .value=${this.prompt} @input=${(e: Event) => (this.prompt = (e.target as HTMLTextAreaElement).value)}></textarea></label>
        <div class="testbox-row">
          <label class="field"><span>max_tokens</span><input type="number" min="1" max="32768" .value=${String(this.maxTokens)} @input=${(e: Event) => (this.maxTokens = Number((e.target as HTMLInputElement).value) || 256)} /></label>
          <label class="switch"><input type="checkbox" .checked=${this.thinking} @change=${(e: Event) => (this.thinking = (e.target as HTMLInputElement).checked)} /><span>thinking</span></label>
          <span class="grow"></span>
          ${this.testState === 'running'
            ? html`<button type="button" class="btn" @click=${() => this.testCtrl?.abort()}>${icon('stop')} Stop</button>`
            : html`<button type="submit" class="btn btn-primary">${icon('send')} Send</button>`}
        </div>
      </form>
      ${this.testError ? html`<div class="state state-error" role="alert"><div class="state-title">${icon('warn')} Request refused</div><div class="state-body">${this.testError}</div></div>` : nothing}
      ${this.reasoning ? html`<details class="test-reasoning" open><summary>reasoning</summary><pre>${this.reasoning}</pre></details>` : nothing}
      ${this.answer || this.testState === 'running' ? html`<pre class="test-answer ${this.testState === 'running' ? 'is-streaming' : ''}">${this.answer}</pre>` : nothing}
      ${this.testResult
        ? html`<div class="test-result">
            <div class="stats stats-4">
              <div class="stat"><div class="stat-label">time to first token</div><div class="stat-value"><span class="num">${t ? ms(t.ttft_ms) : '—'}</span></div></div>
              <div class="stat"><div class="stat-label">decode</div><div class="stat-value"><span class="num">${t ? fixed(t.predicted_per_second, 1) : '—'}</span><span class="stat-unit">tok/s</span></div></div>
              <div class="stat"><div class="stat-label">tokens per block</div><div class="stat-value"><span class="num">${t ? fixed(t.tokens_per_block, 2) : '—'}</span></div></div>
              <div class="stat"><div class="stat-label">completion</div><div class="stat-value"><span class="num">${this.testResult.usage ? exact(this.testResult.usage.completion_tokens) : '—'}</span><span class="stat-unit">tokens</span></div></div>
            </div>
            <div class="test-json">
              ${(['usage', 'timings', 'metrics'] as const).map((k) => (this.testResult?.[k] ? html`<div><h4>${k}</h4><pre>${JSON.stringify(this.testResult[k], null, 2)}</pre></div>` : nothing))}
            </div>
          </div>`
        : nothing}
      <p class="muted small">Goes through the public <code>POST /v1/chat/completions</code> with <code>stream: true</code> and <code>include_usage</code>, tagged as the dashboard client; nothing typed here is stored by the dashboard.</p>
    `;
    return panel('Test request', body, { sub: 'the same queue as everyone else; usage and timings shown exactly as sent', id: 'testbox' });
  }

  render() {
    return html`<div class="view view-dev">
      ${this.renderSource()}
      ${this.renderConsole()}
      ${this.renderRequests()}
      <div class="grid-2 grid-2-config">
        ${this.renderConfig()}
        ${this.renderTestBox()}
      </div>
    </div>`;
  }
}

/** 1.3: a relayed request's drawer. The proxy sees the bytes, not an engine's loop: what it
 *  cannot see says so instead of showing a zero. */
function proxyDetail(x: RequestRow): TemplateResult {
  const nr = html`<span class="not-reported">${NOT_REPORTED}</span>`;
  const v = (val: number | null | undefined, f: (n: number) => string) => (val == null ? nr : f(val));
  return html`<p class="muted small" data-measured="proxy">Measured at the proxy: TTFT holds the network and ${x.backend?.label ?? 'the backend'}'s own queue. Queue, prefill, blocks and the cache source come off an engine's loop, which the proxy does not have.</p>
    <dl class="kv kv-grid">
      <div><dt>backend</dt><dd>${x.backend?.label ?? x.backend?.id ?? '—'} <span class="muted">${x.backend?.kind ?? ''}</span></dd></div>
      <div><dt>upstream model</dt><dd class="mono">${x.backend_model ?? '—'}</dd></div>
      <div><dt>TTFT</dt><dd class="num">${v(x.ttft_ms, ms)}</dd></div>
      <div><dt>decode</dt><dd class="num">${x.usage_source === 'none' ? nr : v(x.decode_tps, tps)}</dd></div>
      <div><dt>cached</dt><dd class="num">${v(x.cached_tokens, exact)}</dd></div>
      <div><dt>reasoning</dt><dd class="num">${v(x.reasoning_tokens, exact)}</dd></div>
      <div><dt>cost</dt><dd class="num">${x.cost_micros == null ? html`<span class="not-reported">no price set</span>` : money(x.cost_micros)}</dd></div>
      <div><dt>proxy overhead</dt><dd class="num">${v(x.proxy_ms, (n) => `${n.toFixed(2)} ms`)}</dd></div>
      <div><dt>tries</dt><dd class="num">${1 + (x.retries ?? 0)}${x.fallback_from ? html` <span class="muted">fell back from ${x.fallback_from}</span>` : nothing}</dd></div>
      <div><dt>upstream status</dt><dd class="num">${x.upstream_status ?? '—'}</dd></div>
      <div><dt>user</dt><dd>${x.user ?? '—'}</dd></div>
      <div><dt>error</dt><dd>${x.error_type ?? '—'}</dd></div>
    </dl>`;
}
