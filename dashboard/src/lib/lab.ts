// The Lab page's logic without a DOM: which controls need the write right, when an action asks
// first (a restart-class plugin never enables or disables without confirm_restart), how a
// plugin's panel is framed (a sandboxed iframe of the server's frame document, with the page
// relaying its fetches), the page's own state and actions (LabPage), and the registry's install
// shape.

import type { Me } from '../api/auth';
import type { labApi, LabConfig, LabDetail, LabEnginePlugin, LabEngineStatus, LabPlugin, LabRegistry, LabRegistryEntry, LabResult } from '../api/lab';
import { LAB_PANEL_BASE, LAB_RELAY_BASE } from '../api/lab';
import { ApiError, describeError } from '../api/client';
import { httpsUrl } from '../setup/community';

/** An https URL or null, with the app's helper (as the community cards use it): a javascript:,
 *  data: or plain http link in a manifest, README or registry entry is dropped. */
export const safeExternalUrl = httpsUrl;

/** The Engine tab's words when the engine answers but has no Lab host: a state of the Lab, not an
 *  error (the page says so and the browser console stays clean). */
export const LAB_HOST_OFF_NOTE = 'The Lab host is not running on this engine. It is switched on by enabling an engine plugin; the engine status and the plugin knobs appear after the restart.';
export const labHostRunning = (e: LabEngineStatus | null): boolean => !!e && e.lab_host !== false;

/** tests.verify in a few words: verify passed / verify failed / verify not run */
export const verifyWords = (ok: boolean | null | undefined): string => ok === true ? 'verify passed' : ok === false ? 'verify failed' : 'verify not run';

/** Rules a manifest or patch must follow, shown in the plugin's detail so the reader is not
 *  surprised: versions are semver, and a patch may not change file modes. */
export const MANIFEST_RULES = 'plugin.version must be MAJOR.MINOR.PATCH with an optional -suffix (1.0 is refused); a patch may not change file modes (a 100755 script is refused).';

/** The server's write right for the Lab (`lab_write` → trust): admins and owners. */
export const LAB_WRITE_RIGHT = 'trust';
export const canWriteLab = (me: Me | null | undefined): boolean => !!me?.authenticated && me.permissions.includes(LAB_WRITE_RIGHT);
export const READ_ONLY_NOTE = 'Read-only — you can see the Lab, the plugins and the engine status. Installing, enabling, disabling and removing plugins needs an admin or owner.';

export const TABS = ['installed', 'install', 'registry', 'engine'] as const;
export type LabTab = (typeof TABS)[number];
export const tabTitle = (t: LabTab): string => ({ installed: 'Installed', install: 'Install from GitHub', registry: 'Registry', engine: 'Engine & Lab host' })[t];

export const kindWords = (p: { kind?: string; reload?: string }): string => `${p.kind || 'app'} · ${p.reload || 'none'}`;
export const needsRestart = (p: Pick<LabPlugin, 'reload' | 'has_patch'>): boolean => p.reload === 'restart' || !!p.has_patch;
/** `[ui] element`: the one custom element a panel registers, the server's shape exactly. A tag
 *  outside it is not sent to the frame (the page creates no element from a plugin's name). */
export const PANEL_TAG_RE = /^lab-[a-z0-9]+(?:-[a-z0-9]+)*$/;
export const panelTagOk = (tag: unknown): boolean => typeof tag === 'string' && PANEL_TAG_RE.test(tag);
export const PANEL_TAG_NOTE = 'This plugin’s panel names an element the Lab does not accept ([ui] element is lab- followed by lower-case letters, digits and single dashes), so the panel is not shown.';
export const panelSlotFor = (p: LabPlugin): boolean => !!p.enabled && !!p.panel && panelTagOk(p.ui_element);

type PanelRef = Pick<LabPlugin, 'id' | 'version' | 'ui_element'>;
const panelQuery = (p: PanelRef, nonce: number): string =>
  `v=${encodeURIComponent(p.version || '0')}&n=${nonce}&tag=${encodeURIComponent(p.ui_element)}`;
/** `/dashboard/lab/<id>/frame?v=<version>&n=<nonce>&tag=<ui element>`: the sandbox document the
 *  page embeds. A new `nonce` makes the browser ask the server for the panel afresh. */
export const frameUrl = (p: PanelRef, nonce: number): string =>
  `${LAB_PANEL_BASE}/${encodeURIComponent(p.id)}/frame?${panelQuery(p, nonce)}`;
/** `/dashboard/lab/<id>/page?v=..&n=..&tag=..`: the same panel as a page of its own ("Open full
 *  page"), a plain page on the controller's origin that embeds the same frame. */
