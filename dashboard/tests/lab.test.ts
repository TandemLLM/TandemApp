// The Lab page's logic without a browser: the write right and the read-only note, the confirm
// question a restart-class plugin asks (and the server's 409 refusal in the page's words), the
// panel frame (the sandboxed iframe of /dashboard/lab/<id>/frame, the fetch relay, the race
// guard), the page's own state (the slot across a tab switch, Reload, Update), the registry's
// install shape, and the menu/router entry under Settings.

import { afterEach, describe, expect, it } from 'vitest';
import { ApiError } from '../src/api/client.ts';
import type { Me } from '../src/api/auth.ts';
import type { LabDetail, LabEngineStatus, LabPlugin } from '../src/api/lab.ts';
import {
  CHAT_MODE_NOTE, LAB_HOST_OFF_NOTE, MANIFEST_RULES, LabPage, PanelLoader, READ_ONLY_NOTE, auditWords, canWriteLab, configError,
  detailCounts, disablePlan, enablePlan, engineWords, envWords, frameUrl, kindWords, knobsText, labHostRunning, lastCheckedWords,
  manifestRows, needsRestart, pageUrl, panelFetchOk, panelSlotFor, panelTagOk, refusalOf, registryInstall, resultWords,
  safeExternalUrl, statusFor, tabTitle, TABS, updateRefused, updateState, verifyWords,
  type LabApi, type PanelFrame, type PanelHost, type PanelMessage, type PanelState,
} from '../src/lib/lab.ts';
import { MENU, crumb, menuNow, sectionOf, setRights, setViews } from '../src/lib/menu.ts';
import { VIEWS, parseHash } from '../src/lib/router.ts';

function plugin(over: Partial<LabPlugin> = {}): LabPlugin {
  return {
    id: 'packed-kv', name: 'Packed KV', version: '0.1.0', summary: '2-bit KV cache', kind: 'app', reload: 'none',
    enabled: true, installed_at: '2026-12-30T14:00:00Z', source: '', files: ['lab.toml'], requires: [], stack_commit: '',
    panel: true, ui_element: 'lab-packed-kv', update_available: false, latest_version: '', last_checked: '',
    has_patch: false, has_ext: false, has_app: true,
    env_ok: true, knobs: {}, ...over,
  };
}

interface FakeFrame extends PanelFrame {
  tag: string;
  attrs: Record<string, string>;
  win: { postMessage(message: unknown, targetOrigin: string): void };
  posted: { message: unknown; targetOrigin: string }[];
}

function fakeFrame(tag: string, attrs: Record<string, string>): FakeFrame {
  const posted: FakeFrame['posted'] = [];
  const win = { postMessage: (message: unknown, targetOrigin: string) => { posted.push({ message, targetOrigin }); } };
  return {
    tag, attrs: { ...attrs }, posted, win,
    get contentWindow() { return win; },
    setAttribute(name: string, value: string) { this.attrs[name] = value; },
  };
}

function response(status: number, body: string, contentType = 'application/json'): Response {
  return {
    status,
    headers: { get: (name: string) => (name.toLowerCase() === 'content-type' ? contentType : null) },
    text: async () => body,
  } as unknown as Response;
}

function deferred(): { promise: Promise<void>; resolve: () => void } {
  let resolve!: () => void;
  const promise = new Promise<void>((r) => { resolve = r; });
  return { promise, resolve };
}

/** A slot, a window and a fetch for the panel loader: what the page gives it, as plain objects. */
function panelRig() {
  const slot: FakeFrame[] = [];
  const created: FakeFrame[] = [];
  const removed: FakeFrame[] = [];
  const calls: { path: string; init: RequestInit }[] = [];
  const states: { id: string; state: PanelState; message?: string }[] = [];
  const listeners = new Set<(ev: PanelMessage) => void>();
  let answer: (path: string, init: RequestInit) => Promise<Response> = async () => response(200, '{"ok":true}');
  const host: PanelHost<FakeFrame> = {
    create: (tag, attrs) => { const f = fakeFrame(tag, attrs); created.push(f); return f; },
    append: (el) => { slot.push(el); },
    remove: (el) => { removed.push(el); const i = slot.indexOf(el); if (i >= 0) slot.splice(i, 1); },
    holds: (el) => slot.includes(el),
    listen: (fn) => { listeners.add(fn); return () => listeners.delete(fn); },
    fetch: (path, init) => { calls.push({ path, init }); return answer(path, init); },
    onState: (id, state, message) => { states.push({ id, state, message }); },
  };
  return {
    host, slot, created, removed, calls, states, listeners,
    /** a window message, as the page's `message` event delivers it */
    send: (source: unknown, data: unknown) => { for (const fn of [...listeners]) fn({ source, data }); },
    /** the document took the frame out with its slot (a re-render the page did not ask for) */
    lose: (el: FakeFrame) => { const i = slot.indexOf(el); if (i >= 0) slot.splice(i, 1); },
    answer: (fn: (path: string, init: RequestInit) => Promise<Response>) => { answer = fn; },
  };
}

const tick = () => new Promise<void>((r) => { setTimeout(r, 0); });

const engine = {
  backend: { id: 'engine', label: 'Engine', url: 'http://127.0.0.1:8120/v1' },
  status: { plugins: [] }, host_on: true, config: { engine_repo: '', engine_unit: '', backend_id: '' }, safe_mode: false,
} as unknown as LabEngineStatus;
const me = { authenticated: true, permissions: ['read', 'trust'] } as unknown as Me;

