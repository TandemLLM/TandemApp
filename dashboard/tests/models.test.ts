// VIS-253 (tests for VIS-252): Fleet → Models. The pure parts of the three pages (src/lib/models.ts):
// a card's actions and words, the scope, the placement bar, the type and members to offer, the body
// that creates a deployment, the weights matrix's cells; the mock's Setup Guide relay and its plans
// (mock/setup-relay.ts) as the controller answers them (proxy/fleetsetup.py), every answer valid
// against fleet-v1; and the Setup Guide of another Spark (src/setup/api.ts): its routes through the
// relay, a write only after the controller's plan and the user's yes, with the plan's confirm.

import { EventEmitter } from 'node:events';
import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import Ajv2020 from 'ajv/dist/2020.js';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MockFleet } from '../mock/fleet.ts';
import { createMockMiddleware } from '../mock/server.ts';
import { bound, writeOf } from '../mock/setup-relay.ts';
import type { FleetDeployment, Placement, PlacementNode, SetupConfirm, WeightsCopyJob, WeightsMatrix } from '../src/api/fleet.ts';
import { basisWord, capabilityWords, copyWords, countWords, depActions, depCounts, linkWords, managedWords, MEMBER_WORD, membersFor, memberTone, newDeployment, phaseWords, pickType, placeBar, scoped, setSimpleMode, shortId, simpleMode, sizeWords, SPLIT_MOVE, SPLIT_NO_PLAN, stageBar, tileFigures, weightsCell } from '../src/lib/models.ts';
import { ApiError } from '../src/api/client.ts';
import { isCancelled, isMissingSetupError, setConfirmer, setSetupNode, setupApi, setupBase } from '../src/setup/api.ts';
import { fleetNow, resetFleet } from '../src/lib/fleet-state.ts';
import { pickSetupSpark, QseSetup } from '../src/setup/view.ts';

const FDIR = join(__dirname, '..', '..', 'contracts', 'fleet-v1');
// allowUnionTypes: one fleet schema says a field as a string or a list (engine-connect-key-body `from`)
const ajv = new Ajv2020({ allErrors: true, strict: true, allowUnionTypes: true });
const schema: Record<string, ReturnType<typeof ajv.compile>> = {};
// every schema first, then each one: a schema may $ref another (health-fix -> health-target)
for (const f of readdirSync(FDIR)) if (f.endsWith('.schema.json')) ajv.addSchema(JSON.parse(readFileSync(join(FDIR, f), 'utf8')), f);
for (const f of readdirSync(FDIR)) if (f.endsWith('.schema.json')) schema[f.replace('.schema.json', '')] = ajv.getSchema(f)!;
function valid<T>(name: string, data: unknown): T {
  if (!schema[name](data)) throw new Error(`${name}: ${ajv.errorsText(schema[name].errors, { separator: '\n' })}`);
  return data as T;
}

const T0 = Date.parse('2026-10-28T09:00:00Z') / 1000;
const dep = (o: Partial<FleetDeployment>): FleetDeployment => ({
  id: 'd',
  name: 'D',
  model: 'qwen3.8-27b',
  pack: 'exl3-4.0',
  type: 'single',
  members: ['a'],
  api_id: 'd',
  ctx: 32768,
  status: 'serving',
  status_text: 'serving',
  record: true,
  state: 'serving',
  managed: true,
  member_states: [{ node: 'a', alias: 'A', engine: 'e', backend: 'b', model: 'm', managed: true, state: 'serving', text: 'serving', routable: true }],
  job: null,
  ...o,
});

describe('a deployment card', () => {
  it('a record offers stop, move, edit and delete; stopped, start; a derived Single only Record', () => {
    expect(depActions(dep({})).map((a) => [a.id, a.why])).toEqual([
      ['stop', null],
      ['move', null],
      ['edit', null],
      ['delete', null],
    ]);
    expect(depActions(dep({ state: 'stopped', status: 'stopped', member_states: [] })).map((a) => a.id)).toEqual(['start', 'move', 'edit', 'delete']);
    expect(depActions(dep({ record: false })).map((a) => a.id)).toEqual(['record']);
    expect(managedWords(dep({ record: false })).label).toBe('derived');
    expect(managedWords(dep({ managed: false })).label).toBe('unmanaged');
    expect(managedWords(dep({})).text).toContain('TandemNode starts and stops');
  });
  it('VIS-273: a Split starts and stops as one and does not move; one without a plan does not start; a running job holds every action', () => {
    const bare = depActions(dep({ type: 'split', state: 'stopped', status: 'stopped', member_states: [] }));
    expect(bare.find((a) => a.id === 'start')!.why).toBe(SPLIT_NO_PLAN);
    expect(bare.find((a) => a.id === 'move')!.why).toBe(SPLIT_MOVE);
    const fleet = new MockFleet({ scenario: 'fleet4', now: T0 });
    const planned = (fleet.handle('GET', '/v1/fleet/deployments/dsv41', new URLSearchParams(), null, T0 * 1000).body as FleetDeployment);
    expect(depActions(planned).map((a) => [a.id, a.why])).toEqual([['start', null], ['move', SPLIT_MOVE], ['edit', null], ['delete', null]]);
    // half running: the record is stopped but a stage still runs, so Stop is offered beside Start
    const half = { ...planned, member_states: planned.member_states!.map((m, i) => (i ? { ...m, stage: { ...m.stage!, runs: true } } : m)) };
    expect(depActions(half).map((a) => a.id)).toEqual(['start', 'stop', 'move', 'edit', 'delete']);
    const busy = depActions(dep({ job: { id: 'j', action: 'move', state: 'running', started_at: T0, ended_at: null, text: '', error: null } }));
    expect(busy.every((a) => a.why === 'a job runs: wait for it')).toBe(true);
  });
  it('the scope: a Spark keeps its deployments, a deployment itself; the counts in words', () => {
    const deps = [dep({ id: 'x', members: ['a', 'b'], type: 'replicas' }), dep({ id: 'y', members: ['c'], status: 'stopped' }), dep({ id: 'z', members: ['b'], status: 'degraded' })];
    expect(scoped(deps, { kind: 'node', id: 'b' }).map((d) => d.id)).toEqual(['x', 'z']);
    expect(scoped(deps, { kind: 'deployment', id: 'y' }).map((d) => d.id)).toEqual(['y']);
    expect(scoped(deps, { kind: 'all' })).toHaveLength(3);
    const c = depCounts(deps);
    expect([c.total, c.serving, c.trouble, c.stopped, c.routable, c.members]).toEqual([3, 1, 1, 1, 3, 3]);
    expect(countWords(c)).toBe('3 deployments behind one API: 1 serving, 1 not all serving, 1 stopped.');
    expect(countWords(depCounts([]))).toBe('No deployment yet.');
  });
});