export const pageUrl = (p: PanelRef, nonce: number): string =>
  `${LAB_PANEL_BASE}/${encodeURIComponent(p.id)}/page?${panelQuery(p, nonce)}`;

/** A panel's fetch reaches only its own plugin's engine routes, `/v1/engine/lab/<id>/…`: no `..`
 *  (written or encoded, for the browser resolves it out of the prefix) and no `backend` query
 *  parameter (that would pick another engine). */
export function panelFetchOk(id: string, path: unknown): path is string {
  if (typeof path !== 'string' || !path.startsWith('/') || path.startsWith('//')) return false;
  const cut = path.search(/[?#]/);
  const raw = cut < 0 ? path : path.slice(0, cut);
  let plain = raw;
  try {
    plain = decodeURIComponent(raw);
  } catch {
    return false;
  }
  const prefix = `${LAB_RELAY_BASE}/${encodeURIComponent(id)}/`;
  if (!raw.startsWith(prefix) || !plain.startsWith(prefix)) return false;
  if (raw.includes('..') || plain.includes('..')) return false;
  for (const [key] of new URLSearchParams(cut < 0 ? '' : path.slice(cut + 1))) {
    if (key.toLowerCase() === 'backend') return false;
  }
  return true;
}

/** The frame in the slot, what the loader needs of it. */
export interface PanelFrame {
  setAttribute(name: string, value: string): void;
  readonly contentWindow: { postMessage(message: unknown, targetOrigin: string): void } | null;
}
/** A window message as the loader reads it: which window sent it, and what. */
export interface PanelMessage {
  source: unknown;
  data: unknown;
}
/** loading: a new frame is in the slot; ready: its panel is in the frame's document; error: the
 *  panel module failed to load or the element is unknown, with the bridge's words. */
export type PanelState = 'loading' | 'ready' | 'error';

/** What the loader needs from the page: the slot (create / append / remove / holds), the page's
 *  window messages, its fetch, and the moment the slot is drawn. The view passes the real ones
 *  (an HTMLIFrameElement); tests pass plain objects. */
export interface PanelHost<F extends PanelFrame = PanelFrame> {
  /** the element in the slot's document, with its attributes */
  create(tag: string, attrs: Record<string, string>): F;
  append(el: F): void;
  remove(el: F): void;
  /** is the element in the slot now? (a re-render may have taken it out with the slot) */
  holds(el: F): boolean;
  /** the page's `message` events; returns the way to stop listening */
  listen(fn: (ev: PanelMessage) => void): () => void;
  /** the page's own fetch: same origin, with the session's CSRF header on a write */
  fetch(path: string, init: RequestInit): Promise<Response>;
  /** resolves when the slot can take the frame (the view's next render) */
  ready?(): Promise<unknown>;
  /** a frame's state changed */
  onState?(id: string, state: PanelState, message?: string): void;
}

/** One plugin's panel at a time, as an iframe of the server's sandbox document: `sandbox=
 *  "allow-scripts"` (no same-origin, so the panel's code cannot touch the page), a fresh nonce
 *  after every unload, and the page relaying the frame's `lab-fetch` messages to the engine
 *  routes of that plugin. The page never loads a plugin's files itself. */
export class PanelLoader {
  private loaded: { id: string; url: string; nonce: number; version: string; tag: string; el: PanelFrame } | null = null;
  /** per plugin: the nonce of its last frame that reached the slot */
  private nonces = new Map<string, number>();
  /** the race guard: every show() and clear() takes the next number, and a show() that finds
   *  another one taken while it waited leaves nothing in the slot */
  private epoch = 0;
  private off: (() => void) | null = null;
  private host: PanelHost;

  constructor(host: PanelHost) {
    this.host = host;
  }

  /** The plugin whose panel is in the slot, if any. */
  get current(): string | null {
    return this.loaded?.id ?? null;
  }

  /** The nonce a new frame of `id` gets: one more than its last frame's, so the browser asks the
   *  server for the panel afresh (a re-enable shows the new code). */
  nonceFor(id: string): number {
    return (this.nonces.get(id) ?? 0) + 1;
  }

  /** Show `p`'s panel if it is enabled and has one; true when a frame is in the slot. A show()
   *  that a later show() or a clear() overtook leaves nothing behind. */
  async show(p: LabPlugin): Promise<boolean> {
    if (!panelSlotFor(p)) {
      this.clear();
      return false;
    }
    const last = this.nonces.get(p.id) ?? 0;
    const nonce = last + 1;
    const cur = this.loaded;
    if (cur && cur.id === p.id && cur.nonce === last && cur.version === p.version && cur.tag === p.ui_element && this.host.holds(cur.el)) return true;
    this.drop();
    const epoch = ++this.epoch;
    const url = frameUrl(p, nonce);
    const el = this.host.create('iframe', {
      sandbox: 'allow-scripts',
      src: url,
      title: `Lab panel ${p.id}`,
      'data-state': 'loading',
    });
    this.host.onState?.(p.id, 'loading');
    if (this.host.ready) await this.host.ready();
    if (epoch !== this.epoch) {
      this.host.remove(el);
      return false;
    }
    this.host.append(el);
    if (!this.host.holds(el)) {
      // the slot was not there after all (the view drew something else): keep nothing
      this.host.remove(el);
      return false;
    }
    this.loaded = { id: p.id, url, nonce, version: p.version, tag: p.ui_element, el };
    this.nonces.set(p.id, nonce);
    this.off = this.host.listen((ev) => this.onMessage(ev));
    return true;
  }

  /** Remove the frame from the slot (a disable, an uninstall, or another plugin selected). */
  clear(): void {
    this.epoch++;
    this.drop();
  }

  /** The plugin was disabled/removed: unload it if it is the one showing. */
  onDisabled(id: string): void {
    if (this.loaded?.id === id) this.clear();
  }

  private drop(): void {
    const cur = this.loaded;
    this.off?.();
    this.off = null;
    if (!cur) return;
    this.host.remove(cur.el);
    this.loaded = null;
  }

  /** A window message: only the frame in the slot is answered, whatever else writes. */
  private onMessage(ev: PanelMessage): void {
    const cur = this.loaded;
    const win = cur?.el.contentWindow ?? null;
    if (!cur || !win || ev.source !== win) return;
    const msg = ev.data as Record<string, unknown> | null;
    if (!msg || typeof msg !== 'object') return;
    if (msg.type === 'lab-panel') {
      if (msg.id !== cur.id) return;
      if (msg.state === 'ready') {
        cur.el.setAttribute('data-state', 'ready');
        this.host.onState?.(cur.id, 'ready');
      } else if (msg.state === 'error') {
        cur.el.setAttribute('data-state', 'error');
        this.host.onState?.(cur.id, 'error', typeof msg.message === 'string' ? msg.message : 'the panel reported an error');
      }
      return;
    }
    if (msg.type === 'lab-fetch') void this.relay(cur, msg);
  }

  /** A panel's fetch: the page makes it, with its own session, and answers the frame. */
  private async relay(frame: { id: string; el: PanelFrame }, msg: Record<string, unknown>): Promise<void> {
    const rid = msg.rid;
    if (typeof rid !== 'string' && typeof rid !== 'number') return;
    const reply = (answer: Record<string, unknown>) =>
      frame.el.contentWindow?.postMessage({ type: 'lab-fetch-result', rid, ...answer }, '*');
    if (msg.id !== frame.id || !panelFetchOk(frame.id, msg.path)) {
      reply({ error: `a panel may only fetch ${LAB_RELAY_BASE}/${frame.id}/…` });
      return;
    }
    const body = typeof msg.body === 'string' ? msg.body : null;
    try {
      const res = await this.host.fetch(msg.path, {
        method: typeof msg.method === 'string' && msg.method ? msg.method : 'GET',
        credentials: 'same-origin',
        cache: 'no-store',
        ...(body === null ? {} : { headers: { 'Content-Type': 'application/json' }, body }),
      });
      reply({ status: res.status, body: await res.text(), contentType: res.headers.get('Content-Type') ?? '' });
    } catch (e) {
      reply({ error: (e as Error)?.message ?? String(e) });
    }
  }
}

/** Enabling is a one-click action for none/hot; a restart-class plugin asks first and says what
 *  the restart interrupts. `confirmed` is the user's answer to that question. */
export interface Ask {
  confirm: true;
  id: string;
  action: 'enable' | 'disable';
  cascade?: boolean;
  message: string;
}
export type Plan = { confirm: false; id: string; confirmRestart: boolean; cascade: boolean } | Ask;

export function enablePlan(p: LabPlugin, confirmed = false): Plan {
  if (needsRestart(p) && !confirmed) {
    return {
      confirm: true, id: p.id, action: 'enable',
      message: `Enabling ${p.name || p.id} restarts the engine and interrupts every request in flight` +
        (p.has_patch ? ', and applies its patch to the engine checkout' : '') +
        '. Continue?',
    };
  }
  return { confirm: false, id: p.id, confirmRestart: confirmed, cascade: false };
}

export function disablePlan(p: LabPlugin, dependants: string[] = [], confirmed = false, cascade = false): Plan {
  const all = [p.id, ...dependants];
  if ((needsRestart(p) || dependants.length > 0) && !confirmed) {
    return {
      confirm: true, id: p.id, action: 'disable',
      ...(dependants.length ? { cascade: true } : {}),
      message: dependants.length
        ? `${dependants.join(', ')} depend${dependants.length === 1 ? 's' : ''} on ${p.name || p.id}; disable ${all.join(', ')} together? This restarts the engine and interrupts every request in flight.`
        : `Disabling ${p.name || p.id} restarts the engine and interrupts every request in flight` +
          (p.has_patch ? ', and reverts its patch on the engine checkout' : '') + '. Continue?',
    };
  }
  return { confirm: false, id: p.id, confirmRestart: confirmed, cascade: dependants.length > 0 || cascade };
}

/** A 409 from the server, in the page's terms: the server refused without confirmation (or a
 *  dependency stopped it); the page asks the same question with the server's words. */
export interface ServerRefusal {
  type: string;
  message: string;
  dependants?: string[];
}
export function refusalOf(body: unknown): ServerRefusal | null {
  const err = (body as { error?: { type?: string; message?: string; dependants?: unknown } } | null)?.error;
  if (!err || typeof err.type !== 'string') return null;
  if (err.type !== 'needs_confirmation' && err.type !== 'needs_dependants') return null;
  return {
    type: err.type,
    message: typeof err.message === 'string' && err.message ? err.message : 'The Lab asked to confirm.',
    ...(Array.isArray(err.dependants) ? { dependants: err.dependants.map(String) } : {}),
  };
}

/** The plugin's declared knobs as "K=V K2=V2"; empty when it declares none. */
export function knobsText(knobs: Record<string, string> | undefined): string {
  return Object.entries(knobs || {}).map(([k, v]) => `${k}=${v}`).join(' ');
}

/** What a plugin's status says about its knobs in the engine's effective environment (read
 *  from /proc/<pid>/environ after the restart): effective, missing, not yet checked. */
export function envWords(p: { enabled?: boolean; env?: string[]; env_ok?: boolean | null; missing?: string[] }): string {
  if (!p.env?.length) return '';
  if (!p.enabled) return 'not checked (disabled)';
  if (p.env_ok === true) return 'effective';
  if (p.env_ok === false) return `missing in the engine environment: ${(p.missing?.length ? p.missing : p.env).join(', ')}`;
  return 'not checked (engine environment not read)';
}

/** "Enabling the Lab host in chat mode": the conductor holds the engine's one extension slot, so
 *  the Lab host cannot run there. The page shows this beside the engine status. */
export const CHAT_MODE_NOTE = 'In chat mode TandemApp’s conductor holds the engine’s one extension slot, so the Lab host cannot run there; the Lab host needs an engine-mode backend.';

/** The registry entry as an install body; null when the entry names no repository. */
export function registryInstall(e: LabRegistryEntry): { url: string; ref?: string; subdir?: string } | null {
  const url = [e.url, e.repo, e.source].find((x) => typeof x === 'string' && x.trim()) as string | undefined;
  if (!url) return null;
  return {
    url: url.trim(),
    ...(typeof e.ref === 'string' && e.ref.trim() ? { ref: e.ref.trim() } : {}),
    ...(typeof e.subdir === 'string' && e.subdir.trim() ? { subdir: e.subdir.trim() } : {}),
  };
}

/** The engine's Lab status entry for a plugin id, when the engine answered. */
export function statusFor(engine: LabEngineStatus | null, id: string): LabEnginePlugin | null {
  return engine?.status?.plugins?.find((p) => p.id === id) ?? null;
}

/** The engine's own words for a plugin's state: loaded, enabled but not loaded, load error. */
export function engineWords(e: LabEnginePlugin | null): string {
  if (!e) return 'the engine has not reported it';
  if (e.load_error) return `not loaded: ${e.load_error}`;
  if (!e.enabled) return 'disabled in the engine';
  if (e.loaded) return e.routes?.length ? `loaded · ${e.routes.length} route prefix${e.routes.length === 1 ? '' : 'es'}` : 'loaded';
  return 'enabled, not loaded (a patch plugin has no engine extension)';
}

/** Whether Save in the Engine tab may send the form: repo must be an absolute path, unit has no
 *  spaces; empty values clear a field. The server validates again. */
export function configError(cfg: LabConfig): string | null {
  const repo = cfg.engine_repo.trim();
  if (repo && !repo.startsWith('/')) return 'engine_repo must be an absolute path to the engine git checkout.';
  const py = (cfg.engine_python || '').trim();
  if (py && !py.startsWith('/')) return 'engine_python must be an absolute path to an executable interpreter.';
  if (cfg.engine_unit.trim() && /\s/.test(cfg.engine_unit.trim())) return 'engine_unit is one systemd unit name (no spaces).';
  return null;
}

/** A short line for one audit row. */
export function auditWords(r: { ts?: string; actor?: string; action?: string; outcome?: string }): string {
  const when = (r.ts ?? '').replace('T', ' ');
  return `${when} · ${r.actor || 'unknown'} · ${r.action || '?'} · ${r.outcome || '?'}`;
}

/** The manifest's useful rows for the detail view (the whole table is shown as key/value). */
export function manifestRows(detail: LabDetail): { label: string; value: string }[] {
  const p = (detail.manifest?.plugin ?? {}) as Record<string, unknown>;
  const eng = (detail.manifest?.engine ?? {}) as Record<string, unknown>;
  const rows: { label: string; value: string }[] = [];
  const add = (label: string, v: unknown) => {
    if (v != null && String(v).trim()) rows.push({ label, value: String(v) });
  };
  add('Id', p.id);
  add('Version', p.version);
  add('Kind', (detail.manifest?.reload as Record<string, unknown> | undefined)?.class ? kindWords({ kind: String(p.kind ?? ''), reload: String((detail.manifest.reload as Record<string, unknown>).class ?? '') }) : p.kind);
  add('License', p.license);
  add('Homepage', p.homepage);
  add('Engine', eng.ext_api ? `ext_api ${eng.ext_api}` : eng.base_commit ? `base ${eng.base_commit}` : '');
  add('Models', Array.isArray(eng.models) ? eng.models.join(', ') : eng.models);
  const paper = detail.paper;
  add('Paper', paper?.title);
  return rows;
}

/** "12 files · 3 skills · 2 audit lines" under a detail's head. */
export function detailCounts(d: LabDetail): string {
  return `${d.files.length} file${d.files.length === 1 ? '' : 's'} · ${d.skills.length} skill${d.skills.length === 1 ? '' : 's'} · ${d.audit.length} audit line${d.audit.length === 1 ? '' : 's'}`;
}

/** A result's one-line outcome: "Enabled packed-kv (restarted)" etc. */
export function resultWords(r: LabResult, action: string): string {
  if (action === 'install') return r.ok ? 'Installed (disabled). Enable it when you are ready.' : 'Installed.';
  if (action === 'uninstall') return `Removed ${r.uninstalled || 'the plugin'}.`;
  const id = r.id || 'the plugin';
  if (action === 'enable') {
    if (r.already) return `${id} was already enabled.`;
    const base = r.loaded === false && r.reload === 'restart'
      ? `${id} enabled; the engine restarted.`
      : `${id} enabled${r.restarted ? '; the engine restarted' : ''}${r.loaded === true ? ' and loaded' : ''}.`;
    const knobs = r.knobs && Object.keys(r.knobs).length
      ? (r.env_ok === false
        ? ` Knobs missing in the engine environment: ${(r.missing?.length ? r.missing : Object.keys(r.knobs)).join(', ')}.`
        : r.env_ok === true ? ` Knobs effective: ${knobsText(r.knobs)}.` : '')
      : '';
    const verify = r.verify_ok === true ? ' Verify passed.' : r.verify_ok === false ? ' Verify failed.' : '';
    return base + knobs + verify;
  }
  if (action === 'disable') {
    if (r.already) return `${id} was already disabled.`;
    const many = (r.disabled || []).length > 1 ? ` (${(r.disabled || []).join(', ')})` : '';
    return `${id} disabled${many}${r.restarted ? '; the engine restarted' : ''}.`;
  }
  return 'Done.';
}

/** "Update available: 1.2.0" with an Update button, shown when the last check found a newer
 *  version. The server replaces a plugin's files only while it is disabled, so while it is
 *  enabled the button is disabled and says so. */
export const UPDATE_NEEDS_DISABLED = 'Disable it to update';
export interface UpdateState {
  show: boolean;
  words: string;
  disabled: boolean;
  note: string;
}
export function updateState(p: Pick<LabPlugin, 'enabled' | 'update_available' | 'latest_version'>): UpdateState {
  const show = !!p.update_available;
  return {
    show,
    words: show ? (p.latest_version ? `Update available: ${p.latest_version}` : 'Update available') : '',
    disabled: show && !!p.enabled,
    note: show && p.enabled ? UPDATE_NEEDS_DISABLED : '',
  };
}

/** The server's 409 to an update: the plugin is enabled. */
export function updateRefused(body: unknown): boolean {
  return (body as { error?: { type?: string } } | null)?.error?.type === 'enabled';
}

/** "Last checked 2026-12-30 14:00:00Z"; empty when the plugin was never checked. */
export function lastCheckedWords(iso: string | undefined): string {
  return iso ? `Last checked ${iso.replace('T', ' ')}` : '';
}

export type LabApi = typeof labApi;

/** What the page needs from the app around it: the Lab's calls, who is signed in, the slot the
 *  panel is framed in (with the page's window messages and fetch), and the confirm question. */
export interface LabDeps {
  api: LabApi;
  /** who is signed in; null when nobody is */
  me: () => Promise<Me | null>;
  panel: PanelHost;
  confirm: (message: string) => boolean;
}

const EMPTY: LabConfig = { engine_repo: '', engine_unit: '', backend_id: '', engine_python: '' };

/** The Lab page's state and actions, without the DOM: what is selected, what each tab shows, what
 *  Reload, Update and Check for updates do, and when the panel is framed. The view draws these
 *  fields and calls these methods; every change calls `onChange`, so the view redraws. */
export class LabPage {
  tab: LabTab = 'installed';
  plugins: LabPlugin[] = [];
  selected: string | null = null;
  detail: LabDetail | null = null;
  registry: LabRegistry | null = null;
  engine: LabEngineStatus | null = null;
  engineError: string | null = null;
  me: Me | null = null;
  loading = true;
  busy: string | null = null;
  notice = '';
  error = '';
  pending: Ask | null = null;
  panelError = '';
  installUrl = '';
  installRef = '';
  installSubdir = '';
  cfg: LabConfig = { ...EMPTY };
  onChange: () => void = () => {};
  readonly loader: PanelLoader;

  private deps: LabDeps;
  private loadSeq = 0;
  /** false once the view has left the page: a late answer frames nothing */
  private live = true;

  constructor(deps: LabDeps) {
    this.deps = deps;
    this.loader = new PanelLoader({
      ...deps.panel,
      onState: (_id, state, message) => this.panelState(state, message),
    });
  }

  get canWrite(): boolean {
    return canWriteLab(this.me);
  }

  /** The first load, and every later connection of the view. */
  async init(): Promise<void> {
    this.live = true;
    this.loading = true;
    this.changed();
    try {
      const [me, list] = await Promise.all([this.deps.me(), this.deps.api.plugins()]);
      this.me = me;
      this.plugins = list.plugins;
      if (this.selected && !this.plugins.some((p) => p.id === this.selected)) this.selected = null;
      if (!this.selected && this.plugins.length) this.selected = this.plugins[0].id;
      if (this.selected) await this.loadDetail(this.selected);
      await this.loadEngine();
    } catch (e) {
      this.error = describeError(e).message;
    } finally {
      this.loading = false;
      this.changed();
      await this.syncPanel();
    }
  }

  /** The list again, and the selected plugin's detail with it. */
  async refresh(): Promise<void> {
    try {
      const list = await this.deps.api.plugins();
      this.plugins = list.plugins;
      if (this.selected && !this.plugins.some((p) => p.id === this.selected)) {
        this.selected = null;
        this.detail = null;
        this.loader.clear();
      } else if (this.selected) {
        await this.loadDetail(this.selected);
      }
    } catch (e) {
      this.error = describeError(e).message;
    }
    this.changed();
    await this.syncPanel();
  }

  private async loadDetail(id: string): Promise<void> {
    const seq = ++this.loadSeq;
    try {
      const d = await this.deps.api.plugin(id);
      if (seq === this.loadSeq) this.detail = d;
    } catch (e) {
      if (seq === this.loadSeq) {
        this.detail = null;
        this.error = describeError(e).message;
      }
    }
    this.changed();
  }

  private async loadEngine(): Promise<void> {
    try {
      this.engine = await this.deps.api.engine();
      this.engineError = null;
      this.cfg = { ...EMPTY, ...(this.engine?.config ?? {}) };
    } catch (e) {
      this.engine = null;
      this.engineError = describeError(e).message;
    }
    this.changed();
  }

  /** Another plugin: its detail, and its panel in place of the one showing. */
  async select(id: string): Promise<void> {
    if (this.selected === id) return;
    this.selected = id;
    this.error = '';
    this.notice = '';
    this.panelError = '';
    this.detail = null;
    this.loader.clear();
    this.changed();
    await this.loadDetail(id);
    await this.syncPanel();
  }

  /** Reload: the selected plugin's detail and the engine status again, the same plugin or not. */
  async reload(): Promise<void> {
    const id = this.selected;
    if (!id) return;
    this.busy = `reload:${id}`;
    this.error = '';
    this.notice = '';
    this.changed();
    try {
      await this.loadDetail(id);
      await this.loadEngine();
    } finally {
      this.busy = null;
      this.changed();
    }
    await this.syncPanel();
  }

  /** The selected plugin's panel in the slot, or none: the plugin is disabled, has no panel, or
   *  its element name is not one the Lab accepts. */
  private async syncPanel(): Promise<void> {
    if (!this.live) return;
    const p = this.plugins.find((x) => x.id === this.selected);
    if (!p || !panelSlotFor(p)) {
      this.loader.clear();
      this.panelError = '';
      this.changed();
      return;
    }
    try {
      await this.loader.show(p);
    } catch (e) {
      this.panelError = `The panel did not load: ${describeError(e).message}`;
      this.changed();
    }
  }

  private panelState(state: PanelState, message?: string): void {
    this.panelError = state === 'error' ? `The panel did not load: ${message || 'the panel reported an error'}` : '';
    this.changed();
  }

  /** Another tab. The Installed tab's slot stays in the document while another tab is shown, so
   *  its panel is still there on the way back; `syncPanel` frames one again if it was lost. */
  switchTab(t: LabTab): void {
    this.tab = t;
    this.error = '';
    this.notice = '';
    this.changed();
    if (t === 'registry' && !this.registry) void this.loadRegistry();
    if (t === 'engine') void this.loadEngine();
    if (t === 'installed') void this.syncPanel();
  }

  /** The registry tab: its index, asked for again on every visit until it has loaded once. */
  async loadRegistry(): Promise<void> {
    this.busy = 'registry';
    this.changed();
    try {
      this.registry = await this.deps.api.registry();
    } catch (e) {
      this.registry = { plugins: [], error: describeError(e).message };
    } finally {
      this.busy = null;
      this.changed();
    }
  }

  async doEnable(id: string, confirmed = false): Promise<void> {
    const p = this.plugins.find((x) => x.id === id);
    if (!p) return;
    const plan = enablePlan(p, confirmed);
    if (plan.confirm) {
      this.pending = plan;
      this.changed();
      return;
    }
    this.pending = null;
    this.busy = `enable:${id}`;
    this.error = '';
    this.changed();
    try {
      const r = await this.deps.api.enable(id, plan.confirmRestart);
      this.notice = resultWords(r, 'enable');
      await this.refresh();
      await this.loadEngine();
    } catch (e) {
      await this.failed(e, 'enable', id);
    } finally {
      this.busy = null;
      this.changed();
    }
  }

  async doDisable(id: string, confirmed = false, cascade = false): Promise<void> {
    const p = this.plugins.find((x) => x.id === id);
    if (!p) return;
    const dependants = cascade ? [] : this.plugins.filter((x) => x.enabled && x.requires.includes(id)).map((x) => x.id);
    const plan = disablePlan(p, dependants, confirmed, cascade);
    if (plan.confirm) {
      this.pending = plan;
      this.changed();
      return;
    }
    this.pending = null;
    this.busy = `disable:${id}`;
    this.error = '';
    this.changed();
    try {
      const r = await this.deps.api.disable(id, plan.confirmRestart, plan.cascade);
      this.loader.onDisabled(id);
      this.notice = resultWords(r, 'disable');
      await this.refresh();
      await this.loadEngine();
    } catch (e) {
      await this.failed(e, 'disable', id);
    } finally {
      this.busy = null;
      this.changed();
    }
  }

  /** A 409 from the server: ask with its words (the server refused without confirmation, or a
   *  dependency stopped it); anything else is shown as it is. */
  private async failed(e: unknown, action: 'enable' | 'disable', id: string): Promise<void> {
    const body = e instanceof ApiError ? e.body : undefined;
    const refusal = refusalOf(body);
    if (refusal) {
      this.pending = {
        confirm: true, id, action,
        ...(refusal.type === 'needs_dependants' ? { cascade: true } : {}),
        message: refusal.message,
      };
      this.error = '';
    } else {
      this.error = describeError(e).message;
    }
    this.changed();
  }

  async confirmPending(): Promise<void> {
    const ask = this.pending;
    if (!ask) return;
    this.pending = null;
    this.changed();
    if (ask.action === 'enable') await this.doEnable(ask.id, true);
    else await this.doDisable(ask.id, true, ask.cascade === true);
  }

  cancelPending(): void {
    this.pending = null;
    this.changed();
  }

  async doUninstall(id: string): Promise<void> {
    const p = this.plugins.find((x) => x.id === id);
    if (!p) return;
    if (!this.deps.confirm(`Remove ${p.name || p.id}? Its files in the Lab directory are deleted.`)) return;
    this.busy = `uninstall:${id}`;
    this.error = '';
    this.changed();
    try {
      const r = await this.deps.api.uninstall(id);
      this.loader.onDisabled(id);
      this.notice = resultWords(r, 'uninstall');
      if (this.selected === id) {
        this.selected = null;
        this.detail = null;
      }
      await this.refresh();
    } catch (e) {
      this.error = describeError(e).message;
    } finally {
      this.busy = null;
      this.changed();
    }
  }

  async doInstall(): Promise<void> {
    const url = this.installUrl.trim();
    if (!url) {
      this.error = 'A repository URL (or a local git path) is required.';
      this.changed();
      return;
    }
    this.busy = 'install';
    this.error = '';
    this.notice = '';
    this.changed();
    try {
      const r = await this.deps.api.install({
        url,
        ...(this.installRef.trim() ? { ref: this.installRef.trim() } : {}),
        ...(this.installSubdir.trim() ? { subdir: this.installSubdir.trim() } : {}),
      });
      this.installUrl = '';
      this.installRef = '';
      this.installSubdir = '';
      this.tab = 'installed';
      this.changed();
      await this.refresh();
      const id = (r as LabResult & { plugin?: { id?: string } }).plugin?.id;
      if (id) await this.select(id);
      this.notice = resultWords(r, 'install');     // select() clears the notice; set it after
    } catch (e) {
      this.error = describeError(e).message;
    } finally {
      this.busy = null;
      this.changed();
    }
  }

  /** Replace a disabled plugin with the version the registry has. */
  async doUpdate(id: string): Promise<void> {
    const p = this.plugins.find((x) => x.id === id);
    if (!p) return;
    this.busy = `update:${id}`;
    this.error = '';
    this.notice = '';
    this.changed();
    try {
      const r = await this.deps.api.update(id);
      this.notice = `Updated ${p.name || id} from ${r.updated_from} to ${r.updated_to}.`;
      await this.refresh();
    } catch (e) {
      this.error = updateRefused(e instanceof ApiError ? e.body : undefined) ? UPDATE_NEEDS_DISABLED : describeError(e).message;
    } finally {
      this.busy = null;
      this.changed();
    }
  }

  /** Ask the registry for newer versions now, then read the list again. */
  async checkUpdates(): Promise<void> {
    this.busy = 'check';
    this.error = '';
    this.notice = '';
    this.changed();
    try {
      const r = await this.deps.api.checkUpdates();
      const ids = Object.keys(r.updates || {});
      this.notice = ids.length
        ? `Checked for updates: ${ids.length} plugin${ids.length === 1 ? ' has' : 's have'} a newer version (${ids.join(', ')}).`
        : 'Checked for updates: every plugin is at its newest version.';
      await this.refresh();
    } catch (e) {
      this.error = describeError(e).message;
    } finally {
      this.busy = null;
      this.changed();
    }
  }

  async saveConfig(): Promise<void> {
    const bad = configError(this.cfg);
    if (bad) {
      this.error = bad;
      this.changed();
      return;
    }
    this.busy = 'config';
    this.error = '';
    this.changed();
    try {
      const r = await this.deps.api.config({
        engine_repo: this.cfg.engine_repo.trim(),
        engine_unit: this.cfg.engine_unit.trim(),
        backend_id: this.cfg.backend_id.trim(),
        engine_python: (this.cfg.engine_python || '').trim(),
      });
      this.cfg = { ...EMPTY, ...r.config };
      this.notice = 'Lab settings saved.';
      await this.loadEngine();
    } catch (e) {
      this.error = describeError(e).message;
    } finally {
      this.busy = null;
      this.changed();
    }
  }

  setCfg(key: keyof LabConfig, value: string): void {
    this.cfg = { ...this.cfg, [key]: value };
  }

  /** A registry entry in the Install form. */
  useInInstall(src: { url: string; ref?: string; subdir?: string }): void {
    this.installUrl = src.url;
    this.installRef = src.ref || '';
    this.installSubdir = src.subdir || '';
    this.tab = 'install';
    this.changed();
  }

  /** The view left the page: the frame and its message listener go with it. */
  dispose(): void {
    this.live = false;
    this.loader.clear();
  }

  private changed(): void {
    this.onChange();
  }
}