function detailOf(p: LabPlugin): LabDetail {
  return { plugin: p, manifest: {}, readme: '', credits: '', paper: null, skills: [], files: p.files, audit: [], stack_commit: '', requires: [] };
}

/** The page with the Lab's calls, the signed-in one and the slot as plain objects. */
function pageRig(list: LabPlugin[] = [plugin()], over: Partial<LabApi> = {}) {
  const rig = panelRig();
  const calls: string[] = [];
  const api = {
    plugins: async () => { calls.push('plugins'); return { plugins: [...list], epoch: 'e', lab_dir: '/lab' }; },
    plugin: async (id: string) => { calls.push(`plugin:${id}`); return detailOf(list.find((p) => p.id === id) ?? plugin({ id })); },
    registry: async () => { calls.push('registry'); return { plugins: [] }; },
    engine: async () => { calls.push('engine'); return engine; },
    install: async () => { calls.push('install'); return { ok: true }; },
    enable: async (id: string) => { calls.push(`enable:${id}`); return { id, enabled: true }; },
    disable: async (id: string) => { calls.push(`disable:${id}`); return { id, enabled: false }; },
    uninstall: async (id: string) => { calls.push(`uninstall:${id}`); return { uninstalled: id }; },
    config: async (cfg: unknown) => { calls.push('config'); return { config: cfg }; },
    update: async (id: string) => {
      calls.push(`update:${id}`);
      return { ok: true, plugin: plugin({ id }), updated_from: '0.1.0', updated_to: '0.2.0' };
    },
    checkUpdates: async () => { calls.push('check'); return { checked_at: '2026-12-31T08:00:00Z', updates: {} }; },
    updates: async () => { calls.push('updates'); return { checked_at: '', updates: {} }; },
    ...over,
  } as unknown as LabApi;
  const page = new LabPage({ api, me: async () => me, panel: rig.host, confirm: () => true });
  return { page, rig, calls, list };
}

afterEach(() => {
  setRights(null);
  setViews(null);
});