describe('Serve a model: the placement plan', () => {
  const node = (o: Partial<PlacementNode>): PlacementNode => ({
    node: 'a',
    alias: 'A',
    status: 'up',
    version: '0.15.0',
    transport: 'lan',
    fits: true,
    need_gib: 40,
    free_gib: 80,
    budget_gib: 106.6,
    total_gib: 50,
    serving: false,
    source: 'engine',
    reason: null,
    parts: [
      { id: 'os', label: 'OS', gib: 10 },
      { id: 'weights', label: 'Weights', gib: 20 },
      { id: 'kv', label: 'KV', gib: 8 },
      { id: 'engine', label: 'Engine', gib: 12 },
    ],
    ...o,
  });
  it('distinguishes an old engine, a missing profile and disabled features', () => {
    expect(capabilityWords(node({}))).toBe('');
    const caps = { generation: 'load-1', backend: 'cpu', pool: 'host',
      features: { vision: false, speculation: null, graphs: true } };
    expect(capabilityWords(node({ capabilities: { ...caps, generation: null } })))
      .toBe('Loaded profile capabilities unknown');
    const words = 'cpu · host · vision off · speculation unknown · graphs on';
    expect(capabilityWords(node({ capabilities: caps, reason: 'vision unavailable',
      capability_reason: 'vision unavailable' }))).toBe(words);
    expect(capabilityWords(node({ capabilities: caps, reason: 'insufficient memory',
      capability_reason: 'vision unavailable' }))).toBe(words + ' · vision unavailable');
  });

  it('an idle Spark: the OS and the new parts against its budget', () => {
    const b = placeBar(node({}))!;
    expect(b.segs.map((s) => [s.id, s.kind])).toEqual([
      ['os', 'base'],
      ['weights', 'new'],
      ['kv', 'new'],
      ['engine', 'new'],
    ]);
    expect(b.segs[1].f).toBeCloseTo(20 / 106.6, 4);
    expect(b.budgetAt).toBe(1);
    expect(b.over).toBe(false);
    expect(b.text).toBe('needs 40.0 GiB · 80.0 free · budget 106.6');
  });
  it('a Spark that serves something: what runs now beside the new parts; refused when it does not fit', () => {
    const b = placeBar(node({ serving: true, free_gib: 30, fits: false, reason: 'needs 40 GiB, A has 15 free' }))!;
    expect(b.segs[0]).toMatchObject({ id: 'now', kind: 'now', gib: 76.6 });
    expect(b.segs.some((s) => s.id === 'os')).toBe(false);
    expect(b.over).toBe(true);
    expect(b.budgetAt).toBeLessThan(1);
    expect(placeBar(node({ need_gib: null, parts: [], reason: 'A is off' }))).toBeNull();
  });
  it('the type offered, its members from the picks, and the body that creates it (fleet4 in the mock)', () => {
    const m = new MockFleet({ scenario: 'fleet4', now: T0 });
    const r = m.handle('POST', '/v1/fleet/placement', new URLSearchParams(), { model: 'qwen3.8-27b', pack: 'exl3-4.0', ctx: 32768, slots: 1 }, T0 * 1000);
    const p = valid<Placement>('placement', r.body);
    const t = pickType(p, null);
    expect(t).toBe(p.types.find((x) => x.allowed && x.type !== 'role')!.type);
    const split = p.types.find((x) => x.type === 'split')!;
    expect(split.built).toBe(true);
    // Desk and a rented Spark share no subnet: a Split picked over Desk and R-1 is refused in words
    const refused = valid<Placement>('placement', m.handle('POST', '/v1/fleet/placement', new URLSearchParams(), { model: 'qwen3.8-27b', pack: 'exl3-4.0', ctx: 32768, nodes: ['desk', 'r1'], split: true }, T0 * 1000).body);
    expect(refused.types.find((x) => x.type === 'split')!.reason).toMatch(/^no interface pair in one subnet between Desk and R-1/);
    const fit = p.nodes.filter((n) => n.fits).map((n) => n.node);
    expect(membersFor(p, 'single', [])).toEqual([fit[0]]);
    if (p.types.find((x) => x.type === 'replicas')!.allowed) expect(membersFor(p, 'replicas', [fit[1], fit[0]])).toEqual([fit[1], fit[0]]);
    const body = valid('deployment-new', newDeployment(p, 'single', [fit[0]], { name: ' Q ', api_id: 'q27' }));
    expect(body).toEqual({ model: 'qwen3.8-27b', pack: 'exl3-4.0', type: 'single', members: [fit[0]], ctx: 32768, name: 'Q', api_id: 'q27' });
    const fab = valid<Placement>('placement', m.handle('POST', '/v1/fleet/placement', new URLSearchParams(), { model: 'qwen3.8-27b', pack: 'exl3-4.0', ctx: 8192, nodes: ['r1', 'r2'], split: true }, T0 * 1000).body);
    const tp = fab.types.find((x) => x.type === 'split')!;
    expect(tp.allowed).toBe(true);
    // the body that records a Split carries the plan as the planner gave it, and no state: Serve starts it
    const sb = valid<{ state?: string; stages: unknown[]; split: unknown }>('deployment-new', newDeployment(fab, 'split', ['r1', 'r2']));
    expect(sb.state).toBeUndefined();
    expect(sb.stages).toEqual(tp.stages);
    expect(sb.split).toEqual(tp.split);
  });
});

