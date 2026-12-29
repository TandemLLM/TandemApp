// The mock engine: a Connect middleware for Vite dev/preview (`npm run dev:mock`,
// `npm run preview:mock`) answering every contract endpoint from the seeded year, a live SSE log,
// moving /metrics, a streaming /v1/chat/completions (mock/chat.ts) with the finish chunk, and the failure
// switches. Never part of dist/ (dynamic import in vite.config.ts; tests/build.test.ts checks).
//
// Failure switches: open the app as /dashboard/?mock=<mode> (the middleware sets a cookie), or
// POST /__mock/mode {"mode": "..."}. Modes: ok | 401 | expire | 500 | empty | slow | offline |
// drop[:seconds] | busy | nospec. AU1 (2026-10-06): the mock is a server with NO admin password, as
// the default install: every route is open and the session check answers `login: false,
// password_set: false`. The same POST with {"password": true} (every POST sets it again) makes it a
// server with a password set and the login on: the data and the conductor's writes then need the
// bearer token or a session, and a 401 is what the page shows its banner for. 401 and expire answer
// 401 in either state.
//
// The fleet API (/v1/fleet/*, TandemApp's controller, mock/fleet.ts) answers under the same rule.
// {"fleetPassword": true} instead is the controller as it runs beside an engine without the
// dashboard login (VIS-248): its reads and layouts open, its other writes (ack, rule edits, node
// changes, pairing) only with the token or a session from /v1/fleet/session.
// Its scenario: `?fleet=<scenario>` on the page URL (a cookie), else POST /__mock/fleet {"scenario"},
// else TANDEM_MOCK_FLEET, else fleet4. What macOS answers the controller's first discovery browse
// (SRV-727): `?lan=deny` (or `allow`) on the page URL (a cookie), else POST /__mock/fleet {"lan"},
// else allow. Discovery, its GET included, wants the token or a session like the other writes.
// Adding an engine host (/v1/fleet/engines/*, mock/enginehosts.ts, VIS-278) follows the same `lan`
// answer; POST /__mock/fleet {"engineFail": "<route>:<code>"} makes one of its routes answer that
// code until {"engineFail": "<route>:"} clears it, and {"engineJob": "fail"} stops the next model
// install in its download.
// The settings interface (/v1/settings/*, mock/settings.ts, VIS-280) lives with the fleet's scenario:
// POST /__mock/settings {restart, busy_s, fail, busy, move, hooks, trust, unreachable, wheel} sets what no
// click produces (a restart that fails or times out, a refusal of one route, a stale plan, the hooks
// registry plugged in, no wheel for the chat extension); while one of its restarts drains the engine host, the gateway answers 503
// with Retry-After.
// The plugins (/v1/fleet/plugins, mock/plugins.ts, VIS-284) are the registry the settings' plugins scope
// shows: POST /__mock/plugins {fail, trust, sandbox, crash, tamper, unref, panel, seed} sets what no click
// produces; a running plugin's panel is served at /plugin-panels/<id>/<panel>/ under its sandbox policy.
// The hooks and the decision providers (/v1/fleet/hooks, /v1/fleet/decision-providers, mock/hooks.ts,
// VIS-282) are the same registry the settings' hooks scope shows: POST /__mock/hooks {fail, trust, race,
// behave, provider, requests, asks, replay} makes a route refuse, takes pairing's rights away, lets a
// hook change on another screen, sets how a receiver answers and sends made-up traffic through.
// The health page (/v1/fleet/health, mock/health.ts, SRV-835): `?health=<scenario>` on the page URL, or
// POST /__mock/health {scenario, reset, ref, fail, controller, host}, picks what its checks find (mixed, ok,
// first, all, silent, external), names the release an upgrade goes to, makes a fix refuse and changes one
// condition of the controller or of an engine host. A fix needs the rights of its action: a check again and
// the guides a read's, the others the token or a session once a password is set.
// The controller's accounts (/v1/auth/*, mock/auth.ts, SRV-875): `?auth=<who>` on the page URL makes
// the mock a controller with accounts (/health then sends X-Tandem-Auth: accounts) and signs this
// browser in as one of its seeded accounts (kim the owner, sam an admin, ola an operator, vic a
// viewer); `?auth=out` is nobody signed in, `?auth=local` local mode (no password set yet) and
// `?auth=off` the mock without accounts again. Signed out, every /v1 route but the sign-in answers
// 401. POST /__mock/auth {revoke: true} ends every session (a page signed out in the middle);
// {viewers: "on"} sets api.tokens.viewers_may_create.
// The data plane (SRV-733): `?gateway=on` on the page URL (a cookie) answers /v1/models as
// TandemApp's controller does (`X-Tandem-Gateway`): the page's /v1 reaches the controller.

import type { IncomingMessage, ServerResponse } from 'node:http';
import { randomBytes } from 'node:crypto';
import type { BackendStatus, LogLevel, LogLine, ServerSystem } from '../src/api/types.ts';
import { createChatHandler } from './chat.ts';
import { mockHosts } from './hosts.ts';
import { dayKey } from '../src/lib/time.ts';
import { generateYear, makeRow, rng, type LedgerRow, ENGINE_VERSION, CODE_SHA } from './generate.ts';
import { groupSums, requests as aggRequests, summary as aggSummary, usage as aggUsage } from './aggregate.ts';
import { LogRing } from './logs.ts';
import { exportText } from './log-export.ts';
import { exportName } from '../src/lib/log-export.ts';
import { applyRow, initialState, renderMetrics, type LiveEngineState } from './metrics.ts';
import { engineFamilies } from './engines.ts';
import { MockLive, type MockLiveRequest } from './live.ts';
import { MockParallel } from './parallel.ts';
import { MockConductor } from './conductor.ts';
import { MockBackends } from './backends.ts';
import { longSession } from './memory.ts';
import { MockSetup } from './setup.ts';
import { isFleetScenario, MockFleet, type FleetScenario } from './fleet.ts';
import { PANEL_CSP } from './plugins.ts';
import { FAIL_ROUTES, type FailRoute } from './enginehosts.ts';
import { isHealthScenario, rightsOf } from './health.ts';

type Next = (err?: unknown) => void;
/** SRV-873: the token a ledger row came with (a controller with accounts) */
type TokenOf = (r: LedgerRow) => { id: string; label: string; owner: string | null } | null;
type Middleware = (req: IncomingMessage, res: ServerResponse, next: Next) => void;

const TZ_DEFAULT = 'Europe/Berlin';
const TOKEN = process.env.QSE_MOCK_TOKEN ?? 'mock';
const METRICS_TOKEN = process.env.QSE_MOCK_METRICS_TOKEN ?? 'mock-metrics';

export interface MockOptions {
  seed?: number;
  /** disable the live simulator (tests that want a still engine) */
  live?: boolean;
  tz?: string;
  /** fixed clock instant (ms since epoch) for deterministic tests */
  now?: number;
  /** number of ledger days to synthesize (default 400) */
  days?: number;
}

interface Session {
  expires: number;
}