describe('Lab panel framing', () => {
  it('frames /dashboard/lab/<id>/frame with the version, a nonce and the element, sandboxed', async () => {
    expect(frameUrl(plugin(), 3)).toBe('/dashboard/lab/packed-kv/frame?v=0.1.0&n=3&tag=lab-packed-kv');
    expect(pageUrl(plugin(), 3)).toBe('/dashboard/lab/packed-kv/page?v=0.1.0&n=3&tag=lab-packed-kv');
    expect(frameUrl(plugin({ id: 'a/b', version: '', ui_element: 'lab-a b' }), 1)).toBe('/dashboard/lab/a%2Fb/frame?v=0&n=1&tag=lab-a%20b');
    const rig = panelRig();
    const loader = new PanelLoader(rig.host);
    await expect(loader.show(plugin())).resolves.toBe(true);
    expect(rig.created.length).toBe(1);
    const f = rig.created[0];
    expect(f.tag).toBe('iframe');
    expect(f.attrs).toEqual({
      sandbox: 'allow-scripts',
      src: '/dashboard/lab/packed-kv/frame?v=0.1.0&n=1&tag=lab-packed-kv',
      title: 'Lab panel packed-kv',
      'data-state': 'loading',
    });
    expect(rig.slot).toEqual([f]);
    expect(loader.current).toBe('packed-kv');
    expect(rig.states).toEqual([{ id: 'packed-kv', state: 'loading' }]);
  });

  it('keeps one frame, removes it on a disable and frames the next enable with a fresh nonce', async () => {
    const rig = panelRig();
    const loader = new PanelLoader(rig.host);
    const p = plugin();

    await loader.show(p);
    await expect(loader.show(p)).resolves.toBe(true);
    expect(rig.created.length).toBe(1);

    loader.onDisabled('packed-kv');
    expect(rig.slot).toEqual([]);
    expect(rig.removed.length).toBe(1);
    expect(rig.listeners.size).toBe(0);
    expect(loader.current).toBeNull();

    await loader.show(p);
    expect(rig.created[1].attrs.src).toBe('/dashboard/lab/packed-kv/frame?v=0.1.0&n=2&tag=lab-packed-kv');
    expect(loader.nonceFor('packed-kv')).toBe(3);

    // a new version is a new frame; another plugin takes the slot
    await loader.show(plugin({ version: '0.2.0' }));
    expect(rig.slot.length).toBe(1);
    expect(rig.created[2].attrs.src).toContain('v=0.2.0&n=3');
    await loader.show(plugin({ id: 'other', ui_element: 'lab-other' }));
    expect(rig.slot.map((f) => f.attrs.title)).toEqual(['Lab panel other']);
  });

  it('frames nothing for a disabled plugin, one without a panel, or an element name the Lab refuses', async () => {
    expect(panelTagOk('lab-packed-kv')).toBe(true);
    expect(panelTagOk('lab-a1-b2')).toBe(true);
    for (const bad of ['', 'lab-', 'lab--x', 'lab-X', 'Lab-x', 'lab-x_y', 'lab-x.y', 'x-lab', 'lab-x-', 'lab-x--y', 'lab-x ', ' lab-x', null, undefined, 5]) {
      expect(panelTagOk(bad)).toBe(false);
    }
    expect(panelSlotFor(plugin())).toBe(true);
    expect(panelSlotFor(plugin({ enabled: false }))).toBe(false);
    expect(panelSlotFor(plugin({ panel: false }))).toBe(false);
    expect(panelSlotFor(plugin({ ui_element: '' }))).toBe(false);
    expect(panelSlotFor(plugin({ ui_element: 'lab-Bad' }))).toBe(false);

    const rig = panelRig();
    const loader = new PanelLoader(rig.host);
    await loader.show(plugin({ id: 'other', ui_element: 'lab-other' }));
    expect(rig.slot.length).toBe(1);
    await expect(loader.show(plugin({ enabled: false }))).resolves.toBe(false);
    expect(rig.slot).toEqual([]);
    expect(loader.current).toBeNull();
    await expect(loader.show(plugin({ ui_element: 'lab-Bad' }))).resolves.toBe(false);
    expect(rig.created.length).toBe(1);
  });

  it("relays a panel's fetch with the page's session and posts the answer back", async () => {
    const rig = panelRig();
    const loader = new PanelLoader(rig.host);
    await loader.show(plugin());
    const f = rig.created[0];

    rig.send(f.win, { type: 'lab-fetch', id: 'packed-kv', rid: 'r1', method: 'GET', path: '/v1/engine/lab/packed-kv/status?x=1', body: null });
    await tick();
    expect(rig.calls).toEqual([{ path: '/v1/engine/lab/packed-kv/status?x=1', init: { method: 'GET', credentials: 'same-origin', cache: 'no-store' } }]);
    expect(f.posted).toEqual([{
      message: { type: 'lab-fetch-result', rid: 'r1', status: 200, body: '{"ok":true}', contentType: 'application/json' },
      targetOrigin: '*',
    }]);

    rig.send(f.win, { type: 'lab-fetch', id: 'packed-kv', rid: 7, method: 'POST', path: '/v1/engine/lab/packed-kv/run', body: '{"n":2}' });
    await tick();
    expect(rig.calls[1].init).toEqual({
      method: 'POST', credentials: 'same-origin', cache: 'no-store', headers: { 'Content-Type': 'application/json' }, body: '{"n":2}',
    });
    expect(f.posted[1].message).toEqual({ type: 'lab-fetch-result', rid: 7, status: 200, body: '{"ok":true}', contentType: 'application/json' });

    // the engine's own answers are passed on as they are, a failed call as an error
    rig.answer(async () => response(404, '{"error":"no such route"}'));
    rig.send(f.win, { type: 'lab-fetch', id: 'packed-kv', rid: 'r3', method: 'GET', path: '/v1/engine/lab/packed-kv/nope', body: null });
    await tick();
    expect(f.posted[2].message).toEqual({ type: 'lab-fetch-result', rid: 'r3', status: 404, body: '{"error":"no such route"}', contentType: 'application/json' });
    rig.answer(async () => { throw new Error('engine unreachable'); });
    rig.send(f.win, { type: 'lab-fetch', id: 'packed-kv', rid: 'r4', method: 'GET', path: '/v1/engine/lab/packed-kv/status', body: null });
    await tick();
    expect(f.posted[3].message).toEqual({ type: 'lab-fetch-result', rid: 'r4', error: 'engine unreachable' });
  });

  it('ignores a message from any other window', async () => {
    const rig = panelRig();
    const loader = new PanelLoader(rig.host);
    await loader.show(plugin());
    const f = rig.created[0];

    rig.send({}, { type: 'lab-fetch', id: 'packed-kv', rid: 'r1', method: 'GET', path: '/v1/engine/lab/packed-kv/status', body: null });
    rig.send(undefined, { type: 'lab-panel', id: 'packed-kv', state: 'error', message: 'from nowhere' });
    await tick();
    expect(rig.calls).toEqual([]);
    expect(f.posted).toEqual([]);
    expect(f.attrs['data-state']).toBe('loading');

    // the frame in the slot is the one answered; a frame that has left is not
    loader.clear();
    rig.send(f.win, { type: 'lab-fetch', id: 'packed-kv', rid: 'r2', method: 'GET', path: '/v1/engine/lab/packed-kv/status', body: null });
    await tick();
    expect(rig.calls).toEqual([]);
    expect(f.posted).toEqual([]);
  });

  it("answers with an error a foreign id, another plugin's routes, a `..` or a `backend`", async () => {
    expect(panelFetchOk('packed-kv', '/v1/engine/lab/packed-kv/')).toBe(true);
    expect(panelFetchOk('packed-kv', '/v1/engine/lab/packed-kv/a/b?x=1&y=2')).toBe(true);
    const bad = [
      { id: 'other', path: '/v1/engine/lab/other/status' },
      { id: 'packed-kv', path: '/v1/engine/lab/other/status' },
      { id: 'packed-kv', path: '/v1/engine/lab/packed-kv/../other/status' },
      { id: 'packed-kv', path: '/v1/engine/lab/packed-kv/%2e%2e/other/status' },
      { id: 'packed-kv', path: '/v1/engine/lab/packed-kv/status?backend=other' },
      { id: 'packed-kv', path: '/v1/engine/lab/packed-kv/status?x=1&Backend=other' },
      { id: 'packed-kv', path: '/v1/dashboard/lab/plugins' },
      { id: 'packed-kv', path: '/v1/engine/lab/packed-kv' },
      { id: 'packed-kv', path: '/v1/engine/lab/packed-kvevil/x' },
      { id: 'packed-kv', path: 'https://evil.invalid/v1/engine/lab/packed-kv/x' },
      { id: 'packed-kv', path: '//evil.invalid/v1/engine/lab/packed-kv/x' },
    ];
    for (const b of bad) expect(panelFetchOk('packed-kv', b.path)).toBe(false);

    const rig = panelRig();
    const loader = new PanelLoader(rig.host);
    await loader.show(plugin());
    const f = rig.created[0];
    bad.forEach((b, i) => rig.send(f.win, { type: 'lab-fetch', id: b.id, rid: `b${i}`, method: 'GET', path: b.path, body: null }));
    await tick();
    expect(rig.calls).toEqual([]);
    expect(f.posted.map((p) => p.message)).toEqual(bad.map((_b, i) => ({
      type: 'lab-fetch-result', rid: `b${i}`, error: 'a panel may only fetch /v1/engine/lab/packed-kv/…',
    })));
    expect(f.posted.every((p) => p.targetOrigin === '*')).toBe(true);
  });

  it("reflects the frame's ready and error on the iframe; a foreign id or another window changes nothing", async () => {
    const rig = panelRig();
    const loader = new PanelLoader(rig.host);
    await loader.show(plugin());
    const f = rig.created[0];

    rig.send(f.win, { type: 'lab-panel', id: 'packed-kv', state: 'ready' });
    expect(f.attrs['data-state']).toBe('ready');
    rig.send(f.win, { type: 'lab-panel', id: 'other', state: 'error', message: 'not mine' });
    expect(f.attrs['data-state']).toBe('ready');
    rig.send({}, { type: 'lab-panel', id: 'packed-kv', state: 'error', message: 'from nowhere' });
    expect(f.attrs['data-state']).toBe('ready');
    rig.send(f.win, { type: 'lab-panel', id: 'packed-kv', state: 'error', message: 'panel.js: 404' });
    expect(f.attrs['data-state']).toBe('error');
    expect(rig.states).toEqual([
      { id: 'packed-kv', state: 'loading' },
      { id: 'packed-kv', state: 'ready' },
      { id: 'packed-kv', state: 'error', message: 'panel.js: 404' },
    ]);
  });

  it('a show() that a later show() or a clear() overtook leaves no stale frame in the slot', async () => {
    const rig = panelRig();
    const loader = new PanelLoader(rig.host);
    const first = deferred();
    rig.host.ready = () => first.promise;

    const a = loader.show(plugin({ id: 'a', ui_element: 'lab-a' }));
    const b = loader.show(plugin({ id: 'b', ui_element: 'lab-b' }));
    first.resolve();
    await expect(a).resolves.toBe(false);
    await expect(b).resolves.toBe(true);
    expect(rig.slot.length).toBe(1);
    expect(rig.slot[0].attrs.src).toContain('/b/frame');
    expect(rig.created.length).toBe(2);
    expect(rig.removed).toEqual([rig.created[0]]);
    expect(loader.current).toBe('b');

    const second = deferred();
    rig.host.ready = () => second.promise;
    const c = loader.show(plugin({ id: 'c', ui_element: 'lab-c' }));
    loader.clear();
    second.resolve();
    await expect(c).resolves.toBe(false);
    expect(rig.slot).toEqual([]);
    expect(loader.current).toBeNull();
    expect(rig.listeners.size).toBe(0);
  });

  it('frames the panel again when the slot has lost the frame, and keeps nothing when there is no slot', async () => {
    const rig = panelRig();
    const loader = new PanelLoader(rig.host);
    await loader.show(plugin());
    const first = rig.created[0];
    rig.lose(first);
    expect(rig.slot).toEqual([]);

    await loader.show(plugin());
    expect(rig.slot.length).toBe(1);
    expect(rig.slot[0]).not.toBe(first);
    expect(rig.created[1].attrs.src).toContain('n=2');

    rig.host.append = () => {};
    await expect(loader.show(plugin({ id: 'x', ui_element: 'lab-x' }))).resolves.toBe(false);
    expect(loader.current).toBeNull();
    expect(rig.slot).toEqual([]);
  });
});