describe('VIS-273: a Split on the Models pages', () => {
  const m = new MockFleet({ scenario: 'fleet4', now: T0 });
  const d = m.handle('GET', '/v1/fleet/deployments/dsv41', new URLSearchParams(), null, T0 * 1000).body as FleetDeployment;
  const plan = d.split!;
  it('a stage bar: its parts against its Spark’s budget, the budget marked, the words', () => {
    const b = stageBar(plan.front);
    expect(b.segs.map((s) => s.id)).toEqual(plan.front.parts.map((p) => p.id));
    expect(b.segs.find((s) => s.id === 'slot_margin')!.label).toBe('slot margin');
    expect(b.segs.reduce((a, s) => a + s.f, 0)).toBeCloseTo(plan.front.need_gib / plan.front.budget_gib, 2);
    expect([b.budgetAt, b.over]).toEqual([1, false]);
    expect(b.text).toBe(`needs ${plan.front.need_gib.toFixed(1)} of ${plan.front.budget_gib.toFixed(1)} GiB · ${plan.front.headroom_gib.toFixed(1)} headroom`);
    const over = stageBar({ ...plan.tail, need_gib: 120, budget_gib: 100, headroom_gib: -20, fits: false });
    expect([over.over, over.budgetAt, over.text]).toEqual([true, 100 / 120, 'needs 120.0 of 100.0 GiB · 20.0 short']);
  });
  it('the link in words: up with its epoch and transport, down with the reason, a fabric or a LAN pair', () => {
    expect(linkWords({ ...plan.link, state: 'up', epoch: 2, transport: 'tcp' })).toEqual({ tone: 'ok', text: 'link up · epoch 2 · tcp · fabric pair' });
    expect(linkWords({ ...plan.link, kind: 'lan', state: 'down', epoch: 2, reason: 'peer closed', transport: 'tcp' })).toEqual({ tone: 'err', text: 'link down (peer closed) · epoch 2 · tcp · LAN pair' });
    expect(linkWords(plan.link)).toEqual({ tone: 'muted', text: 'link not up yet · fabric pair' });
    expect(linkWords({ ...plan.link, kind: 'loopback', state: 'unknown' }).text).toBe('link not up yet · loopback, one machine');
  });
  it('the phases in plain words: what it is, and what to do or not to do', () => {
    expect(phaseWords('linked', 'R-1', 'R-2')).toBeNull();
    expect(phaseWords('stopped', 'R-1', 'R-2')).toBeNull();
    expect(phaseWords('starting-front', 'R-1', 'R-2')).toEqual({ tone: 'warn', title: 'Starting the front', text: 'The front stage loads on R-1. The tail on R-2 starts once it answers.' });
    expect(phaseWords('starting-tail', 'R-1', 'R-2')!.text).toBe('The front is up. The tail stage loads on R-2 and links to it.');
    const deg = phaseWords('degraded', 'R-1', 'R-2')!;
    expect([deg.tone, deg.title]).toEqual(['warn', 'Degraded']);
    expect(deg.text).toContain('503 with Retry-After');
    expect(deg.text).toContain('nothing to do');
    const half = phaseWords('partial', 'R-1', 'R-2')!;
    expect([half.tone, half.title]).toEqual(['err', 'Half running']);
    expect(half.text).toBe('Only one of the two stages runs, so nothing is served. Start brings the other one back; Stop ends the one that runs.');
    expect(phaseWords('stopping', 'R-1', 'R-2')!.text).toBe('The tail on R-2 stops first, then the front on R-1.');
    expect(phaseWords('down', 'R-1', 'R-2')!.tone).toBe('err');
  });
  it('computed or margin, the waiting stage, and the mode kept', () => {
    expect(['pack_headers', 'config', 'registry_whole_model', 'margin'].map(basisWord)).toEqual(['computed', 'computed', 'computed', 'margin']);
    expect([MEMBER_WORD.waiting, memberTone('waiting')]).toEqual(['waiting for the link', 'warn']);
    const store = new Map<string, string>();
    vi.stubGlobal('localStorage', { getItem: (k: string) => store.get(k) ?? null, setItem: (k: string, v: string) => void store.set(k, v) });
    expect(simpleMode()).toBe(true);
    setSimpleMode(false);
    expect([simpleMode(), store.get('tandem.models.simple')]).toEqual([false, '0']);
    setSimpleMode(true);
    expect(simpleMode()).toBe(true);
    vi.unstubAllGlobals();
  });
  it('the tiles count a running Split: the tail’s decode, both stages’ memory; a backend says not available', () => {
    const stage = (role: 'front' | 'tail', runs = true) => ({ role, layers: plan[role].layers, need_gib: plan[role].need_gib, budget_gib: plan[role].budget_gib, runs, link: 'up' as const, epoch: 1, reason: null });
    const ms = (runs: boolean) => [
      { node: 'r1', alias: 'R-1', engine: 'e', backend: null, model: 'm', managed: true, state: 'serving' as const, text: '', routable: false, stage: stage('front', runs) },
      { node: 'r2', alias: 'R-2', engine: 'e', backend: 'b2', model: 'm', managed: true, state: 'serving' as const, text: '', routable: runs, stage: stage('tail', runs) },
    ];
    const split = dep({ id: 'sp', type: 'split', members: ['r1', 'r2'], member_states: ms(true) });
    const nodes = [
      { id: 'r1', alias: 'R-1', status: 'up', class: 'spark' },
      { id: 'r2', alias: 'R-2', status: 'up', class: 'spark' },
      { id: 'backend.c', alias: 'Cloud', status: 'up', class: 'backend' },
    ];
    // what the controller answered while a Split served: no node rate, the stages not in the memory reading
    const zero = (node: string) => ({ node, weights: 0, kv: 0, cache: 0, usable: 121.6 });
    const t = tileFigures(nodes, [split], {}, { sp: { r1: 0, r2: 30 } }, [zero('r1'), zero('r2')]);
    expect([t.tps.r1, t.tps.r2, t.tps['backend.c']]).toEqual([null, 30, null]);
    expect([t.mem.r1, t.mem.r2, t.mem['backend.c']]).toEqual([plan.front.need_gib, plan.tail.need_gib, null]);
    expect([t.cap, t.planned, t.backends]).toEqual([243.2, true, ['Cloud']]);
    // a reading that covers the stage wins; a node rate wins when it is the larger
    const full = tileFigures(nodes.slice(0, 2), [split], { r2: 41 }, { sp: { r2: 30 } }, [{ ...zero('r1'), weights: 150 }, zero('r2')]);
    expect([full.tps.r2, full.mem.r1, full.mem.r2]).toEqual([41, 150, plan.tail.need_gib]);
    // a stopped Split counts what the nodes read, 0 included
    const off = tileFigures(nodes.slice(0, 2), [dep({ ...split, member_states: ms(false) })], {}, { sp: { r2: 30 } }, [zero('r1'), zero('r2')]);
    expect([off.tps.r2, off.mem.r1, off.mem.r2, off.planned]).toEqual([null, 0, 0, false]);
    // no reading and no stage: no figure, never 0
    expect(tileFigures(nodes.slice(0, 1), [], {}, {}, []).mem.r1).toBeNull();
  });
});