export function createMockMiddleware(opts: MockOptions = {}): Middleware {
  const tz = opts.tz ?? TZ_DEFAULT;
  const seed = opts.seed ?? 42;
  const now0 = opts.now ?? Date.now();
  const full = generateYear({ seed, tz, now: now0, ...(opts.days !== undefined ? { days: opts.days } : {}) });
  const emptyLedger = generateYear({ seed: seed + 1, tz, now: now0, days: 3 });
  const liveRng = rng(seed + 7);

  let mode = 'ok';
  /** AU1: an admin password is set on this mock server (the login on with it) */
  let password = false;
  let fleetPassword = false;
  /** 6.3b: the admin password set in App settings (beside the token); `notHere`: the page is not on
   *  the controller's machine (the first password is set from there only) */
  let appPassword: string | null = null;
  let appPasswordAt: number | null = null;
  let notHere = false;
  const ctlPassword = () => fleetPassword || appPassword !== null;
  let dropEveryMs = 30_000;
  const sessions = new Map<string, Session>();
  const startedAt = now0 - 6 * 3600 * 1000 - 1677 * 1000;
  const state: LiveEngineState = initialState(full.rows, startedAt);
  const logs = new LogRing(10_000);
  logs.seed(full.rows, rng(seed + 3));
  // the live registry the /v1/dashboard/live endpoint reads; the simulator and the chat feed it
  // the parallel view (every request on every backend): its own simulator, advanced by the polls
  const parallel = new MockParallel(seed + 13);
  const live = new MockLive(rng(seed + 11), full.rows.filter((r) => r.ts_ms >= startedAt && r.finish_reason !== 'refused').length);
  let draining = false;
  const cond = new MockConductor(seed + 23);
  const memHistory: number[] = [];
  void memHistory;

  const rowsFor = () => (mode === 'empty' ? emptyLedger : full);

  // ---- the live simulator: a request every ~10-25 s, flavour lines in between --------------
  let inflight: { row: LedgerRow; startedAt: number; streamed: number; done: number; live: MockLiveRequest } | null = null;
  let simulate = opts.live !== false; // `POST /__mock/live {simulator: false}` stops new simulated requests (the scenario tests)
  const tick = () => {
    const now = Date.now();
    if (inflight) {
      const el = now - inflight.startedAt;
      const total = Math.min(inflight.row.total_ms ?? 1000, 20_000);
      const ttft = Math.min(inflight.row.ttft_ms ?? 300, total * 0.3);
      const frac = Math.min(1, Math.max(0, el - ttft) / Math.max(1, total - ttft));
      const target = Math.floor((inflight.row.completion_tokens ?? 0) * frac);
      state.generationTokens += target - inflight.streamed;
      inflight.streamed = target;
      if (el >= ttft && inflight.live.firstAt == null) live.first(inflight.live, inflight.startedAt + ttft);
      if (inflight.live.firstAt != null && target > inflight.live.tokens) live.token(inflight.live, target - inflight.live.tokens);
      if (frac >= 1) {
        state.running = 0;
        state.generationTokens -= inflight.streamed;
        const row = inflight.row;
        row.ts_ms = now;
        row.id = full.rows.length ? full.rows[full.rows.length - 1].id + 1 : 1;
        full.rows.push(row);
        applyRow(state, row);
        logs.pushRequest(row);
        live.finish(inflight.live, row.finish_reason, row.status, now);
        inflight = null;
      }
    } else if (simulate && liveRng() < 1 / 14) {
      const row = makeRow(liveRng, now);
      if (row.finish_reason === 'refused') {
        row.ts_ms = now;
        row.id = full.rows[full.rows.length - 1].id + 1;
        full.rows.push(row);
        applyRow(state, row);
        logs.pushRequest(row);
        const lr = live.begin(row, now);
        live.finish(lr, 'refused', row.status, now);
      } else {
        const lr = live.begin(row, now);
        live.lock(lr, now + (row.queue_ms ?? 0));
        inflight = { row, startedAt: now, streamed: 0, done: 0, live: lr };
        state.running = 1;
        logs.push('debug', 'http', `127.0.0.1 - "POST /v1/${row.endpoint === 'chat' ? 'chat/completions' : 'completions'} HTTP/1.1" 200`, null);
        if (row.cache_source && row.cache_source !== 'none') {
          logs.push('info', 'cache', `[cache] ${row.cache_source} hit reused=${row.cached_tokens} forwarded=${(row.prompt_tokens ?? 0) - (row.cached_tokens ?? 0)}`, row.request_id);
        }
      }
    }
    if (liveRng() < 0.45) logs.flavour(liveRng);
    live.tick(now);
    // memory drift: allocated breathes with requests, reserved only climbs (fragmentation)
    state.gpuAllocated = 61.2e9 + (inflight ? 1.6e9 : 0) + (liveRng() - 0.5) * 2e8;
    state.gpuReserved = Math.max(state.gpuReserved, state.gpuAllocated + 2.4e9);
    state.unifiedFree = 42.1e9 - (state.gpuReserved - 63.9e9) + (liveRng() - 0.5) * 3e8;
    state.rss = 4.4e9 + (liveRng() - 0.5) * 5e7;
  };
  if (opts.live !== false) {
    const t = setInterval(tick, 1000);
    if (typeof t === 'object' && 'unref' in t) t.unref();
  }

  // ---- helpers ----------------------------------------------------------------------------
  const json = (res: ServerResponse, code: number, body: unknown, headers: Record<string, string> = {}) => {
    const s = JSON.stringify(body);
    res.writeHead(code, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store', ...headers });
    res.end(s);
  };
  const error = (res: ServerResponse, code: number, type: string, message: string, headers: Record<string, string> = {}) =>
    json(res, code, { error: { type, message } }, headers);

  const cookies = (req: IncomingMessage): Record<string, string> => {
    const out: Record<string, string> = {};
    for (const part of (req.headers.cookie ?? '').split(';')) {
      const i = part.indexOf('=');
      if (i > 0) out[part.slice(0, i).trim()] = decodeURIComponent(part.slice(i + 1).trim());
    }
    return out;
  };

  const authed = (req: IncomingMessage): boolean => {
    const auth = req.headers.authorization ?? '';
    if (auth === `Bearer ${TOKEN}`) return true;
    const c = cookies(req).qse_dash;
    if (!c) return false;
    const s = sessions.get(c);
    if (!s) return false;
    if (s.expires < Date.now()) {
      sessions.delete(c);
      return false;
    }
    return true;
  };

  const readBody = (req: IncomingMessage): Promise<string> =>
    new Promise((resolve) => {
      let data = '';
      req.on('data', (c) => (data += c));
      req.on('end', () => resolve(data));
    });

  /** a body as it came: a wheel's bytes are no text */
  const readBytes = (req: IncomingMessage): Promise<Buffer> =>
    new Promise((resolve) => {
      const parts: Buffer[] = [];
      req.on('data', (c: Buffer) => parts.push(c));
      req.on('end', () => resolve(Buffer.concat(parts)));
    });

  const delay = (ms: number) => new Promise((r) => setTimeout(r, ms));

  const liveStatus = (): ServerSystem['engine']['status'] => (draining ? 'draining' : state.waiting > 0 || state.running > 0 ? 'busy' : 'ok');

  const sysSnapshot = (): ServerSystem => {
    const now = Date.now();
    const rows = rowsFor().rows;
    return {
      contract_version: '1.0',
      generated_at: new Date(now).toISOString().replace(/\.\d{3}Z$/, 'Z'),
      engine: {
        version: ENGINE_VERSION,
        git_sha: CODE_SHA,
        code_sha256: '4c1f0e9a7b2d5e8f3a6c9d0b1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e0f',
        started_at: new Date(startedAt).toISOString().replace(/\.\d{3}Z$/, 'Z'),
        uptime_s: Math.round((now - startedAt) / 100) / 10,
        pid: 123456,
        model: 'TandemLLM',
        base_model: 'qwen38-spark-engine',
        max_len: 262144,
        drafter: 'LengthRouter',
        tree: true,
        reasoning_format: 'tags',
        reasoning_effort: 'medium',
        status: liveStatus(),
      },
      flags: {
        args: {
          model: '~/qwen3.8-27b',
          served_model: 'qwen38-spark-engine',
          host: '0.0.0.0',
          port: 8000,
          max_len: 262144,
          default_max_tokens: 32768,
          reasoning_format: 'tags',
          reasoning_effort: 'medium',
          rep_penalty: 1.0,
          presence_penalty: 0.0,
          frequency_penalty: 0.0,
          temperature: 0.0,
          top_p: 1.0,
          top_k: 0,
          no_repeat_ngram: 0,
          pattern_stop: '',
          cache_budget_gb: 8.0,
          session_cache: true,
          prefix_cache: true,
          prefix_chunk: 512,
          response_cache: true,
          request_timeout: 3600.0,
          max_queue: 8,
          queue_timeout: 240.0,
          usage_ledger: '~/.qwen38-spark-engine/usage/ledger.sqlite3',
          usage_retention_days: 400,
          trust_loopback: true,
          verbose: false,
        },
        env: {
          QWEN38_DEEP: '32',
          QWEN38_DEEP_AFTER: '2',
          QWEN38_TREE_NODES: '24',
          QWEN38_TREE_NODES_NARROW: '16',
          QWEN38_TREE_WIDE_AFTER: '32',
          QWEN38_VERIFY_ROWS: '32',
          QWEN38_DF2_TREE_MODE: 'nodes',
          QWEN38_TREE_ALIAS_STATE: '0',
          QWEN38_DRAFT_TEMP: '0.3',
          QWEN38_GDNV_ONE_WARP: '1',
          QWEN38_FUSED_GDNPREFILL: '1',
          QWEN38_DECODE_ATTN: '1',
          QWEN38_DRAFT_NVFP4: '1',
          QWEN38_NVFP4_PREFILL_V2: '1',
          QWEN38_NVFP4_SKINNY: '1',
          QWEN38_SKINNY_TILES: '~/qwen38-spark-engine/ops/skinny-tiles.json',
          QWEN38_SKINNY_TILES_WIDE: '1',
          QWEN38_FUSED_COMMIT: '1',
          QWEN38_FUSED_GDNVERIFY: '1',
          QWEN38_DRAFT_FC_NVFP4: '1',
          QWEN38_FUSED_ADDNORM: '1',
          QWEN38_TREE_HOST_DEPTH: '1',
          QSE_USAGE_LEDGER: '~/.qwen38-spark-engine/usage/ledger.sqlite3',
          QSE_ADMIN_TOKEN: '<redacted>',
          QSE_METRICS_TOKEN: '<redacted>',
        },
      },
      memory: {
        gpu_allocated_bytes: Math.round(state.gpuAllocated),
        gpu_reserved_bytes: Math.round(state.gpuReserved),
        gpu_max_allocated_bytes: Math.round(Math.max(state.gpuAllocated, 64.1e9)),
        unified_total_bytes: 128_000_000_000,
        unified_available_bytes: Math.round(state.unifiedFree),
        process_rss_bytes: Math.round(state.rss),
      },
      gpu:
        mode === 'nogpu'
          ? { name: null, temperature_c: null, power_w: null, sm_clock_mhz: null, utilization: null, source: null, sampled_at: null }
          : {
              name: 'NVIDIA GB10',
              temperature_c: Math.round((inflight ? 58 : 41) + (liveRng() - 0.5) * 3),
              power_w: Math.round(((inflight ? 96 : 27.4) + (liveRng() - 0.5) * 4) * 10) / 10,
              sm_clock_mhz: inflight ? 2405 : 1980,
              utilization: inflight ? Math.round((0.86 + liveRng() * 0.1) * 100) / 100 : 0.0,
              source: 'nvidia-smi',
              sampled_at: new Date(now - 1200).toISOString().replace(/\.\d{3}Z$/, 'Z'),
            },
      caches: {
        model: 'qwen38-spark-engine',
        session_cache: true,
        prefix_cache: true,
        prefix_chunk: 512,
        last_prefill: { reused: 1536, forwarded: 423, source: 'prefix' },
        state_store: {
          entries: state.cacheEntries,
          bytes: Math.round(state.cacheBytes),
          budget: 8_000_000_000,
          puts: state.cacheHits['state,session'] + state.cacheHits['state,prefix'] + state.cacheMisses.state,
          hits: state.cacheHits['state,session'] + state.cacheHits['state,prefix'],
          misses: state.cacheMisses.state,
          evictions: state.cacheEvictions,
          rejected_collisions: 0,
          declined_big: 2,
          declined_short: 11,
          boundaries: [512, 1024, 2048, 4096, 8192],
          chunk: 512,
        },
        response_cache: {
          entries: 40,
          bytes: 1_200_000,
          budget: 64_000_000,
          ttl_s: 3600,
          hits: state.cacheHits.response,
          misses: state.cacheMisses.response,
          expired: 3,
          evictions: 0,
          puts: 771,
        },
        suffix_store: { path: '~/.qwen38-spark-engine/suffix.bin', tokens: 1_284_211, pending: 0, max_tokens: 4_000_000, indexed: true },
        snapshot_cost: { recurrent_bytes: 150_000_000, conv_bytes: 8_400_000, kv_bytes_per_token: 65536 },
      },
      queue: { running: state.running, waiting: mode === 'busy' ? 7 : state.waiting, max_queue: 8, queue_timeout_s: 240, request_timeout_s: 3600 },
      inflight: {
        served: Object.values(state.requestsByFinish).reduce((a, b) => a + b, 0),
        refused: Object.values(state.refusedByReason).reduce((a, b) => a + b, 0),
        errors: state.requestsByFinish.error ?? 0,
        timeouts: state.requestsByFinish.timeout ?? 0,
        abandoned: state.requestsByFinish.abandoned ?? 0,
      },
      ledger: {
        enabled: true,
        rows: rows.length,
        bytes: rows.length * 300 + 32768,
        oldest: rows.length ? new Date(rows[0].ts_ms).toISOString().replace(/\.\d{3}Z$/, 'Z') : null,
        queue: 0,
        dropped: mode === 'busy' ? 3 : 0,
      },
      disk: { state_dir_free_bytes: mode === 'busy' ? 15_000_000_000 : 119_185_342_464 },
      ...(mode === 'nogpu' ? {} : { hosts: mockHosts(now, inflight != null, !backends.off, liveRng) }),
      // VIS-54: an engine without --backends says `off`, so the Backends view never asks /v1/config
      proxy: backends.off || backends.systemOff ? { mode: 'off' as const, backends: [] } : { mode: 'embedded' as const, backends: backends.status() as unknown as BackendStatus[] },
    };
  };

  // ---- SSE log stream ----------------------------------------------------------------------
  let subscribers = 0;
  const streamLogs = (req: IncomingMessage, res: ServerResponse, q: URLSearchParams) => {
    if (subscribers >= 4) return error(res, 429, 'too_many', 'at most 4 log subscribers');
    const level = (q.get('level') as LogLevel) || 'info';
    const grep = q.get('grep');
    const headerId = req.headers['last-event-id'];
    const since = headerId ? Number(headerId) : q.get('since') ? Number(q.get('since')) : null;
    const backlogN = q.get('backlog') ? Number(q.get('backlog')) : 500;
    res.writeHead(200, {
      'Content-Type': 'text/event-stream',
      'Cache-Control': 'no-cache, no-transform',
      Connection: 'keep-alive',
      'X-Accel-Buffering': 'no',
    });
    subscribers++;
    state.logSubscribers = subscribers;
    const send = (l: LogLine) => {
      res.write(`event: log\nid: ${l.seq}\ndata: ${JSON.stringify(l)}\n\n`);
    };
    for (const l of logs.backlog({ since, level, grep, limit: backlogN })) send(l);
    let liveCount = 0;
    const unsub = logs.subscribe((l) => {
      if (l.level === 'debug' && level !== 'debug') return;
      if (level === 'warning' && l.level === 'info') return;
      if (level === 'error' && l.level !== 'error') return;
      if (grep && !l.msg.toLowerCase().includes(grep.toLowerCase())) return;
      liveCount++;
      if (liveCount % 400 === 0) res.write(`event: gap\ndata: ${JSON.stringify({ dropped: 3 })}\n\n`);
      send(l);
    });
    const ping = setInterval(() => res.write(': ping\n\n'), 15_000);
    let dropTimer: NodeJS.Timeout | null = null;
    if (mode.startsWith('drop')) dropTimer = setTimeout(() => res.end(), dropEveryMs);
    const cleanup = () => {
      unsub();
      clearInterval(ping);
      if (dropTimer) clearTimeout(dropTimer);
      subscribers--;
      state.logSubscribers = subscribers;
    };
    req.on('close', cleanup);
    res.on('close', cleanup);
  };

  // ---- SSE live stream: one event a second, the first with the history --------------
  let liveSubs = 0;
  const streamLive = (req: IncomingMessage, res: ServerResponse) => {
    if (liveSubs >= 4) return error(res, 429, 'too_many', 'at most 4 live streams at once');
    res.writeHead(200, {
      'Content-Type': 'text/event-stream',
      'Cache-Control': 'no-cache, no-transform',
      Connection: 'keep-alive',
      'X-Accel-Buffering': 'no',
    });
    liveSubs++;
    let first = true;
    let n = 0;
    const send = () => {
      const snap = live.snapshot(Date.now(), first);
      res.write(`${snap.seq != null ? `id: ${snap.seq}\n` : ''}event: live\ndata: ${JSON.stringify(snap)}\n\n`);
      first = false;
    };
    send();
    // contract 1.1: four events a second while a request is in flight, one a second otherwise
    const timer = setInterval(() => {
      n++;
      const busy = live.contract === '1.1' && live.activity && [...live.reqs.values()].some((r) => r.endedAt == null);
      if (busy || n % 4 === 0) send();
    }, 250);
    let dropTimer: NodeJS.Timeout | null = null;
    if (mode.startsWith('drop')) dropTimer = setTimeout(() => res.end(), dropEveryMs);
    const cleanup = () => {
      clearInterval(timer);
      if (dropTimer) clearTimeout(dropTimer);
      liveSubs--;
    };
    req.on('close', cleanup);
    res.on('close', cleanup);
  };

  // ---- streaming chat completion (mock/chat.ts: thinking, formats, tools, stops, budgets) ---
  /** a body the gateway read first (VIS-254), handed to the chat handler */
  const preRead = new WeakMap<IncomingMessage, string>();
  const chat = createChatHandler({
    mode: () => mode,
    draining: () => draining,
    rng: liveRng,
    state,
    live,
    readBody: (r) => (preRead.has(r) ? Promise.resolve(preRead.get(r) as string) : readBody(r)),
    finishRow: (row) => {
      row.ts_ms = Date.now();
      row.id = full.rows[full.rows.length - 1].id + 1;
      full.rows.push(row);
      applyRow(state, row);
      logs.pushRequest(row);
    },
  });

  // 1.3: every seventh row was relayed to DeepSeek: what the proxy sees, nulls for the rest
  const backends = new MockBackends();
  // the setup guide (/v1/setup/*, POST /__mock/setup): mock/setup.ts
  const setup = new MockSetup();
  // the fleet (/v1/fleet/*, mock/fleet.ts): one per scenario, its clock from its first request
  const fleets = new Map<string, MockFleet>();
  let fleetDefault: FleetScenario = isFleetScenario(process.env.TANDEM_MOCK_FLEET) ? process.env.TANDEM_MOCK_FLEET : 'fleet4';
  let lanDefault: 'allow' | 'deny' = 'allow';
  /** `accounts`: the fleet of a controller with accounts (`on`), or of one in local mode */
  const fleetNamed = (name: FleetScenario, accounts = ''): MockFleet => {
    const key = accounts ? `${name}|${accounts}` : name;
    if (!fleets.has(key)) {
      const f = new MockFleet({ seed: seed + 31, scenario: name, accounts: !!accounts });
      if (accounts === 'local') f.auth!.toLocal();
      fleets.set(key, f);
    }
    return fleets.get(key)!;
  };
  /** SRV-873: the tokens whose rows, labels and owners the ledger views show the caller: all (null)
   *  with the right `users`, else its own */
  const ownOf = (a: NonNullable<MockFleet['auth']>): Set<string> | null => {
    if (a.may(a.caller, 'users')) return null;
    const me = a.account(a.caller)?.id;
    return new Set(a.tokens.filter((t) => me !== undefined && t.owner_id === me).map((t) => t.id));
  };
  /** SRV-875: the page's cookie says the mock runs with accounts (`on`) or in local mode */
  const accountsOf = (req: IncomingMessage): string => {
    const a = cookies(req).qse_auth;
    return a === 'on' || a === 'local' ? a : '';
  };
  const fleetFor = (req: IncomingMessage): MockFleet => {
    const c = cookies(req);
    const name = isFleetScenario(c.qse_fleet) ? c.qse_fleet : fleetDefault;
    const f = fleetNamed(name, accountsOf(req));
    f.extern = (now, taken) => backends.members(now, taken);
    f.discovery.lanMode = c.qse_lan === 'deny' || c.qse_lan === 'allow' ? c.qse_lan : lanDefault;
    f.engines.lanMode = f.discovery.lanMode;
    return f;
  };
  function proxied(r: Record<string, unknown>): void {
    if (Number(r.id) % 7 !== 0) return;
    Object.assign(r, {
      model: 'deepseek-chat', backend: { id: 'deepseek', kind: 'deepseek', label: 'DeepSeek' }, measured_at: 'proxy', backend_model: 'deepseek-chat',
      usage_source: 'backend', cache_write_tokens: null, cost_micros: 812, proxy_ms: 0.31, retries: 0, fallback_from: null, upstream_status: 200, user: 'laptop',
      queue_ms: 0, prompt_ms: null, prefill_tps: null, blocks: null, tokens_per_block: null, draft_tokens: null, draft_accepted: null, cache_source: null, lane: null, conductor: null,
    });
  }


  /** /v1/dashboard/{summary,usage,requests} over a ledger's rows: this server's, or the controller's
   *  (VIS-254) with its fleet dimensions (`usageExtra`) and each row's node and deployment (`rowExtra`) */
  function ledgerAnswer(res: ServerResponse, q: URLSearchParams, name: string, data: { rows: LedgerRow[]; since: string; tokenOf?: TokenOf; own?: Set<string> | null; me?: string | null }, usageExtra?: (u: Record<string, any>) => void, rowExtra?: (r: Record<string, unknown>) => void): void {
    if (name === 'summary') {
      if (mode === '500') return json(res, 500, { error: { type: 'internal_error', message: 'ledger query failed: database is locked' } });
      const now = Date.now();
      const last = data.rows.length ? data.rows[data.rows.length - 1] : null;
      return json(
        res,
        200,
        aggSummary({
          rows: data.rows,
          tz: q.get('tz') || tz,
          now,
          since: data.since,
          live: {
            status: liveStatus(),
            running: state.running,
            waiting: state.waiting,
            uptime_s: Math.round((now - startedAt) / 100) / 10,
            last_request_at: last ? new Date(last.ts_ms).toISOString().replace(/\.\d{3}Z$/, 'Z') : null,
            ...(live.conductorMode ? { conductor: { mode: live.conductorMode } } : {}),
            ...(backends.off ? {} : { backends: backends.status() as unknown as BackendStatus[] }),
          },
        }),
      );
    }
    // SRV-873: a reader without the right `users` sees only its own tokens (`own`; null: all)
    const own = data.tokenOf ? (data.own ?? null) : null;
    const asked = data.tokenOf ? q.get('token') : null;
    if (asked && own && !own.has(asked)) return json(res, 403, { error: { type: 'permission_denied', message: 'another account’s token needs the permission users', permission: 'users' } });
    // SEC-28: nor another account's username: `user=` its own only; the list and rows say ANOTHER
    const me = own ? (data.me ?? null) : null;
    const theirs = (u: unknown): boolean => !!own && typeof u === 'string' && u !== me;
    if (theirs(q.get('user'))) return json(res, 403, { error: { type: 'permission_denied', message: 'another account’s usage needs the permission users', permission: 'users' } });
    if (name === 'usage') {
      const ztz = q.get('tz') || tz;
      const bucket = (q.get('bucket') as 'day' | 'hour') || 'day';
      const today = dayKey(Date.now(), ztz);
      const to = (q.get('to') || today).slice(0, 10);
      const defFrom = shiftDay(to, bucket === 'day' ? -364 : -2);
      const from = (q.get('from') || defFrom).slice(0, 10);
      if (!/^\d{4}-\d{2}-\d{2}$/.test(from) || !/^\d{4}-\d{2}-\d{2}$/.test(to)) return error(res, 400, 'bad_request', 'from/to must be YYYY-MM-DD');
      if (bucket !== 'day' && bucket !== 'hour') return error(res, 400, 'bad_request', 'bucket must be day or hour');
      const span = (Date.parse(to) - Date.parse(from)) / 86400000 + 1;
      if (bucket === 'hour' && span > 31) return error(res, 400, 'bad_request', 'bucket=hour allows at most 31 days');
      if (span > 400) return error(res, 400, 'bad_request', 'at most 400 days');
      // SRV-873: with accounts, each row's token (mock/auth.ts tokenOf), `token=` and `group=`
      const tok = data.tokenOf;
      const tq = tok ? q.get('token') : null;
      const rows = tq ? data.rows.filter((r) => tok!(r)?.id === tq) : data.rows;
      const u = aggUsage(rows, { from, to, bucket, tz: ztz, model: q.get('model'), client: q.get('client') }) as unknown as Record<string, any>;
      if (tok) {
        const seen = new Map(data.rows.map((r) => tok(r)).filter((t) => t !== null && (!own || own.has(t.id))).map((t) => [t!.id, { id: t!.id, label: t!.label, owner: t!.owner }]));
        u.dimensions.tokens = [...seen.values()];
        if (tq) u.filters.token = tq;
        const g = q.get('group');
        if (g === 'token' || g === 'user') {
          const lo = Date.parse(`${from}T00:00:00Z`) - 86_400_000;
          const hi = Date.parse(`${to}T00:00:00Z`) + 2 * 86_400_000;
          const inRange = rows.filter((r) => r.ts_ms >= lo && r.ts_ms < hi && dayKey(r.ts_ms, ztz) >= from && dayKey(r.ts_ms, ztz) <= to && (!own || own.has(tok(r)?.id ?? '')));
          u.group = g;
          u.groups = groupSums(inRange, (r) => (g === 'token' ? (tok(r)?.id ?? null) : (tok(r)?.owner ?? null)), (k) => (g === 'token' ? { label: seen.get(k ?? '')?.label ?? null, owner: seen.get(k ?? '')?.owner ?? null } : {}));
        }
      }
      if (!backends.off) {
        // 1.3: the backends and users the ledger has seen (the mock's rows are the engine's)
        u.contract_version = '1.3';
        u.dimensions.backends = [{ id: 'engine', kind: 'engine', label: 'this engine' }, ...backends.backends.map((b) => ({ id: b.id, kind: b.kind, label: b.label }))];
        u.dimensions.users = theirs('laptop') ? ['another account'] : ['laptop'];
        if (q.get('backend') || q.get('user')) u.filters = { ...u.filters, backend: q.get('backend'), user: q.get('user') };
        u.totals.cost_micros = 41_230;
      }
      usageExtra?.(u);
      return json(res, 200, u);
    }
    const limit = Number(q.get('limit') || 50);
    if (!Number.isFinite(limit) || limit < 1 || limit > 500) return error(res, 400, 'bad_request', 'limit must be 1..500');
    const before = q.get('before') ? Number(q.get('before')) : null;
    const page = aggRequests(data.rows, { limit, before, model: q.get('model'), client: q.get('client'), finish: q.get('finish') });
    // a server without the monitor (VIS-44's older server) sends no conductor block
    if (live.conductorMode == null) for (const r of page.requests) delete r.conductor;
    if (!backends.off) for (const r of page.requests) proxied(r as unknown as Record<string, unknown>);
    for (const r of page.requests as unknown as Record<string, unknown>[]) if (theirs(r.user)) r.user = 'another account';
    if (rowExtra) for (const r of page.requests) rowExtra(r as unknown as Record<string, unknown>);
    return json(res, 200, { contract_version: '1.0', ...page });
  }

  // ---- the middleware ----------------------------------------------------------------------
  return (req, res, next) => {
    void (async () => {
      const url = new URL(req.url ?? '/', 'http://mock');
      let path = url.pathname.replace(/\/+$/, '') || '/';
      const q = url.searchParams;

      // The page itself: pick up ?fleet=<scenario> and ?mock=<mode> and remember them in cookies.
      if ((path === '/dashboard' || path === '/' || path === '/index.html') && isFleetScenario(q.get('fleet'))) {
        res.appendHeader('Set-Cookie', `qse_fleet=${q.get('fleet')}; Path=/; SameSite=Strict`);
      }
      // ?health=<scenario>: what the health page's checks find, on the fleet this page load names
      const hs = q.get('health');
      if ((path === '/dashboard' || path === '/' || path === '/index.html') && isHealthScenario(hs)) {
        const fq = q.get('fleet');
        const c = cookies(req).qse_fleet;
        fleetNamed(isFleetScenario(fq) ? fq : isFleetScenario(c) ? c : fleetDefault).health.load(hs);
      }
      if ((path === '/dashboard' || path === '/' || path === '/index.html') && (q.get('gateway') === 'on' || q.get('gateway') === 'off')) {
        res.appendHeader('Set-Cookie', `qse_gateway=${q.get('gateway')}; Path=/; SameSite=Strict`);
      }
      if ((path === '/dashboard' || path === '/' || path === '/index.html') && (q.get('lan') === 'deny' || q.get('lan') === 'allow')) {
        res.appendHeader('Set-Cookie', `qse_lan=${q.get('lan')}; Path=/; SameSite=Strict`);
      }
      // ?auth=<who>: a controller with accounts, this browser signed in as one of them (SRV-875)
      if ((path === '/dashboard' || path === '/' || path === '/index.html') && q.has('auth')) {
        const who = q.get('auth') ?? '';
        const kind = who === 'off' ? '' : who === 'local' ? 'local' : 'on';
        res.appendHeader('Set-Cookie', `qse_auth=${kind}; Path=/; SameSite=Strict${kind ? '' : '; Max-Age=0'}`);
        let sid = '';
        if (kind === 'on') {
          const fq = q.get('fleet');
          const c = cookies(req).qse_fleet;
          const a = fleetNamed(isFleetScenario(fq) ? fq : isFleetScenario(c) ? c : fleetDefault, 'on').auth!;
          const acc = a.accounts.find((x) => x.username === who && x.enabled);
          if (acc) sid = a.open(acc, Date.now()).id;
        }
        res.appendHeader('Set-Cookie', `tandem_session=${sid}; HttpOnly; Path=/; SameSite=Strict${sid ? '' : '; Max-Age=0'}`);
      }
      const acc = accountsOf(req);
      if (acc && (path === '/health' || path === '/__mock/auth' || path.startsWith('/v1/'))) {
        const fleet = fleetFor(req);
        const a = fleet.auth!;
        const caller = acc === 'local' ? ({ kind: 'local' } as const) : a.bySession(cookies(req).tandem_session);
        a.caller = caller;
        if (path === '/health') res.setHeader('X-Tandem-Auth', 'accounts');
        else if (path === '/__mock/auth') {
          const b = JSON.parse((await readBody(req)) || '{}') as { revoke?: boolean; viewers?: string };
          if (b.revoke) a.sessions = [];
          if (b.viewers) a.settings['api.tokens.viewers_may_create'] = b.viewers;
          return json(res, 200, { sessions: a.sessions.length });
        } else if (path.startsWith('/v1/auth/')) {
          let body: unknown = null;
          try {
            const raw = req.method === 'GET' ? '' : await readBody(req);
            body = raw ? JSON.parse(raw) : null;
          } catch {
            return error(res, 400, 'bad_request', 'the body is not JSON');
          }
          const r = a.handle(req.method ?? 'GET', path, q, body, Date.now(), caller);
          const gone = caller?.kind === 'account' && !a.bySession(caller.session);
          const cookie: Record<string, string> = r.session ? { 'Set-Cookie': `tandem_session=${r.session}; HttpOnly; Path=/; SameSite=Strict` } : gone ? { 'Set-Cookie': 'tandem_session=; HttpOnly; Path=/; SameSite=Strict; Max-Age=0' } : {};
          if (r.status === 204) {
            res.writeHead(204, { 'Cache-Control': 'no-store', ...cookie });
            return res.end();
          }
          return json(res, r.status, r.body, cookie);
        } else if (!caller) return json(res, 401, { error: { type: 'unauthorized', code: 'sign_in_required', message: 'sign in, or send an API token' } });
      }
      if ((path === '/dashboard' || path === '/' || path === '/index.html') && q.has('mock')) {
        const m = q.get('mock') || 'ok';
        mode = m.startsWith('drop') ? 'drop' : m === 'nologin' ? 'ok' : m;
        if (m.startsWith('drop:')) dropEveryMs = Number(m.slice(5)) * 1000;
        if (mode === '401') sessions.clear();
        res.appendHeader('Set-Cookie', `qse_mock=${encodeURIComponent(m)}; Path=/; SameSite=Strict`);
        if (path === '/dashboard') req.url = '/' + url.search;
        return next();
      }
      // The engine serves the app at /dashboard/; the dev/preview server serves it at /.
      if (url.pathname === '/dashboard' && !q.has('mock')) {
        res.writeHead(302, { Location: '/dashboard/' + (url.search || '') });
        return res.end();
      }
      if (url.pathname.startsWith('/dashboard/')) {
        req.url = url.pathname.slice('/dashboard'.length) + url.search;
        return next();
      }
      if (path === '/__mock/setup' || path.startsWith('/v1/setup/')) {
        if (await setup.handle(req, res, path, q, () => readBody(req))) return;
      }
      // an engine restart during a setup job: the origin does not answer
      if (setup.away() && (path === '/health' || path.startsWith('/v1/'))) {
        req.socket.destroy();
        return;
      }
      // the setup guide's admin password (mock/setup.ts `unauthorized`): its own session
      if (path === '/v1/dashboard/session' && setup.o.unauthorized) return setup.session(req, res, () => readBody(req));
      // setup mode (OPS-93): server/app.py SetupHandler serves /health, the session, /v1/setup/*
      // and an empty /v1/models; every other /v1 route is a 503 setup_mode with Retry-After
      if (setup.o.setupMode && path === '/v1/models') return json(res, 200, { object: 'list', data: [] });
      if (setup.o.setupMode && path.startsWith('/v1/') && path !== '/v1/dashboard/session') {
        res.writeHead(503, { 'Content-Type': 'application/json', 'Retry-After': '60' });
        res.end(JSON.stringify({ error: { type: 'setup_mode', code: 'setup_mode', message: `this box is in setup mode and serves no model yet (${path}); open /dashboard/#/setup to set it up` } }));
        return;
      }
      if (path === '/__mock/mode') {
        if (req.method === 'POST') {
          const b = JSON.parse((await readBody(req)) || '{}');
          mode = String(b.mode ?? 'ok');
          password = b.password === true;
          fleetPassword = b.fleetPassword === true;
          appPassword = typeof b.appPassword === 'string' ? b.appPassword : null;
          appPasswordAt = appPassword === null ? null : Math.floor(Date.now() / 1000);
          notHere = b.remote === true;
          if (mode.startsWith('drop:')) {
            dropEveryMs = Number(mode.slice(5)) * 1000;
            mode = 'drop';
          }
          if (mode === '401') sessions.clear();
          if (typeof b.draining === 'boolean') draining = b.draining;
          if (typeof b.waiting === 'number') state.waiting = b.waiting;
        }
        return json(res, 200, { mode, password, fleetPassword, appPassword: appPassword !== null, remote: notHere, draining, waiting: state.waiting, rows: full.rows.length, lastSeq: logs.lastSeq, logLines: logs.size });
      }
      if (path === '/__mock/log' && req.method === 'POST') {
        // tests: inject N lines
        const b = JSON.parse((await readBody(req)) || '{}');
        const n = Number(b.count ?? 1);
        for (let i = 0; i < n; i++) logs.push((b.level as LogLevel) ?? 'info', 'server', b.msg ?? `[server] injected line ${i + 1}`, null);
        return json(res, 200, { lastSeq: logs.lastSeq });
      }
      if (path === '/__mock/live' && req.method === 'POST') {
        // tests + screenshots: `busy` (one decoding, one prefilling, one queued, two
        // done), `agent-turn`, `abandoned`, `stops`, `constrained`, `loop`, `clear`; `at` (ms) starts a
        // scenario that far in; `contract: "1.0"` answers like a server; `activity: false`
        // is the kill switch (1.1 with the new fields null); `draining: true` drains; `simulator: false`
        // stops the mock engine's own requests so a scenario owns the Now line; `rates` with
        // `case` plays VIS-40's live-rate cases, and `liveRates: false` sends none of their fields.
        const b = JSON.parse((await readBody(req)) || '{}');
        const mk = (forced: Partial<LedgerRow>) => makeRow(liveRng, Date.now(), false, forced);
        const at = Number(b.at ?? 0) || 0;
        if (b.scenario === 'busy') live.scenario(mk);
        if (b.scenario === 'agent-turn') live.agentTurn(mk, Date.now(), at);
        if (b.scenario === 'abandoned') live.abandoned(mk, Date.now(), at);
        if (b.scenario === 'stops') live.stops(mk);
        if (b.scenario === 'constrained') live.constrained(mk, Date.now(), at || 3000);
        if (b.scenario === 'loop') live.loop(mk, Date.now(), at);
        if (b.scenario === 'rates') live.rates(mk, String(b.case ?? 'prefill-now'), Date.now(), at);
        if (b.scenario === 'clear') live.clear();
        if (b.scenario === 'supervisor') {
          // VIS-44: the monitor's three requests; the finished ones go into the ledger with their
          // badge numbers and every decision into the conductor's journal (the drawer)
          const made = live.supervisor(mk, Date.now(), at, b.monitor === 'shadow' ? 'shadow' : 'on');
          for (const r of made.done) {
            const evs = made.events.filter((x) => x.request_id === r.row.request_id).map((x) => x.e);
            const acts = evs.filter((e) => e.mode === 'act' && e.decision !== 'PASS');
            r.row.conductor = { mode: b.monitor === 'shadow' ? 'shadow' : 'on', acts: acts.length, shadow: evs.filter((e) => e.mode === 'shadow' && e.decision !== 'PASS').length, hidden_tokens: acts.reduce((a, e) => a + e.hidden, 0), acted: acts.length > 0 };
            r.row.ts_ms = r.endedAt ?? Date.now();
            r.row.id = full.rows[full.rows.length - 1].id + 1;
            full.rows.push(r.row);
            applyRow(state, r.row);
          }
          cond.addLive(made.events);
        }
        // VIS-44: the engine block's monitor mode; null answers like a server without the monitor
        if ('monitor' in b) live.conductorMode = b.monitor === 'off' || b.monitor === 'shadow' || b.monitor === 'on' ? b.monitor : null;
        if (b.contract === '1.0' || b.contract === '1.1') live.contract = b.contract;
        if (typeof b.activity === 'boolean') live.activity = b.activity;
        if (typeof b.draining === 'boolean') live.draining = b.draining;
        if (typeof b.liveRates === 'boolean') live.liveRates = b.liveRates;
        if (typeof b.simulator === 'boolean') simulate = b.simulator;
        return json(res, 200, { ok: true, requests: live.reqs.size, recent: live.recent.length, contract: live.contract, activity: live.activity, now: Date.now() });
      }
      if (path === '/__mock/conductor' && req.method === 'POST') {
        // tests: {reset}, {requireToken} (writes take only the admin bearer), {guard} (a speed
        // guard for the serving build: true passed, 'single' a short gate of one run a side),
        // {roleDown: "decider"} (a role offline), {decidersOff}, {deciderMem: GiB} (the Deciders screen)
        const b = JSON.parse((await readBody(req)) || '{}');
        if (b.reset) cond.reset();
        if (typeof b.requireToken === 'boolean') cond.requireToken = b.requireToken;
        if (typeof b.guard === 'boolean' || b.guard === 'single') cond.guard = b.guard;
        if ('roleDown' in b) cond.roleDown = b.roleDown ?? null;
        if (b.fixture === 'night140') cond.night140();
        if (b.library) cond.seedLibrary(); // R1: the package library's skills
        if (typeof b.decidersOff === 'boolean') cond.decidersOff = b.decidersOff; // VIS-46: no decision model served
        if ('deciderMem' in b) cond.deciderMem = b.deciderMem ?? null; // VIS-46: MemAvailable the decider's planner sees
        if (typeof b.memoryLong === 'number') cond.memory.set('c:ses_long', longSession(b.memoryLong, Date.now())); // VIS-48: paging
        if (typeof b.diskRunning === 'boolean') cond.disk.running = b.diskRunning; // C1: a server without the tier
        if (typeof b.residencyMem === 'number') cond.residencyMemGib = b.residencyMem; // OPS-41: the plan's MemAvailable // VIS-44: 140 turns, 3 acts, 1 compaction, 9 checker results
        return json(res, 200, { ok: true, decisions: cond.rows.length });
      }
      if (path === '/__mock/parallel' && req.method === 'POST') {
        // the parallel view's load: {streams: n} (0: idle), {reset: true} starts it afresh, {fixture: 'stall'|null}
        const b = JSON.parse((await readBody(req)) || '{}');
        if (typeof b.engine_slots === 'number') parallel.engineSlots = Math.max(1, Math.floor(b.engine_slots));
        if ('fixture' in b) parallel.fixture = b.fixture === 'stall' ? 'stall' : null; // VIS-76: the 0.6.x stall shape
        if (b.reset) parallel.reset(typeof b.streams === 'number' ? b.streams : undefined);
        else if (typeof b.streams === 'number') parallel.streams = b.streams;
        return json(res, 200, { streams: parallel.streams, engine_slots: parallel.engineSlots });
      }
      if (path === '/__mock/fleet' && req.method === 'POST') {
        // the fleet scenario for requests without a `qse_fleet` cookie; {reset: true} starts its clock again
        const b = JSON.parse((await readBody(req)) || '{}');
        if (b.scenario != null && !isFleetScenario(b.scenario)) return error(res, 400, 'bad_request', `unknown fleet scenario ${b.scenario}`);
        if (b.lan != null && b.lan !== 'allow' && b.lan !== 'deny') return error(res, 400, 'bad_request', 'lan is allow or deny');
        if (b.scenario) fleetDefault = b.scenario;
        if (b.lan) lanDefault = b.lan;
        if (b.reset) fleets.clear();
        if (b.engineFail != null || b.engineJob != null) {
          // the engine host routes' switches, on the fleet this request reaches
          const eng = fleetFor(req).engines;
          if (b.engineJob != null) eng.failJob = b.engineJob === 'fail';
          if (b.engineFail != null) {
            const [route, code] = String(b.engineFail).split(':');
            if (!(FAIL_ROUTES as readonly string[]).includes(route)) return error(res, 400, 'bad_request', `engineFail is <route>:<code>, a route of ${FAIL_ROUTES.join(', ')}`);
            try {
              eng.fail(route as FailRoute, code || null);
            } catch (e) {
              return error(res, 400, 'bad_request', (e as Error).message);
            }
          }
        }
        return json(res, 200, { scenario: fleetDefault, lan: lanDefault, started: [...fleets.keys()] });
      }
      if (path === '/__mock/backends' && req.method === 'POST') {
        const b = JSON.parse((await readBody(req)) || '{}');
        if (b.reset) backends.reset();
        if (b.empty) backends.empty();
        if (typeof b.off === 'boolean') backends.off = b.off;
        if (typeof b.systemOff === 'boolean') backends.systemOff = b.systemOff;
        return json(res, 200, { backends: backends.backends.length, off: backends.off });
      }
      if (path === '/v1/config' || path.startsWith('/v1/config/')) {
        // the proxy's registry (contract 1.3, proxy/config_api.py)
        const raw = req.method === 'GET' ? '' : await readBody(req);
        const [st, body] = backends.handle(req.method ?? 'GET', path, raw ? JSON.parse(raw) : null);
        if (body == null) {
          res.writeHead(st);
          return res.end();
        }
        return json(res, st, body);
      }
      if (path === '/v1/library' || path.startsWith('/v1/library/')) {
        // R1: open as the chat API (server/library_api.py)
        const r = cond.library(path.replace(/\/$/, ''), q);
        return json(res, r.status, r.body);
      }
      if (path.startsWith('/v1/engine/')) {
        // ENG-413 WP5: the engine's own screens (engine API 1.5, server/engine_routes.py): the
        // conductor's mock answers without its contract_version, under the same rules
        const sub = path.slice('/v1/engine/'.length);
        const to = '/v1/conductor/' + (sub.startsWith('disk') ? 'memory/' + sub : sub);
        const isWrite = sub.startsWith('disk') || (req.method === 'POST' && !sub.endsWith('/test'));
        if (mode === '401') return error(res, 401, 'unauthorized', 'session expired');
        const bearer = req.headers.authorization === `Bearer ${TOKEN}`;
        if (password && (isWrite ? !(bearer || (!cond.requireToken && authed(req))) : !authed(req))) return error(res, 401, 'unauthorized', 'a bearer token or the dashboard session is needed');
        const b = req.method === 'POST' ? JSON.parse((await readBody(req)) || '{}') : {};
        const r = cond.handle(req.method ?? 'GET', to, q, b, bearer ? 'admin token 127.0.0.1' : 'open 127.0.0.1');
        const { contract_version: _cv, ...body } = (r.body ?? {}) as Record<string, unknown>;
        return json(res, r.status, body);
      }
      if (path.startsWith('/v1/conductor/')) {
        // AU1: no password set, every route is open; with one, reads follow the dashboard's rule
        // and writes take the admin token or a session (only the bearer with requireToken), as
        // tandemapp/conductor/routes.py
        const parts = path.split('/').slice(3);
        // VIS-48: the transcripts take the token or a session for reads too
        // G2: the token count of the Packages editor is a read, as the server's
        const isWrite = ((req.method === 'PUT' || req.method === 'POST' || req.method === 'PATCH') && parts[0] !== 'classify' && !['check', 'test'].includes(parts[parts.length - 1]) && !(parts[0] === 'packages' && parts[1] === 'tokens')) || parts[0] === 'memory';
        if (mode === '401') return error(res, 401, 'unauthorized', 'session expired');
        const bearer = req.headers.authorization === `Bearer ${TOKEN}`;
        if (password && (isWrite ? !(bearer || (!cond.requireToken && authed(req))) : !authed(req))) return error(res, 401, 'unauthorized', 'a bearer token or the dashboard session is needed');
        const b = req.method === 'PUT' || req.method === 'POST' || req.method === 'PATCH' || req.method === 'DELETE' ? JSON.parse((await readBody(req)) || '{}') : {};
        const r = cond.handle(req.method ?? 'GET', path, q, b, bearer ? 'admin token 127.0.0.1' : password ? 'dashboard session 127.0.0.1' : 'open 127.0.0.1');
        if (r.raw) {
          res.writeHead(r.status, { 'Content-Type': r.raw.type, 'Cache-Control': 'no-store' });
          return res.end(r.raw.data);
        }
        return json(res, r.status, r.body);
      }
      if (path === '/__mock/request' && req.method === 'POST') {
        // tests: finish a request now (a [req] line + a row)
        const row = makeRow(liveRng, Date.now(), false, { finish_reason: 'stop', status: 200 });
        row.id = full.rows[full.rows.length - 1].id + 1;
        full.rows.push(row);
        applyRow(state, row);
        logs.pushRequest(row);
        return json(res, 200, { request_id: row.request_id, id: row.id });
      }

      // the fleet API (TandemApp's controller) answers under the dashboard's rule
      const isData = (path.startsWith('/v1/dashboard/') && path !== '/v1/dashboard/session') || path.startsWith('/v1/fleet/');
      // the dashboard reads the same page under its own rule at /v1/dashboard/metrics
      const isMetrics = path === '/metrics' || path === '/v1/dashboard/metrics';

      if (mode === 'offline' && (isData || isMetrics || path === '/health' || path === '/v1/dashboard/session')) {
        req.socket.destroy();
        return;
      }

      // ---- the controller's own sign-in (SEC-4, proxy/app.py _fleet_session): GET says whether a
      // password is set and the browser is signed in; POST {token} and DELETE as the dashboard's
      if (path === '/v1/fleet/session') {
        if (req.method === 'GET') {
          const c = cookies(req).qse_dash;
          const s = c ? sessions.get(c) : null;
          const set = password || ctlPassword();
          const signed = !set || authed(req);
          return json(res, 200, { contract_version: '1.0', password_set: set, authenticated: signed, expires_at: set && signed ? new Date(s?.expires ?? Date.now() + 43_200_000).toISOString().replace(/\.\d{3}Z$/, 'Z') : null });
        }
        if (!password && !ctlPassword()) return error(res, 404, 'not_found', 'no admin password is set');
        if (!password && req.method === 'POST') {
          const b = JSON.parse((await readBody(req)) || '{}');
          if (typeof b.token !== 'string' || (b.token !== TOKEN && b.token !== appPassword)) return error(res, 401, 'unauthorized', 'token refused');
          const sid = randomBytes(16).toString('hex');
          sessions.set(sid, { expires: Date.now() + 43_200_000 });
          res.writeHead(204, { 'Set-Cookie': `qse_dash=${sid}; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200` });
          return res.end();
        }
        req.url = '/v1/dashboard/session';
        path = '/v1/dashboard/session';
      }

      // ---- session
      if (path === '/v1/dashboard/session') {
        if (!password) {
          if (req.method === 'GET') return json(res, 200, { contract_version: '1.1', authenticated: true, login: false, password_set: false, expires_at: null });
          return error(res, 404, 'not_found', 'no admin password is set');
        }
        if (req.method === 'POST') {
          const b = JSON.parse((await readBody(req)) || '{}');
          if (typeof b.token !== 'string' || (b.token !== TOKEN && b.token !== appPassword)) {
            return error(res, 401, 'unauthorized', 'token refused');
          }
          const sid = randomBytes(16).toString('hex');
          sessions.set(sid, { expires: Date.now() + 43_200_000 });
          if (mode === '401') mode = 'ok';
          res.writeHead(204, { 'Set-Cookie': `qse_dash=${sid}; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200` });
          return res.end();
        }
        if (req.method === 'DELETE') {
          const c = cookies(req).qse_dash;
          if (c) sessions.delete(c);
          res.writeHead(204, { 'Set-Cookie': 'qse_dash=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0' });
          return res.end();
        }
        if (req.method === 'GET') {
          if (mode === '401' || !authed(req)) return error(res, 401, 'unauthorized', 'no session');
          const c = cookies(req).qse_dash;
          const s = c ? sessions.get(c) : null;
          return json(res, 200, { contract_version: '1.1', authenticated: true, login: true, password_set: true, expires_at: new Date(s?.expires ?? Date.now() + 43_200_000).toISOString().replace(/\.\d{3}Z$/, 'Z') });
        }
      }

      if (isData || isMetrics) {
        if (mode === 'expire') {
          mode = 'ok';
          sessions.clear();
          return error(res, 401, 'unauthorized', 'session expired');
        }
        if (mode === '401') return error(res, 401, 'unauthorized', 'session expired');
        // /metrics proper takes the metrics token; /v1/dashboard/metrics is the dashboard API
        const metricsOk = path === '/metrics' && req.headers.authorization === `Bearer ${METRICS_TOKEN}`;
        const open = !password && isData;
        if (!metricsOk && !open && !authed(req)) return error(res, 401, 'unauthorized', 'a session or an admin token is required');
        if (mode === 'slow') await delay(3000);
      }

      if (isMetrics) {
        res.writeHead(200, { 'Content-Type': 'text/plain; version=0.0.4; charset=utf-8', 'Cache-Control': 'no-store' });
        const ids = backends.off ? {} : { vllm: backends.backends.find((b) => b.kind === 'vllm')?.id as string | undefined, sglang: backends.backends.find((b) => b.kind === 'sglang')?.id as string | undefined };
        return res.end(renderMetrics(state, Date.now(), { spec: mode !== 'nospec' }) + engineFamilies(Date.now(), ids, mode !== 'nospec'));
      }

      // VIS-254: the controller's own ledger: the rows since its first Spark joined, each with its
      // node and deployment (mock/fleet.ts attribute); `node=` and `deployment=` filter it
      const fleetLedger = /^\/v1\/fleet\/ledger\/(summary|usage|requests)$/.exec(path);
      if (fleetLedger) {
        if (ctlPassword() && !authed(req)) return error(res, 401, 'unauthorized', 'a session or an admin token is required');
        const f = fleetFor(req);
        const from = f.ledgerStart() * 1000;
        const all = rowsFor().rows.filter((r) => r.ts_ms >= from).map((r) => ({ ...r, ...f.attribute(r.id, r.ts_ms) }));
        const node = q.get('node');
        const dep = q.get('deployment');
        const rows = all.filter((r) => (!node || r.node === node) && (!dep || r.deployment === dep));
        const where = new Map(rows.map((r) => [r.request_id, { node: r.node, deployment: r.deployment }]));
        const fleetDims = { nodes: [...new Set(all.map((r) => r.node).filter((x): x is string => !!x))], deployments: [...new Set(all.map((r) => r.deployment).filter((x): x is string => !!x))] };
        const since = dayKey(from, q.get('tz') || tz);
        const ta = accountsOf(req) === 'on' ? f.auth : null;
        return ledgerAnswer(res, q, fleetLedger[1], { rows, since, ...(ta ? { tokenOf: (r: LedgerRow) => ta.tokenOf(r.id), own: ownOf(ta), me: ta.account(ta.caller)?.username ?? null } : {}) }, (u) => {
          u.dimensions = { ...u.dimensions, ...fleetDims };
          if (node || dep) u.filters = { ...u.filters, node, deployment: dep };
        }, (r) => Object.assign(r, where.get(String(r.request_id)) ?? { node: null, deployment: null }));
      }
      // VIS-254: a completion through the controller's gateway: a deployment's member answers (the
      // one `X-Tandem-Pin` names), and says which, as proxy/deployments.py does
      if (path === '/v1/fleet/gateway/chat/completions' && req.method === 'POST') {
        const raw = await readBody(req);
        let body: { model?: unknown } = {};
        try {
          body = raw ? JSON.parse(raw) : {};
        } catch {
          return error(res, 400, 'invalid_request_error', 'bad json');
        }
        const oai = (status: number, code: string, message: string) => json(res, status, { error: { message, type: status === 503 ? 'server_busy' : 'invalid_request_error', code } });
        // VIS-280: while a settings change drains the engine host, its backends answer 503 with Retry-After
        const drained = fleetFor(req).settings.gateway('engine');
        if (drained) return json(res, drained.status, drained.body, drained.headers);
        const d = fleetFor(req).deployments(Date.now() / 1000).find((x) => x.api_id === body.model || x.id === body.model);
        if (!d) return oai(404, 'model_not_found', `no model ${JSON.stringify(body.model)}`);
        if (d.type === 'split' && d.state !== 'stopped' && !(d.member_states ?? []).some((x) => x.routable)) return oai(503, 'stage_down', `${d.name}: ${d.status_text}`);
        if (d.state === 'stopped') return oai(503, 'deployment_stopped', `${d.name} is stopped: start it to serve requests`);
        const pin = String(req.headers['x-tandem-pin'] ?? '').trim();
        const ms = d.member_states ?? [];
        const m = pin ? ms.find((x) => x.node === pin || x.alias === pin) : ms.find((x) => x.routable);
        if (pin && !m) return oai(409, 'not_a_member', `${pin} is not a member of ${d.name}`);
        if (!m) return oai(503, 'no_member', `${d.name} has no member that takes requests`);
        if (!m.routable) return oai(503, 'member_not_serving', `${m.alias} does not take ${d.name}'s requests now: ${m.text}`);
        res.setHeader('X-Tandem-Node', m.alias);
        res.setHeader('X-Tandem-Deployment', d.id);
        preRead.set(req, raw);
        return chat(req, res);
      }
      // VIS-252: a Spark's Setup Guide through the controller, under the rule of the engine's own
      // /v1/setup (the admin password once one is set, reads too)
      const relay = /^\/v1\/fleet\/nodes\/([^/]+)\/(setup|setup-confirm)\/(.+)$/.exec(path);
      if (relay && (ctlPassword() || password) && !authed(req)) return error(res, 401, 'unauthorized', 'a session or an admin token is required');
      if (relay && relay[2] === 'setup') {
        const raw = req.method === 'POST' ? await readBody(req) : '';
        const r = await fleetFor(req).setup.handle(req, res, fleetFor(req), decodeURIComponent(relay[1]), relay[3].split('/').map(decodeURIComponent), q, raw);
        if (r) json(res, r.status, r.body);
        return;
      }
      // ---- the admin password (6.3b, proxy/app.py _app_password): set from this machine first,
      // then with the current one (or the token); a change ends every session, this browser gets a new one
      if (path === '/v1/fleet/app/password') {
        const set = () => password || ctlPassword();
        const view = () => ({ contract_version: '1.0', set: set(), password: appPassword !== null, token: password || fleetPassword, set_at: appPasswordAt, min_length: 12, max_length: 1024, this_machine: !notHere });
        if (req.method === 'GET') return json(res, 200, view());
        if (req.method !== 'PUT' && req.method !== 'DELETE') return error(res, 405, 'method_not_allowed', 'the password takes GET, PUT and DELETE');
        let b: { current?: unknown; password?: unknown } = {};
        try {
          b = JSON.parse((await readBody(req)) || '{}');
        } catch {
          return error(res, 400, 'bad_request', 'the body is not JSON');
        }
        if (!set() && notHere) return error(res, 401, 'unauthorized', 'no admin password is set yet: set the first one from this machine (its own browser), or run `tandem-app password set` on it');
        if (set() && notHere && !authed(req)) return error(res, 401, 'unauthorized', 'a session or an admin token is required');
        if (set() && b.current !== TOKEN && (appPassword === null || b.current !== appPassword)) return error(res, 403, 'wrong_password', 'the current password (or the admin token) is not right');
        if (req.method === 'PUT') {
          const pw = b.password;
          if (typeof pw !== 'string' || pw.length < 12 || pw.length > 1024 || !pw.trim()) return error(res, 400, 'bad_request', 'the password is 12 to 1024 characters');
          appPassword = pw;
          appPasswordAt = Math.floor(Date.now() / 1000);
        } else {
          if (appPassword === null) return error(res, 409, 'conflict', password || fleetPassword ? 'no password is set here: the admin token stays, change it in the env file' : 'no admin password is set');
          appPassword = null;
          appPasswordAt = null;
        }
        sessions.clear();
        let cookie = 'qse_dash=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0';
        if (set()) {
          const sid = randomBytes(16).toString('hex');
          sessions.set(sid, { expires: Date.now() + 43_200_000 });
          cookie = `qse_dash=${sid}; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200`;
        }
        return json(res, 200, view(), { 'Set-Cookie': cookie });
      }
      // ---- the settings interface (VIS-280, mock/settings.ts): reads under the dashboard's rule,
      // plans, applies, restores and a cancel with the admin's rights and a JSON body
      if (path === '/__mock/settings' && req.method === 'POST') {
        try {
          return json(res, 200, fleetFor(req).settings.control(JSON.parse((await readBody(req)) || '{}')));
        } catch (e) {
          return error(res, 400, 'bad_request', (e as Error).message);
        }
      }
      // VIS-282: what no click produces on the hooks' and the decision providers' APIs (mock/hooks.ts)
      if (path === '/__mock/hooks' && req.method === 'POST') {
        try {
          return json(res, 200, fleetFor(req).settings.registry.control(JSON.parse((await readBody(req)) || '{}')));
        } catch (e) {
          return error(res, 400, 'bad_request', (e as Error).message);
        }
      }
      // SRV-835: what no click produces on the health page (mock/health.ts)
      if (path === '/__mock/health' && req.method === 'POST') {
        try {
          return json(res, 200, fleetFor(req).health.control(JSON.parse((await readBody(req)) || '{}')));
        } catch (e) {
          return error(res, 400, 'bad_request', (e as Error).message);
        }
      }
      // VIS-284: what no click produces on the plugins' API (mock/plugins.ts)
      if (path === '/__mock/plugins' && req.method === 'POST') {
        try {
          return json(res, 200, fleetFor(req).settings.plugins.control(JSON.parse((await readBody(req)) || '{}')));
        } catch (e) {
          return error(res, 400, 'bad_request', (e as Error).message);
        }
      }
      // a running plugin's panel: its page under the policy that gives it an origin of its own
      if (path.startsWith('/plugin-panels/')) {
        const [id, name, ...rest] = path.slice('/plugin-panels/'.length).split('/').map((x) => decodeURIComponent(x));
        const page = id && name && !rest.join('') ? fleetFor(req).settings.plugins.panelFile(id, name, Date.now()) : null;
        if (page === null) return error(res, 404, 'not_found', `no panel ${name ?? ''} of a running plugin ${id ?? ''}`);
        res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Content-Security-Policy': PANEL_CSP, 'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer', 'Cross-Origin-Resource-Policy': 'same-origin', 'Cache-Control': 'no-store' });
        return res.end(page);
      }
      if (path === '/v1/settings' || path.startsWith('/v1/settings/')) {
        const write = req.method !== 'GET';
        if (ctlPassword() && write && !authed(req)) return error(res, 401, 'unauthorized', 'a session or an admin token is required');
        if (write && !String(req.headers['content-type'] ?? '').includes('application/json')) return error(res, 415, 'json_only', 'the body must be JSON (Content-Type: application/json)');
        let body: unknown = null;
        try {
          const raw = write ? await readBody(req) : '';
          body = raw ? JSON.parse(raw) : null;
        } catch {
          return error(res, 400, 'bad_request', 'the body is not JSON');
        }
        const r = fleetFor(req).settings.handle(req.method ?? 'GET', path, q, body);
        return json(res, r.status, r.body);
      }
      // SRV-857: a wheel uploaded for a plugin's install: its bytes, not JSON (mock/plugins.ts)
      if (path === '/v1/fleet/plugins/upload' && req.method === 'POST') {
        if (ctlPassword() && !authed(req)) return error(res, 401, 'unauthorized', 'a session or an admin token is required');
        const type = String(req.headers['content-type'] ?? '').split(';')[0].trim().toLowerCase();
        const bytes = await readBytes(req);
        const r = fleetFor(req).settings.plugins.handle('POST', ['plugins', 'upload'], q, type === 'application/octet-stream' || type === 'application/zip' ? new Uint8Array(bytes) : null);
        return json(res, r.status, r.body);
      }
      if (path.startsWith('/v1/fleet/')) {
        const raw = req.method === 'PUT' || req.method === 'POST' || req.method === 'PATCH' ? await readBody(req) : '';
        let body: unknown = null;
        try {
          body = raw ? JSON.parse(raw) : null;
        } catch {
          return error(res, 400, 'bad_request', 'the body is not JSON');
        }
        // SRV-731: the placement planner is a read in a POST
        // the LAN's engines are read with a write's rights too, as discovery's list is
        // SRV-835: a fix of the health page needs its action's rights: a check again and the guides a read's
        const healthFix = req.method === 'POST' && /^\/v1\/fleet\/health\/[^/]+\/fix$/.test(path);
        const write = healthFix
          ? rightsOf(body) !== 'dashboard'
          : path.startsWith('/v1/fleet/discovery') || path === '/v1/fleet/engines/discover' || (req.method !== 'GET' && !(req.method === 'PUT' && path.startsWith('/v1/fleet/layouts/')) && !(req.method === 'POST' && path === '/v1/fleet/placement'));
        // 6.3b: the export (the whole registry) needs write rights; the App page's own view is a read
        const appWrite = write || path === '/v1/fleet/app/export';
        if (ctlPassword() && appWrite && !authed(req)) return error(res, 401, 'unauthorized', 'a session or an admin token is required');
        const r = fleetFor(req).handle(req.method ?? 'GET', path, q, body);
        if (r.status === 200 && (path === '/v1/fleet/app' || path === '/v1/fleet/app/permissions/local-network'))
          (r.body as Record<string, unknown>).password = { set: password || ctlPassword(), password: appPassword !== null, token: password || fleetPassword, set_at: appPasswordAt, min_length: 12, max_length: 1024, this_machine: !notHere };
        return json(res, r.status, r.body, path === '/v1/fleet/app/export' && r.status === 200 ? { 'Content-Disposition': 'attachment; filename="tandemapp-fleet-config.json"' } : {});
      }

      const own = /^\/v1\/dashboard\/(summary|usage|requests)$/.exec(path);
      if (own) {
        const ta = accountsOf(req) === 'on' ? fleetFor(req).auth : null;
        return ledgerAnswer(res, q, own[1], ta ? { ...rowsFor(), tokenOf: (r) => ta.tokenOf(r.id), own: ownOf(ta), me: ta.account(ta.caller)?.username ?? null } : rowsFor());
      }
      if (path === '/v1/telemetry/live') {
        const range = (q.get('range') === '1h' || q.get('range') === '24h' ? q.get('range') : '15m') as '15m' | '1h' | '24h';
        const node = q.get('node') || 'all';
        const nowMs = Date.now();
        const nowS = nowMs / 1000;
        const lv = live.snapshot(nowMs, true) as unknown as {
          now?: { decode_tps?: number; prefill_tps?: number };
          counts?: { active?: number; queued?: number };
          requests?: unknown[];
          recent?: unknown[];
          engine?: Record<string, unknown>;
        };
        const step = range === '24h' ? 3600 : range === '1h' ? 240 : 60;
        const mkSeries = (base: number, amp: number, n = 16) =>
          Array.from({ length: n }, (_, i) => ({
            t: Math.round(nowS - (n - 1 - i) * step),
            v: +(base + Math.sin(i * 0.65) * amp + ((i % 3) - 1) * (amp * 0.25)).toFixed(2),
          }));
        const dec = +(lv.now?.decode_tps ?? 84.6).toFixed(1);
        const pre = +(lv.now?.prefill_tps ?? 3120).toFixed(1);
        return json(res, 200, {
          ts: nowS,
          range,
          node,
          sources: ['engine', 'host', 'proxy'],
          inference: {
            decode_tps: dec,
            prefill_tps: pre,
            active_requests: lv.counts?.active ?? (lv.requests?.length ?? 0),
            queued_requests: lv.counts?.queued ?? 0,
            tokens_per_block: 4.18,
            draft_acceptance_pct: 84.2,
            ttft_p50_s: 0.14,
            kv_reuse_pct: 78.4,
            verify_round_ms: 11.4,
            engine: lv.engine ?? {},
          },
          hardware: {
            mem_used_gib: 89.6,
            mem_total_gib: 128.0,
            mem_free_gib: 38.4,
            mem_weights_gib: 42.1,
            mem_kv_gib: 24.4,
            mem_cache_gib: 9.8,
            mem_other_gib: 6.1,
            mem_page_gib: 7.2,
            gpu_util_pct: 86,
            gpu_clock_mhz: 2415,
            gpu_temp_c: 64,
            gpu_throttle: 'None',
            fan_rpm: 2340,
            nvme_temp_c: 44,
            power_w: 142,
            cpu_util_pct: 22,
            load_1m: 3.1,
            mem_bw_gbs: 218,
            swap_used_gib: 0.0,
            disk_free_gb: 2410,
            nvme_io_mbs: 412,
            link_rtt_ms: 0.21,
          },
          requests: lv.requests ?? [],
          recent: lv.recent ?? [],
          series: {
            decode_tps: mkSeries(dec || 84, 8),
            prefill_tps: mkSeries(pre || 3100, 340),
            ttft_p50_s: mkSeries(0.14, 0.03),
            draft_acceptance_pct: mkSeries(84.2, 2.2),
            kv_reuse_pct: mkSeries(78.4, 4.0),
            active_requests: mkSeries(Math.max(1, lv.counts?.active ?? 2), 1),
            verify_round_ms: mkSeries(11.4, 0.8),
            stream_ok_pct: mkSeries(100, 0),
            gpu_util_pct: mkSeries(86, 6),
            gpu_temp_c: mkSeries(64, 3),
            fan_rpm: mkSeries(2340, 110),
            power_w: mkSeries(142, 12),
            cpu_util_pct: mkSeries(22, 4),
            mem_bw_gbs: mkSeries(218, 16),
            nvme_io_mbs: mkSeries(412, 85),
            link_rtt_ms: mkSeries(0.21, 0.03),
          },
        });
      }
      if (path === '/v1/dashboard/system') {
        return json(res, 200, sysSnapshot());
      }
      if (path === '/v1/dashboard/parallel') {
        const since = q.get('since');
        return json(res, 200, parallel.snapshot(Date.now(), since ? Number(since) : null));
      }
      if (path === '/v1/dashboard/live') {
        if (q.get('follow') === '0' || q.get('follow') === 'false') return json(res, 200, live.snapshot(Date.now(), true));
        return streamLive(req, res);
      }
      if (path === '/v1/dashboard/logs') {
        if (q.get('follow') === '0') {
          const level = (q.get('level') as LogLevel) || 'info';
          const since = q.get('since') ? Number(q.get('since')) : null;
          const lines = logs.backlog({ since, level, grep: q.get('grep'), limit: q.get('backlog') ? Number(q.get('backlog')) : 500 });
          return json(res, 200, { contract_version: '1.0', lines, last_seq: logs.lastSeq });
        }
        return streamLogs(req, res, q);
      }
      if (path === '/v1/dashboard/logs/export') {
        // SRV-803: the whole ring as one text file, whatever level or search a page uses
        const now = new Date();
        const text = exportText(logs.all(), { version: ENGINE_VERSION, gitSha: CODE_SHA, uptimeS: (now.getTime() - startedAt) / 1000, now, dropped: logs.dropped, capacity: logs.capacity, logContent: false });
        res.writeHead(200, { 'Content-Type': 'text/plain; charset=utf-8', 'Content-Disposition': `attachment; filename="${exportName(ENGINE_VERSION, now)}"`, 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff' });
        return res.end(text);
      }
      if (path.startsWith('/v1/dashboard/')) return error(res, 404, 'not_found', `no route ${path}`);

      if (path === '/v1/chat/completions' && req.method === 'POST') return chat(req, res);
      if (path === '/v1/models') {
        if (cookies(req).qse_gateway === 'on') res.setHeader('X-Tandem-Gateway', 'tandem-app');
        return json(res, 200, { object: 'list', data: [{ id: 'TandemLLM', object: 'model', created: Math.floor(startedAt / 1000), owned_by: 'tandemllm', profile: 'chat' }] });
      }
      if (path === '/health') return json(res, 200, { status: liveStatus(), ...(setup.o.setupMode ? { mode: 'setup' } : {}) });
      next();
    })().catch((e) => {
      if (!res.headersSent) json(res, 500, { error: { type: 'internal_error', message: String(e) } });
      else res.end();
    });
  };
}

function shiftDay(key: string, n: number): string {
  const t = Date.parse(key + 'T00:00:00Z') + n * 86400000;
  return new Date(t).toISOString().slice(0, 10);
}