describe('The Lab page', () => {
  it('loads, selects the first plugin, frames its panel and shows what the frame reports', async () => {
    const { page, rig } = pageRig();
    await page.init();
    expect(page.loading).toBe(false);
    expect(page.selected).toBe('packed-kv');
    expect(page.detail?.plugin.id).toBe('packed-kv');
    expect(page.canWrite).toBe(true);
    expect(rig.slot.length).toBe(1);

    rig.send(rig.slot[0].win, { type: 'lab-panel', id: 'packed-kv', state: 'error', message: 'panel.js: 404' });
    expect(page.panelError).toBe('The panel did not load: panel.js: 404');
    rig.send(rig.slot[0].win, { type: 'lab-panel', id: 'packed-kv', state: 'ready' });
    expect(page.panelError).toBe('');
  });

  it('frames no panel for a plugin whose element name the Lab refuses', async () => {
    const { page, rig } = pageRig([plugin({ ui_element: 'lab-Bad' })]);
    await page.init();
    expect(rig.created).toEqual([]);
    expect(page.loader.current).toBeNull();
  });

  it('keeps the panel slot across a tab switch', async () => {
    const { page, rig } = pageRig();
    await page.init();
    const frame = rig.slot[0];

    page.switchTab('engine');
    await tick();
    expect(page.tab).toBe('engine');
    page.switchTab('installed');
    await tick();
    expect(page.tab).toBe('installed');
    expect(rig.slot).toEqual([frame]);
    expect(rig.created.length).toBe(1);
    expect(rig.removed).toEqual([]);
    expect(page.loader.current).toBe('packed-kv');

    // and when the slot was lost with its frame, coming back to Installed frames the panel again
    rig.lose(frame);
    page.switchTab('engine');
    page.switchTab('installed');
    await tick();
    expect(rig.slot.length).toBe(1);
    expect(rig.slot[0].attrs.src).toContain('/packed-kv/frame');
    expect(rig.created.length).toBe(2);
  });

  it('takes the frame and its listener away when the view leaves the page', async () => {
    const { page, rig } = pageRig();
    await page.init();
    expect(rig.listeners.size).toBe(1);
    page.dispose();
    expect(rig.slot).toEqual([]);
    expect(rig.listeners.size).toBe(0);
  });

  it('Reload re-fetches the selected plugin and the engine status, the same plugin selected or not', async () => {
    const list = [plugin(), plugin({ id: 'other', name: 'Other', ui_element: 'lab-other', panel: false })];
    const { page, calls } = pageRig(list);
    await page.init();
    expect(calls).toEqual(['plugins', 'plugin:packed-kv', 'engine']);

    calls.length = 0;
    list[0].version = '0.2.0';
    await page.reload();
    expect(calls).toEqual(['plugin:packed-kv', 'engine']);
    expect(page.detail?.plugin.version).toBe('0.2.0');
    expect(page.busy).toBeNull();
    expect(page.error).toBe('');

    // another plugin: Details loads it once, Reload loads it again with the engine status
    await page.select('other');
    expect(calls).toEqual(['plugin:packed-kv', 'engine', 'plugin:other']);
    await page.reload();
    expect(calls).toEqual(['plugin:packed-kv', 'engine', 'plugin:other', 'plugin:other', 'engine']);
  });

  it('states the Update button: shown for a newer version, disabled while the plugin is enabled', () => {
    expect(updateState(plugin())).toEqual({ show: false, words: '', disabled: false, note: '' });
    expect(updateState(plugin({ enabled: false, update_available: true, latest_version: '0.2.0' })))
      .toEqual({ show: true, words: 'Update available: 0.2.0', disabled: false, note: '' });
    expect(updateState(plugin({ enabled: true, update_available: true, latest_version: '0.2.0' })))
      .toEqual({ show: true, words: 'Update available: 0.2.0', disabled: true, note: 'Disable it to update' });
    expect(updateState(plugin({ enabled: false, update_available: true, latest_version: '' })).words).toBe('Update available');
    expect(lastCheckedWords('')).toBe('');
    expect(lastCheckedWords(undefined)).toBe('');
    expect(lastCheckedWords('2026-12-31T08:00:00Z')).toBe('Last checked 2026-12-31 08:00:00Z');
    expect(updateRefused({ error: { type: 'enabled', message: 'disable it first' } })).toBe(true);
    expect(updateRefused({ error: { type: 'needs_confirmation' } })).toBe(false);
    expect(updateRefused(undefined)).toBe(false);
  });

  it('Update replaces a disabled plugin and reads the list again; an enabled one is told to disable it', async () => {
    const { page, calls } = pageRig([plugin({ enabled: false, update_available: true, latest_version: '0.2.0' })]);
    await page.init();
    calls.length = 0;
    await page.doUpdate('packed-kv');
    expect(calls).toEqual(['update:packed-kv', 'plugins', 'plugin:packed-kv']);
    expect(page.notice).toBe('Updated Packed KV from 0.1.0 to 0.2.0.');
    expect(page.error).toBe('');
    expect(page.busy).toBeNull();

    const refused = pageRig([plugin({ update_available: true, latest_version: '0.2.0' })], {
      update: async () => {
        throw new ApiError('/v1/dashboard/lab/plugins/packed-kv/update', 409, 'the plugin is enabled', 'enabled', { error: { type: 'enabled', message: 'the plugin is enabled' } });
      },
    });
    await refused.page.init();
    await refused.page.doUpdate('packed-kv');
    expect(refused.page.error).toBe('Disable it to update');
    expect(refused.page.notice).toBe('');
  });

  it('Check for updates runs the check and refreshes the list', async () => {
    const none = pageRig();
    await none.page.init();
    none.calls.length = 0;
    await none.page.checkUpdates();
    expect(none.calls).toEqual(['check', 'plugins', 'plugin:packed-kv']);
    expect(none.page.notice).toBe('Checked for updates: every plugin is at its newest version.');

    const some = pageRig([plugin(), plugin({ id: 'other', name: 'Other', ui_element: 'lab-other', panel: false })], {
      checkUpdates: async () => ({ checked_at: '2026-12-31T08:00:00Z', updates: { 'packed-kv': '0.2.0' } }),
    });
    await some.page.init();
    await some.page.checkUpdates();
    expect(some.page.notice).toBe('Checked for updates: 1 plugin has a newer version (packed-kv).');
    expect(some.page.error).toBe('');
  });
});