describe('the weights matrix', () => {
  const copy = (o: Partial<WeightsCopyJob>): WeightsCopyJob => ({
    id: 'c1', kind: 'weights', state: 'running', from: 'a', to: 'b', from_alias: 'A', to_alias: 'B', profile: 'p', via: 'relay', via_why: 'B is reached through an SSH tunnel', by: 'admin',
    started_at: T0, ended_at: null, bytes_total: 4 * 2 ** 30, bytes_done: 2 ** 30, files_total: 4, files_done: 1, rate_gbps: 2.4, content_id: { source: 'sha256:aa', expected: 'sha256:aa', copy: null }, verified: false, log: [], error: null, ...o,
  });
  const m: WeightsMatrix = {
    contract_version: '1.0',
    nodes: [],
    packs: [{ profile: 'p', model: 'm', same: true, nodes: [{ node: 'a', present: true, source: 'setup', dir: '/x', bytes: 4 * 2 ** 30, gib: 4, content_id: 'sha256:' + 'ab'.repeat(32), copy: null }, { node: 'b', present: false, source: 'store', dir: null, bytes: null, gib: null, content_id: null, copy: 'c1' }] }],
    copies: [copy({})],
  };
  it('each cell: in use, copying with its share, missing with where it may come from, off', () => {
    const pk = m.packs[0];
    expect(weightsCell(m, pk, 'a', [dep({ members: ['a'], pack: 'p' })]).kind).toBe('in-use');
    expect(weightsCell(m, pk, 'a', []).kind).toBe('present');
    const c = weightsCell(m, pk, 'b', []);
    expect([c.kind, c.pct]).toEqual(['copying', 0.25]);
    expect(weightsCell({ ...m, copies: [] }, { ...pk, nodes: [pk.nodes[0]] }, 'c', []).from).toEqual(['a']);
    expect(weightsCell({ ...m, copies: [] }, { ...pk, nodes: [pk.nodes[0]] }, 'c', [], { a: 'off' }).from).toEqual([]);
    expect(weightsCell(m, pk, 'c', [], { c: 'off' }).kind).toBe('off');
  });
  it('sizes, content ids and a copy in words', () => {
    expect(sizeWords(23.3 * 2 ** 30)).toBe('23.3 GiB');
    expect(sizeWords(4.5 * 2 ** 20)).toBe('5 MB');
    expect(sizeWords(null)).toBe('—');
    expect(shortId('sha256:' + 'ab'.repeat(32))).toBe('sha256:abababab…abab');
    expect(copyWords(copy({}))).toBe('copying 25 % · 1.0 GiB of 4.0 GiB · 2.4 Gb/s · relayed through the controller');
    expect(copyWords(copy({ state: 'done', verified: true, via: 'direct' }))).toBe('copied and verified by content id · direct, node to node');
    expect(copyWords(copy({ state: 'failed', error: { type: 'x', message: 'sha256 mismatch' } }))).toBe('failed: sha256 mismatch');
  });
  it('the mock fleet starts with a copy running R-1 → Desk through the controller', () => {
    const f = new MockFleet({ scenario: 'fleet4', now: T0 });
    const w = valid<WeightsMatrix>('weights', f.handle('GET', '/v1/fleet/weights', new URLSearchParams(), null, T0 * 1000).body);
    const run = w.copies.find((c) => c.state === 'running')!;
    expect([run.from, run.to, run.via]).toEqual(['r1', 'desk', 'relay']);
    const pack = w.packs.find((p) => p.profile === run.profile)!;
    expect(weightsCell(w, pack, 'desk', []).kind).toBe('copying');
  });
});