describe('Lab write right and the read-only note', () => {
  const me = (permissions: string[]) => ({ authenticated: true, permissions }) as never;
  it('admins and owners write; viewers, operators and the signed-out do not', () => {
    expect(canWriteLab(me(['read', 'trust', 'settings:write']))).toBe(true);
    expect(canWriteLab(me(['read', 'settings:write', 'fleet:write']))).toBe(false);
    expect(canWriteLab(me(['read']))).toBe(false);
    expect(canWriteLab({ authenticated: false, permissions: ['trust'] } as never)).toBe(false);
    expect(canWriteLab(null)).toBe(false);
    expect(READ_ONLY_NOTE).toMatch(/Read-only/);
    expect(READ_ONLY_NOTE).toMatch(/admin or owner/);
  });
  it('names the tabs and the chat-mode limit', () => {
    expect(TABS).toEqual(['installed', 'install', 'registry', 'engine']);
    expect(tabTitle('registry')).toBe('Registry');
    expect(CHAT_MODE_NOTE).toMatch(/chat mode/);
    expect(CHAT_MODE_NOTE).toMatch(/cannot run there/);
  });
});

describe('Confirmation before a restart-class plugin changes', () => {
  it('a none/hot plugin enables with no question; a patch/restart plugin asks and says what it interrupts', () => {
    expect(enablePlan(plugin())).toEqual({ confirm: false, id: 'packed-kv', confirmRestart: false, cascade: false });
    const hot = plugin({ kind: 'extension', reload: 'hot', has_ext: true });
    expect(enablePlan(hot).confirm).toBe(false);
    const patch = plugin({ id: 'expert-reduction', name: 'Expert reduction', kind: 'patch', reload: 'restart', has_patch: true, panel: false });
    const ask = enablePlan(patch);
    expect(ask.confirm).toBe(true);
    if (ask.confirm) {
      expect(ask.action).toBe('enable');
      expect(ask.message).toMatch(/restarts the engine/);
      expect(ask.message).toMatch(/in flight/);
      expect(ask.message).toMatch(/applies its patch/);
    }
    expect(enablePlan(patch, true)).toEqual({ confirm: false, id: 'expert-reduction', confirmRestart: true, cascade: false });
    // a server refusal on a hot plugin (the Lab host was off) is confirmed like any restart
    expect(enablePlan(hot, true)).toEqual({ confirm: false, id: 'packed-kv', confirmRestart: true, cascade: false });
    expect(needsRestart(plugin({ reload: 'restart' }))).toBe(true);
    expect(needsRestart(hot)).toBe(false);
  });

  it('a patch plugin does not disable without confirmation', () => {
    const patch = plugin({ id: 'expert-reduction', name: 'Expert reduction', kind: 'patch', reload: 'restart', has_patch: true, panel: false });
    const ask = disablePlan(patch);
    expect(ask.confirm).toBe(true);
    if (ask.confirm) {
      expect(ask.action).toBe('disable');
      expect(ask.message).toMatch(/restarts the engine/);
      expect(ask.message).toMatch(/in flight/);
      expect(ask.message).toMatch(/reverts its patch/);
    }
    expect(disablePlan(patch, [], true)).toEqual({ confirm: false, id: 'expert-reduction', confirmRestart: true, cascade: false });
    const app = plugin();
    expect(disablePlan(app).confirm).toBe(false);
  });

  it('dependants turn a disable into one cascading question', () => {
    const base = plugin({ id: 'base', name: 'Base patch', kind: 'patch', reload: 'restart', has_patch: true, panel: false });
    const ask = disablePlan(base, ['child']);
    expect(ask.confirm).toBe(true);
    if (ask.confirm) {
      expect(ask.cascade).toBe(true);
      expect(ask.message).toMatch(/child depend/);
      expect(ask.message).toMatch(/base, child/);
      expect(ask.message).toMatch(/restarts the engine/);
    }
    expect(disablePlan(base, ['child'], true, false)).toEqual({ confirm: false, id: 'base', confirmRestart: true, cascade: true });
    expect(disablePlan(base, [], true)).toEqual({ confirm: false, id: 'base', confirmRestart: true, cascade: false });
  });

  it("turns the server's 409 into the same question, with its words and dependants", () => {
    const nc = refusalOf({ error: { type: 'needs_confirmation', message: 'disabling x restarts the engine; pass confirm_restart=true' } });
    expect(nc).toEqual({ type: 'needs_confirmation', message: 'disabling x restarts the engine; pass confirm_restart=true' });
    const dep = refusalOf({ error: { type: 'needs_dependants', message: 'y is required by enabled plugin(s) child', dependants: ['child'] } });
    expect(dep?.type).toBe('needs_dependants');
    expect(dep?.dependants).toEqual(['child']);
    expect(refusalOf({ error: { type: 'permission_denied', message: 'no' } })).toBeNull();
    expect(refusalOf({ error: { type: 'needs_confirmation', message: 'm' } })?.message).toBe('m');
    expect(refusalOf(undefined)).toBeNull();
    expect(refusalOf({ error: { type: 'needs_confirmation' } })?.message).toBe('The Lab asked to confirm.');
  });
});