describe('the Setup Guide relay in the mock', () => {
  it('a write is known by its route, a dry run is a read; the confirm is bound to the choice', () => {
    expect(writeOf('POST', ['apply'], {})).toBe('apply');
    expect(writeOf('POST', ['apply'], { dry_run: true })).toBeNull();
    expect(writeOf('POST', ['jobs', 'j1', 'retry'], {})).toBe('retry');
    expect(writeOf('POST', ['estimate'], {})).toBeNull();
    expect(writeOf('GET', ['apply'], {})).toBeNull();
    expect(bound('apply', { selection: { model: 'm', profile: 'p' } })).toBe('m/p');
    expect(bound('apply', { model: 'm', profile: 'p' })).toBe('m/p');
    expect(bound('remove', { profiles: 'b,a' })).toBe(bound('remove', { profiles: ['a', 'b'] }));
    expect(bound('reset', { level: 2 })).toBe('2');
  });
  it('the plans say what a write does on that Spark, valid against fleet-v1', () => {
    const m = new MockFleet({ scenario: 'fleet4', now: T0 });
    const plan = (route: string, qs = '') => valid<SetupConfirm>('setup-confirm', m.handle('GET', `/v1/fleet/nodes/desk/setup-confirm/${route}`, new URLSearchParams(qs), null, T0 * 1000).body);
    const a = plan('apply', 'model=qwen3.8-27b&profile=exl3-6.0');
    expect(a.title).toBe('Apply the Setup Guide on Desk');
    expect(a.impact[0]).toBe("Desk's engine restarts serving qwen3.8-27b with exl3-6.0: what it serves is away while it loads, a minute or more");
    expect(a.impact).toContain('Qwen3.8-27B: new requests go to R-3, another member');
    expect(a.allowed && !!a.confirm).toBe(true);
    expect(plan('assistant/load').title).toBe('Wake Wren on Desk');
    // the Split over R-1 + R-2 is recorded and stopped: R-1 serves nothing to take away
    const r1 = valid<SetupConfirm>('setup-confirm', m.handle('GET', '/v1/fleet/nodes/r1/setup-confirm/apply', new URLSearchParams('model=m&profile=p'), null, T0 * 1000).body);
    expect(r1.impact).toContain('R-1 serves nothing through this gateway now');
    // a Single only Desk serves does not answer while Desk's engine restarts
    const wren = valid<SetupConfirm>('setup-confirm', m.handle('GET', '/v1/fleet/nodes/desk/setup-confirm/reset', new URLSearchParams('level=2'), null, T0 * 1000).body);
    expect(wren.impact).toContain("Wren does not answer until Desk's engine is back");
    expect(plan('remove').blocked).toBe('name the profiles to remove (?profiles=a,b)');
    expect(m.handle('GET', '/v1/fleet/nodes/desk/setup-confirm/estimate', new URLSearchParams(), null, T0 * 1000).status).toBe(404);
    const down = new MockFleet({ scenario: 'node-down', now: T0 });
    const off = valid<SetupConfirm>('setup-confirm', down.handle('GET', '/v1/fleet/nodes/r3/setup-confirm/reset', new URLSearchParams('level=2'), null, (T0 + 600) * 1000).body);
    if (!off.allowed) expect(off.blocked).toMatch(/^R-3 does not answer/);
  });

  const mw = createMockMiddleware({ live: false });
  function call(method: string, url: string, body?: unknown): Promise<{ status: number; body: unknown }> {
    return new Promise((resolve) => {
      const req = Object.assign(new EventEmitter(), { method, url, headers: { 'content-type': 'application/json' } as Record<string, string>, socket: { destroy() {} } });
      let status = 200;
      const res = {
        headersSent: false,
        statusCode: 200,
        setHeader: () => undefined,
        appendHeader: () => undefined,
        writeHead(s: number) {
          status = s;
          this.statusCode = s;
        },
        write: () => true,
        end: (s?: string) => resolve({ status, body: s ? JSON.parse(s) : null }),
      };
      mw(req as never, res as never, () => resolve({ status: 404, body: null }));
      queueMicrotask(() => {
        if (body !== undefined) req.emit('data', JSON.stringify(body));
        req.emit('end');
      });
    });
  }

  it('each Spark answers its own guide; a write without the confirm is 428, with it once', async () => {
    await call('POST', '/__mock/fleet', { scenario: 'fleet4', reset: true });
    const models = await call('GET', '/v1/fleet/nodes/r1/setup/models');
    expect(models.status).toBe(200);
    expect((models.body as { models: unknown[] }).models.length).toBeGreaterThan(0);
    const sel = { selection: { model: 'qwen3.8-27b', profile: 'exl3-6.0' } };
    expect((await call('POST', '/v1/fleet/nodes/r1/setup/apply', { ...sel, dry_run: true })).status).toBe(200);
    const no = await call('POST', '/v1/fleet/nodes/r1/setup/assistant/load', {});
    expect(no.status).toBe(428);
    valid('error', no.body);
    const p = (await call('GET', '/v1/fleet/nodes/r1/setup-confirm/assistant/load')).body as SetupConfirm;
    expect((await call('POST', `/v1/fleet/nodes/desk/setup/assistant/load?confirm=${p.confirm}`, {})).status).toBe(409);
    const p2 = (await call('GET', '/v1/fleet/nodes/r1/setup-confirm/assistant/load')).body as SetupConfirm;
    const ok = await call('POST', `/v1/fleet/nodes/r1/setup/assistant/load?confirm=${p2.confirm}`, {});
    expect([ok.status, (ok.body as { state: string }).state]).toEqual([200, 'loading']);
    expect((await call('POST', `/v1/fleet/nodes/r1/setup/assistant/load?confirm=${p2.confirm}`, {})).status).toBe(409);
    expect((await call('GET', '/v1/fleet/nodes/nope/setup/device')).status).toBe(404);
  });
});