describe('Registry, engine status and result words', () => {
  it('maps a registry entry to an install body, or null when it names no repository', () => {
    expect(registryInstall({ id: 'x', url: 'https://github.com/o/r' })).toEqual({ url: 'https://github.com/o/r' });
    expect(registryInstall({ id: 'x', repo: 'https://github.com/o/r', ref: 'v1', subdir: 'plugins/x' })).toEqual({ url: 'https://github.com/o/r', ref: 'v1', subdir: 'plugins/x' });
    expect(registryInstall({ id: 'x', source: 'https://github.com/o/r' })).toEqual({ url: 'https://github.com/o/r' });
    expect(registryInstall({ id: 'x', repo: '  ' })).toBeNull();
    expect(registryInstall({ id: 'x' })).toBeNull();
    expect(registryInstall({ id: 'x', url: '  ', repo: 'https://github.com/o/r' })).toEqual({ url: 'https://github.com/o/r' });
  });

  it('reads the engine status for a plugin and says its state in words', () => {
    const engine = {
      backend: { id: 'engine', label: 'Engine', url: 'http://127.0.0.1:8120/v1' },
      status: { plugins: [
        { id: 'a', enabled: true, loaded: true, routes: ['/v1/lab/a/', '/v1/lab/a/x'] },
        { id: 'b', enabled: true, loaded: false },
        { id: 'c', enabled: true, loaded: false, load_error: 'ImportError: no module' },
      ] },
      host_on: true, config: { engine_repo: '', engine_unit: '', backend_id: '' }, safe_mode: false,
    } as unknown as LabEngineStatus;
    expect(statusFor(engine, 'a')?.loaded).toBe(true);
    expect(statusFor(engine, 'zzz')).toBeNull();
    expect(statusFor(null, 'a')).toBeNull();
    expect(engineWords(statusFor(engine, 'a'))).toMatch(/loaded · 2 route prefixes/);
    expect(engineWords(statusFor(engine, 'b'))).toMatch(/enabled, not loaded/);
    expect(engineWords(statusFor(engine, 'c'))).toMatch(/not loaded: ImportError/);
    expect(engineWords(null)).toMatch(/has not reported/);
  });

  it('validates the config form before sending it', () => {
    expect(configError({ engine_repo: '/home/engine', engine_unit: 'tandem-engine-8020', backend_id: 'engine' })).toBeNull();
    expect(configError({ engine_repo: '', engine_unit: '', backend_id: '' })).toBeNull();
    expect(configError({ engine_repo: 'relative/path', engine_unit: '', backend_id: '' })).toMatch(/absolute path/);
    expect(configError({ engine_repo: '/x', engine_unit: 'two units', backend_id: '' })).toMatch(/unit name/);
  });

  it('reports the effective knobs with env_ok, in words', () => {
    expect(knobsText({ NEMOCHONK_MOE_TOPK: '7' })).toBe('NEMOCHONK_MOE_TOPK=7');
    expect(knobsText({ A: '1', B: '2' })).toBe('A=1 B=2');
    expect(knobsText(undefined)).toBe('');
    const p = plugin({ env: ['NEMOCHONK_MOE_TOPK'], knobs: { NEMOCHONK_MOE_TOPK: '7' }, env_ok: true });
    expect(envWords(p)).toBe('effective');
    expect(envWords({ ...p, env_ok: false, missing: ['NEMOCHONK_MOE_TOPK'] })).toBe('missing in the engine environment: NEMOCHONK_MOE_TOPK');
    expect(envWords({ ...p, env_ok: false, missing: [] })).toBe('missing in the engine environment: NEMOCHONK_MOE_TOPK');
    expect(envWords({ ...p, env_ok: null })).toBe('not checked (engine environment not read)');
    expect(envWords({ ...p, enabled: false })).toBe('not checked (disabled)');
    expect(envWords(plugin())).toBe('');
    expect(resultWords({ id: 'x', enabled: true, restarted: true, env_ok: true, knobs: { NEMOCHONK_MOE_TOPK: '7' } }, 'enable'))
      .toBe('x enabled; the engine restarted. Knobs effective: NEMOCHONK_MOE_TOPK=7.');
    expect(resultWords({ id: 'x', enabled: true, restarted: true, env_ok: false, knobs: { NEMOCHONK_MOE_TOPK: '7' }, missing: ['NEMOCHONK_MOE_TOPK'] }, 'enable'))
      .toBe('x enabled; the engine restarted. Knobs missing in the engine environment: NEMOCHONK_MOE_TOPK.');
  });

  it('words the Lab host state, the verify result and the manifest rules', () => {
    expect(LAB_HOST_OFF_NOTE).toMatch(/Lab host is not running on this engine/);
    expect(labHostRunning(null)).toBe(false);
    expect(labHostRunning({ lab_host: false } as never)).toBe(false);
    expect(labHostRunning({ lab_host: true } as never)).toBe(true);
    expect(labHostRunning({} as never)).toBe(true);
    expect(verifyWords(true)).toBe('verify passed');
    expect(verifyWords(false)).toBe('verify failed');
    expect(verifyWords(null)).toBe('verify not run');
    expect(verifyWords(undefined)).toBe('verify not run');
    expect(MANIFEST_RULES).toMatch(/MAJOR\.MINOR\.PATCH/);
    expect(MANIFEST_RULES).toMatch(/100755/);
    expect(configError({ engine_repo: '', engine_unit: '', backend_id: '', engine_python: 'relative/py' })).toMatch(/engine_python must be an absolute path/);
    expect(resultWords({ id: 'x', enabled: true, restarted: true, verify_ok: true }, 'enable')).toBe('x enabled; the engine restarted. Verify passed.');
    expect(resultWords({ id: 'x', enabled: true, restarted: true, verify_ok: false }, 'enable')).toBe('x enabled; the engine restarted. Verify failed.');
  });

  it('drops non-https links from a manifest, README or registry entry', () => {
    expect(safeExternalUrl('https://arxiv.org/abs/2612.13386')).toBe('https://arxiv.org/abs/2612.13386');
    expect(safeExternalUrl('javascript:alert(1)')).toBeNull();
    expect(safeExternalUrl('data:text/html,hi')).toBeNull();
    expect(safeExternalUrl('http://example.invalid/')).toBeNull();
    expect(safeExternalUrl('not a url')).toBeNull();
    expect(safeExternalUrl('')).toBeNull();
    expect(safeExternalUrl(undefined)).toBeNull();
  });

  it('summarises a result for the notice line', () => {
    expect(resultWords({ ok: true }, 'install')).toMatch(/Installed \(disabled\)/);
    expect(resultWords({ uninstalled: 'x' }, 'uninstall')).toBe('Removed x.');
    expect(resultWords({ id: 'x', enabled: true, restarted: true, loaded: true }, 'enable')).toBe('x enabled; the engine restarted and loaded.');
    expect(resultWords({ id: 'x', enabled: true, already: true }, 'enable')).toBe('x was already enabled.');
    expect(resultWords({ id: 'x', enabled: false, restarted: true, disabled: ['x', 'y'] }, 'disable')).toBe('x disabled (x, y); the engine restarted.');
    expect(resultWords({ id: 'x', enabled: false, already: true }, 'disable')).toBe('x was already disabled.');
  });
});

describe('The Lab in the menu and the router, under Settings', () => {
  it('routes #/lab to the lab view and has the section name', () => {
    expect(VIEWS).toContain('lab');
    expect(parseHash('#/lab').view).toBe('lab');
    expect(sectionOf('lab')).toBe('lab');
    expect(crumb('lab')).toEqual({ group: 'Settings', label: 'Lab' });
  });

  it('shows Lab only to those with trust, keeps the Settings tail, and never edits MENU', () => {
    const menuIds = () => menuNow().flatMap((g) => g.items.map((i) => i.id));
    expect(MENU.flatMap((g) => g.items.map((i) => i.id))).not.toContain('lab');
    setRights(['read', 'self']);
    expect(menuIds()).not.toContain('lab');
    expect(menuNow().find((g) => g.label === 'Settings')!.items.map((i) => i.label)).toEqual(['Get started', 'Add engine', 'Add Spark', 'App', 'Account']);
    setRights(['read', 'self', 'users']);
    expect(menuNow().find((g) => g.label === 'Settings')!.items.map((i) => i.label).slice(-2)).toEqual(['Account', 'Users & access']);
    setRights(['read', 'self', 'users', 'trust']);
    expect(menuIds()).toContain('lab');
    expect(menuNow().find((g) => g.label === 'Settings')!.items.map((i) => i.label)).toEqual(['Get started', 'Add engine', 'Add Spark', 'App', 'Lab', 'Account', 'Users & access']);
    setRights(null);
    expect(menuNow()).toBe(MENU);
    expect(menuIds()).not.toContain('lab');
    // a hidden role-view set does not hide Lab: it is not one of the role-viewed sections
    setRights(['read', 'self', 'users', 'trust']);
    setViews(['chat']);
    expect(menuNow().flatMap((g) => g.items.map((i) => i.id))).toContain('lab');
  });
});