describe('the Setup Guide of another Spark (setup/api.ts)', () => {
  const calls: { url: string; method: string }[] = [];
  const reply = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
  afterEach(() => {
    setSetupNode(null);
    setConfirmer(null);
    calls.length = 0;
    vi.unstubAllGlobals();
  });
  const plan = (allowed = true): SetupConfirm => ({ contract_version: '1.0', node: 'r 1', route: 'apply', title: 'Apply the Setup Guide on R-1', allowed, blocked: allowed ? null : 'R-1 does not answer', impact: [], keeps: [], confirm: allowed ? 'tok/1' : null, expires_at: null });
  function stub(allowed = true) {
    vi.stubGlobal('fetch', async (url: string, init: RequestInit = {}) => {
      calls.push({ url, method: init.method ?? 'GET' });
      if (url.includes('/setup-confirm/')) return reply(200, plan(allowed));
      return reply(202, { contract_version: '1.0', job: { id: 'j1' } });
    });
  }
  const sel = { model: 'qwen3.8-27b', profile: 'exl3-4.0' } as never;

  it("this server's own guide asks /v1/setup and sends a write at once", async () => {
    stub();
    expect(setupBase()).toBe('/v1/setup');
    await setupApi.apply({ selection: sel });
    expect(calls).toEqual([{ url: '/v1/setup/apply', method: 'POST' }]);
  });
  it("another Spark's goes through the relay; a write reads the plan, asks, then sends the confirm", async () => {
    stub();
    setSetupNode({ id: 'r 1', alias: 'R-1' });
    const asked: SetupConfirm[] = [];
    setConfirmer(async (p) => (asked.push(p), true));
    expect(setupBase()).toBe('/v1/fleet/nodes/r%201/setup');
    expect(setupApi.jobUrl('j 1')).toBe('/v1/fleet/nodes/r%201/setup/jobs/j%201');
    await setupApi.apply({ selection: sel });
    expect(calls.map((c) => c.url)).toEqual(['/v1/fleet/nodes/r%201/setup-confirm/apply?model=qwen3.8-27b&profile=exl3-4.0', '/v1/fleet/nodes/r%201/setup/apply?confirm=tok%2F1']);
    expect(asked[0].title).toBe('Apply the Setup Guide on R-1');
    calls.length = 0;
    await setupApi.assistant.unload();
    expect(calls.map((c) => c.url)).toEqual(['/v1/fleet/nodes/r%201/setup/assistant/unload']);
  });
  it('a no sends nothing (cancelled); a plan that may not run is refused in its words', async () => {
    stub();
    setSetupNode({ id: 'r 1', alias: 'R-1' });
    setConfirmer(async () => false);
    const e = await setupApi.remove(['exl3-4.0']).catch((x) => x);
    expect(isCancelled(e)).toBe(true);
    expect(calls.map((c) => c.url)).toEqual(['/v1/fleet/nodes/r%201/setup-confirm/remove?profiles=exl3-4.0']);
    stub(false);
    setConfirmer(async () => false);
    const b = await setupApi.reset({ level: 2, confirm: true } as never).catch((x) => x);
    expect([b.type, b.status, b.message]).toEqual(['blocked', 409, 'R-1 does not answer']);
  });
  it('treats the controller’s unmapped direct setup route as a missing local guide', () => {
    expect(isMissingSetupError(new ApiError('/v1/setup/models', 404, 'missing'))).toBe(true);
    expect(isMissingSetupError(new ApiError('/v1/setup/models', 403, 'no permission', 'forbidden',
      { error: { code: 'unmapped_route' } }))).toBe(true);
    expect(isMissingSetupError(new ApiError('/v1/setup/models', 403, 'denied', 'forbidden',
      { error: { code: 'permission_denied' } }))).toBe(false);
    expect(isMissingSetupError(new Error('offline'))).toBe(false);
  });
});

describe('cold-load Setup Guide fleet redirect (setup/view.ts)', () => {
  const reply = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
  const unmapped = () => reply(403, { error: { code: 'unmapped_route', message: 'unmapped_route' } });
  const spark = (id: string, status: 'up' | 'off', state: 'local' | 'paired' = 'paired') => ({
    id,
    alias: id.toUpperCase(),
    class: 'spark' as const,
    status,
    pairing: { state },
  });
  const backend = (id: string) => ({ id, alias: id, class: 'backend' as const, status: 'up' as const, pairing: { state: 'paired' as const } });

  afterEach(() => {
    resetFleet();
    setSetupNode(null);
    setConfirmer(null);
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  type SetupViewHarness = {
    path: string[];
    node: string | null;
    fleet: unknown;
    list: { state: string; endpoint?: string; message?: string };
    model: { state: string; endpoint?: string; message?: string } | null;
    wiz: unknown;
    storageProblem: unknown;
    offFleet: (() => void) | null;
    devPoll: { stop: () => void } | null;
    estTimer: null;
    planTimer: null;
    estCtrl: null;
    planCtrl: null;
    commCtrl: null;
    loadingModel: string | null;
    listSeq: number;
    listFlight: Promise<void> | null;
    modelSeq: number;
    awaitingFleetRedirect: boolean;
    missingSetupFallback: { endpoint: string; message: string } | null;
    redirected: boolean;
    onReset: () => void;
    onUnauthorized: () => void;
    onSignedIn: () => void;
    connectedCallback: () => void;
    disconnectedCallback: () => void;
    loadList: () => Promise<void>;
    loadModel: (id: string) => Promise<void>;
  };

  function setupHarness(hash: string, path: string[]) {
    resetFleet();
    const replace = vi.fn();
    vi.stubGlobal('location', { hash, replace });
    vi.stubGlobal('window', {
      addEventListener() {},
      removeEventListener() {},
      dispatchEvent() { return true; },
    });
    vi.stubGlobal('document', {
      visibilityState: 'visible',
      addEventListener() {},
      removeEventListener() {},
    });
    const el = Object.create(QseSetup.prototype) as SetupViewHarness;
    for (const [k, v] of Object.entries({
      path,
      node: null,
      fleet: null,
      list: { state: 'loading' },
      model: null,
      wiz: { step: 'models', model: null, selection: null, visited: ['models'], chat: [], job: null, job_model: null, notice: null },
      storageProblem: null,
      offFleet: null,
      devPoll: null,
      estTimer: null,
      planTimer: null,
      estCtrl: null,
      planCtrl: null,
      commCtrl: null,
      loadingModel: null,
      listSeq: 0,
      listFlight: null,
      modelSeq: 0,
      awaitingFleetRedirect: false,
      missingSetupFallback: null,
      redirected: false,
      blocked: null,
      guideStarted: false,
      onReset: () => {},
      onUnauthorized: () => {},
      onSignedIn: () => {},
    })) Object.defineProperty(el, k, { value: v, writable: true });
    return { el, replace };
  }

  it('prefers an online local Spark, then the first online Spark, ignoring backends and offline Sparks', () => {
    expect(pickSetupSpark(null)).toBeNull();
    expect(pickSetupSpark({ nodes: [backend('b1'), spark('r1', 'up', 'paired'), spark('desk', 'up', 'local')], deployments: [], alerts: [], tps: {}, gateway: true } as never)?.id).toBe('desk');
    expect(pickSetupSpark({ nodes: [backend('b1'), spark('desk', 'off', 'local'), spark('r1', 'up', 'paired')], deployments: [], alerts: [], tps: {}, gateway: true } as never)?.id).toBe('r1');
    expect(pickSetupSpark({ nodes: [backend('b1'), spark('desk', 'off', 'local'), spark('r1', 'off', 'paired')], deployments: [], alerts: [], tps: {}, gateway: true } as never)).toBeNull();
  });

  it('keeps a deep link pending while fleetNow() is null and redirects on the first FleetState', async () => {
    let releaseFleet!: () => void;
    const fleetGate = new Promise<void>((r) => { releaseFleet = r; });
    vi.stubGlobal('fetch', async (url: string) => {
      if (url.startsWith('/v1/setup/')) return unmapped();
      if (url === '/v1/fleet/nodes') {
        await fleetGate;
        return reply(200, { nodes: [spark('r1', 'up', 'paired'), spark('desk', 'up', 'local')], backends: [backend('cloud')] });
      }
      if (url === '/v1/fleet/deployments') return reply(200, { deployments: [] });
      if (url === '/v1/fleet/alerts') return reply(200, { alerts: [] });
      if (url === '/v1/fleet/metrics?source=all&metric=tps&range=5m') return reply(200, { series: [] });
      return reply(200, {});
    });

    const { el, replace } = setupHarness('#/models/serve/qwen3.8-27b/weights', ['qwen3.8-27b', 'weights']);
    expect(fleetNow()).toBeNull();
    el.connectedCallback();
    const modelFlight = el.loadModel('qwen3.8-27b');
    await Promise.all([el.listFlight, modelFlight]);

    // Still waiting for the first FleetState: neither tiles nor deep-link model shows raw unmapped_route.
    expect(el.list.state).toBe('loading');
    expect(el.model?.state).toBe('loading');
    expect(replace).not.toHaveBeenCalled();

    releaseFleet();
    await vi.waitFor(() => expect(replace).toHaveBeenCalledTimes(1));
    expect(replace).toHaveBeenCalledWith('#/models/serve/qwen3.8-27b/weights?node=desk');
    el.disconnectedCallback();
    expect(el.offFleet).toBeNull();
  });

  it('redirects a root bookmark to the first online Spark when no local Spark is online', async () => {
    let releaseFleet!: () => void;
    const fleetGate = new Promise<void>((r) => { releaseFleet = r; });
    vi.stubGlobal('fetch', async (url: string) => {
      if (url.startsWith('/v1/setup/')) return unmapped();
      if (url === '/v1/fleet/nodes') {
        await fleetGate;
        return reply(200, { nodes: [spark('desk', 'off', 'local'), spark('r1', 'up', 'paired')], backends: [] });
      }
      if (url === '/v1/fleet/deployments') return reply(200, { deployments: [] });
      if (url === '/v1/fleet/alerts') return reply(200, { alerts: [] });
      if (url === '/v1/fleet/metrics?source=all&metric=tps&range=5m') return reply(200, { series: [] });
      return reply(200, {});
    });

    const { el, replace } = setupHarness('#/models/serve', []);
    el.connectedCallback();
    await el.listFlight;
    expect(el.list.state).toBe('loading');
    expect(replace).not.toHaveBeenCalled();

    releaseFleet();
    await vi.waitFor(() => expect(replace).toHaveBeenCalledTimes(1));
    expect(replace).toHaveBeenCalledWith('#/models/serve?node=r1');
    el.disconnectedCallback();
  });

  it('shows clear no-online-Spark copy instead of raw unmapped_route when FleetState has zero online Sparks', async () => {
    let releaseFleet!: () => void;
    const fleetGate = new Promise<void>((r) => { releaseFleet = r; });
    vi.stubGlobal('fetch', async (url: string) => {
      if (url.startsWith('/v1/setup/')) return unmapped();
      if (url === '/v1/fleet/nodes') {
        await fleetGate;
        return reply(200, { nodes: [spark('desk', 'off', 'local'), spark('r1', 'off', 'paired')], backends: [backend('cloud')] });
      }
      if (url === '/v1/fleet/deployments') return reply(200, { deployments: [] });
      if (url === '/v1/fleet/alerts') return reply(200, { alerts: [] });
      if (url === '/v1/fleet/metrics?source=all&metric=tps&range=5m') return reply(200, { series: [] });
      return reply(200, {});
    });

    const { el, replace } = setupHarness('#/models/serve/qwen3.8-27b/weights', ['qwen3.8-27b', 'weights']);
    el.connectedCallback();
    const modelFlight = el.loadModel('qwen3.8-27b');
    await Promise.all([el.listFlight, modelFlight]);
    expect(el.list.state).toBe('loading');
    expect(el.model?.state).toBe('loading');

    releaseFleet();
    await vi.waitFor(() => expect(el.list.state).toBe('error'));
    expect(replace).not.toHaveBeenCalled();
    expect(el.list.message).toBe('No Spark is online to provide the Setup Guide.');
    expect(el.model?.state).toBe('error');
    expect(el.model?.message).toBe('No Spark is online to provide the Setup Guide.');

    // Subsequent retry while FleetState is already known also shows the clear copy (never unmapped_route).
    await el.loadList();
    expect(el.list.state).toBe('error');
    expect(el.list.message).toBe('No Spark is online to provide the Setup Guide.');
    el.disconnectedCallback();
  });

  it('falls back cleanly instead of hanging if the server has no fleet API', async () => {
    vi.stubGlobal('fetch', async (url: string) => {
      if (url.startsWith('/v1/setup/')) return reply(404, { error: { message: 'missing setup' } });
      if (url.startsWith('/v1/fleet/')) return reply(404, { error: { message: 'no fleet' } });
      return reply(200, {});
    });

    const { el, replace } = setupHarness('#/models/serve', []);
    el.connectedCallback();
    await vi.waitFor(() => expect(el.list.state).toBe('error'));
    expect(replace).not.toHaveBeenCalled();
    el.disconnectedCallback();
  });
});