describe('Detail helpers', () => {
  it('reads the manifest rows, counts and the audit line', () => {
    const detail = {
      plugin: plugin({ kind: 'patch', reload: 'restart', has_patch: true }),
      manifest: {
        plugin: { id: 'packed-kv', version: '0.1.0', kind: 'patch', license: 'MIT', homepage: 'https://example.invalid/p' },
        engine: { base_commit: 'abc1234', models: ['nemochonk-*'] },
        reload: { class: 'restart', reason: 'touches an op' },
      },
      readme: '# Hi', credits: 'credits', paper: { title: 'A paper', url: 'https://arxiv.org/abs/1' },
      skills: [{ name: 'tuning', description: 'how to tune' }], files: ['lab.toml', 'README.md', 'CREDITS.md'],
      audit: [{ ts: '2026-12-30T14:00:00Z', actor: 'appowner', action: 'enable', id: 'packed-kv', version: '0.1.0', outcome: 'ok' }],
      stack_commit: 'abc', requires: [],
    } as unknown as LabDetail;
    const rows = manifestRows(detail);
    expect(rows.map((r) => r.label)).toEqual(expect.arrayContaining(['Id', 'Version', 'Kind', 'License', 'Homepage', 'Engine', 'Models', 'Paper']));
    expect(rows.find((r) => r.label === 'Kind')!.value).toBe('patch · restart');
    expect(rows.find((r) => r.label === 'Engine')!.value).toBe('base abc1234');
    expect(rows.find((r) => r.label === 'Models')!.value).toBe('nemochonk-*');
    expect(detailCounts(detail)).toBe('3 files · 1 skill · 1 audit line');
    expect(auditWords(detail.audit[0])).toBe('2026-12-30 14:00:00Z · appowner · enable · ok');
    expect(kindWords({ kind: 'app', reload: 'none' })).toBe('app · none');
  });
});
