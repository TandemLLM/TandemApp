// The setup guide on the backend's real behaviour (VIS-78/80/82 on SRV-323..329, OPS-93): the plan's
// error codes lead to the step that fixes them, a 401 from a setup route asks for the sign-in (and a
// wrong password does not), the sign-in's words by status, Wren's page state carries the visible
// fields and the whole estimate, and the mock answers the way server/setup_api.py does (the reset
// levels' items and words, level 2 as a job, the refusals, the session on a box with a password).
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { IncomingMessage, ServerResponse } from 'node:http';
import model from '../mock/setup/qwen3.8-27b.json';
import { MockSetup } from '../mock/setup';
import type { SetupModel, SetupResetLevel, SetupResetLevels, SetupResetResult } from '../src/api/types';
import { setupApi, streamChat } from '../src/setup/api';
import { buildPageState, planFixStep, signInError } from '../src/setup/checks';
import { estimate } from '../src/setup/estimate';
import { defaults } from '../src/setup/state';
import { S } from '../src/setup/strings';

const M = model as unknown as SetupModel;

afterEach(() => vi.unstubAllGlobals());

describe('the plan error codes', () => {
  it('each code the server names leads to the step that fixes it; the box-side ones to none', () => {
    expect(planFixStep('over_budget')).toBe('parallelism');
    expect(planFixStep('missing_token')).toBe('weights');
    expect(planFixStep('disk_full')).toBe('weights');
    expect(planFixStep('missing_assets')).toBe('components');
    expect(planFixStep('secrets_exist')).toBe('methods');
    expect(planFixStep('port_in_use')).toBe('methods');
    for (const code of ['no_overlay_hook', 'repo_mismatch', 'something_new', undefined]) expect(planFixStep(code), String(code)).toBeNull();
  });
});

describe('the sign-in', () => {
  it('says why by status: a wrong password, too many tries, the login off, no answer', () => {
    expect(signInError(401, 'wrong token')).toBe(S.signIn.refused);
    expect(signInError(429, '')).toBe(S.signIn.tooMany);
    expect(signInError(404, 'the dashboard login is off')).toContain('QSE_DASHBOARD_LOGIN=on');
    expect(signInError(0, '')).toBe(S.signIn.offline);
    expect(signInError(500, 'boom')).toBe(`${S.signIn.failed} boom`);
  });

  function stub(status: number, body: unknown = { error: { type: 'unauthorized', message: 'no' } }) {
    const events: string[] = [];
    const w = new EventTarget();
    w.addEventListener('qse-setup-unauthorized', () => events.push('setup-401'));
    vi.stubGlobal('window', w);
    vi.stubGlobal('fetch', async () => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }));
    return events;
  }

  it('a 401 from a setup read or write asks the page for the sign-in', async () => {
    const events = stub(401);
    await expect(setupApi.device()).rejects.toMatchObject({ status: 401 });
    await expect(setupApi.reset({ level: 3, confirm: 'delete caches' })).rejects.toMatchObject({ status: 401 });
    expect(events).toEqual(['setup-401', 'setup-401']);
  });

  it("Wren's chat stream's 401 does too", async () => {
    const events = stub(401);
    await expect(streamChat({ messages: [], page: { model: null, step: 'models', step_index: 0, selection: {} } }, () => {}, new AbortController().signal)).rejects.toMatchObject({ status: 401 });
    expect(events).toEqual(['setup-401']);
  });

  it("a wrong password at the sign-in is the sign-in's own error, not another request for it", async () => {
    const events = stub(401, { error: { type: 'unauthorized', message: 'wrong token' } });
    await expect(setupApi.signIn('nope')).rejects.toMatchObject({ status: 401 });
    expect(events).toEqual([]);
  });

  it('the password goes once, as the session route takes it, and nothing else is sent', async () => {
    const calls: { url: string; init: RequestInit }[] = [];
    vi.stubGlobal('window', new EventTarget());
    vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
      calls.push({ url, init });
      return new Response(null, { status: 204 });
    });
    await setupApi.signIn('s3cret-password-of-the-box');
    expect(calls).toHaveLength(1);
    expect(calls[0].url).toBe('/v1/dashboard/session');
    expect(calls[0].init.method).toBe('POST');
    expect(JSON.parse(String(calls[0].init.body))).toEqual({ token: 's3cret-password-of-the-box' });
  });
});

describe("Wren's page state", () => {
  it('carries the visible fields and the estimate the bar shows: budget, worst case, free memory', () => {
    const sel = defaults(M);
    const est = { ...estimate(M, sel), available_gb: 41.2 };
    const page = buildPageState(M, 'parallelism', sel, est, { errors: ['Over by 2.0 GiB.'] });
    expect((page.visible!.fields as { field: string }[]).map((f) => f.field)).toEqual(expect.arrayContaining(['slots', 'window']));
    expect(page.visible!.errors).toEqual(['Over by 2.0 GiB.']);
    expect(page.estimate).toMatchObject({ total_gb: est.total_gb, budget_gb: est.budget_gb, fits: est.fits, fits_worst: est.fits_worst, kv_worst_gb: est.kv_worst_gb, available_gb: 41.2, context_tokens_fit: est.context_tokens_fit });
    expect(JSON.stringify(page).length).toBeLessThan(6 * 1024);
  });
});

// ---- the mock, held to server/setup_api.py's answers ----------------------------------------

interface Answer {
  status: number;
  headers: Record<string, string>;
  body: any; // eslint-disable-line @typescript-eslint/no-explicit-any
}

async function call(ms: MockSetup, method: string, path: string, body?: unknown, cookie?: string): Promise<Answer> {
  const out: Answer = { status: 0, headers: {}, body: null };
  let text = '';
  const req = { method, headers: cookie ? { cookie } : {}, on: () => req, socket: { destroy: () => {} } } as unknown as IncomingMessage;
  await new Promise<void>((done) => {
    const res = {
      writeHead: (code: number, h: Record<string, string> = {}) => {
        out.status = code;
        out.headers = h;
        return res;
      },
      write: (chunk: string) => {
        text += chunk;
        return true;
      },
      end: (chunk?: string) => {
        if (chunk) text += chunk;
        done();
      },
    } as unknown as ServerResponse;
    const readBody = async () => (body === undefined ? '' : JSON.stringify(body));
    if (path === '/v1/dashboard/session') void ms.session(req, res, readBody);
    else void ms.handle(req, res, path, new URLSearchParams(), readBody);
  });
  out.body = text ? JSON.parse(text) : null;
  return out;
}

describe('the second model (OPS-97)', () => {
  it('the mock lists Flash-Next as a second tile and answers its entry, current and estimate', async () => {
    const ms = new MockSetup();
    const tiles = (await call(ms, 'GET', '/v1/setup/models')).body.models as { id: string; recommended: boolean; best_speed: unknown }[];
    expect(tiles.map((t) => [t.id, t.recommended])).toEqual([['qwen3.8-27b', true], ['qwen3.8-flash-next', false], ['lfm2.5-24b-a2b', false],
      ['nemotron-3.5-bolt-74b-a9b', true], ['nemotron-3.5-super-vl-120b-a12b', false], ['inkling-2-mini', false], ['minicpm5-15b-a2.5b', false], ['qwen4-35b-a3b', false], ['hc-cascade-qwen4-35b-a3b', false], ['nemochonk-nano-95b-a7b', false], ['muse-glimmer-1.5-30b', false], ['nemotron-labs-cascade-3-30b-a3b', false], ['hy4.1-flash', false], ['minicpm-o-5.5', false]]);
    // its measured row (3.05, the served speculation): the fastest greedy-512 cell, with its pack
    expect(tiles[1].best_speed).toEqual({ tok_s: 82.69, task: 'code', profile: 'flashnext-3.05' });
    const fn = (await call(ms, 'GET', '/v1/setup/models/qwen3.8-flash-next')).body as SetupModel;
    expect(fn.profiles.map((p) => p.max_window)).toEqual([262_144, 262_144, 208_896, 53_248, null]);
    expect((await call(ms, 'GET', '/v1/setup/models/qwen3.8-flash-next/current')).body.selection).toEqual({ model: 'qwen3.8-flash-next' });
    const est = (await call(ms, 'POST', '/v1/setup/estimate', { selection: { ...defaults(fn), model: fn.id } })).body;
    expect(est.fits).toBe(true);
    expect(est.parts.some((p: { label: string }) => p.label.startsWith('n-gram row cache'))).toBe(true); // 3.05 reads its table cold (SPD-99)
    const over = await call(ms, 'POST', '/v1/setup/estimate', { selection: { ...defaults(fn), model: fn.id, profile: 'flashnext-6.05' } });
    expect(over.body.fits).toBe(false);
    expect(over.body.notes[0]).toContain('does not fit');
  });
});
describe('the third model (VIS-125)', () => {
  it('the mock lists LFM2.5-24B-A2B as a third tile with its measured speed, and its estimate fits the whole context in each of its 8 lanes (SRV-707)', async () => {
    const ms = new MockSetup();
    const tiles = (await call(ms, 'GET', '/v1/setup/models')).body.models as { id: string; best_speed: unknown; pitch: string }[];
    expect(tiles[2].id).toBe('lfm2.5-24b-a2b');
    expect(tiles[2].best_speed).toMatchObject({ tok_s: 147.54, task: 'prose' });     // the recommended 3.5's best cell
    const m = (await call(ms, 'GET', '/v1/setup/models/lfm2.5-24b-a2b')).body as SetupModel;
    expect(m.profiles.map((p) => p.id)).toEqual(['lfm25-bf16', 'lfm25-exl3-2.5', 'lfm25-exl3-3.0', 'lfm25-exl3-3.5',
      'lfm25-exl3-4.0', 'lfm25-exl3-4.5', 'lfm25-exl3-6.0']);
    expect(m.profiles.find((p) => p.recommended)?.id).toBe('lfm25-exl3-3.5');
    expect(m.profiles.every((p) => p.max_window === 131_072)).toBe(true);
    for (const profile of ['lfm25-exl3-3.5', 'lfm25-bf16']) {
      const est = (await call(ms, 'POST', '/v1/setup/estimate', { selection: { ...defaults(m), model: m.id, profile } })).body;
      expect(est.fits).toBe(true);
      expect(est.context_tokens_fit).toBe(8 * 131_072);
      expect(est.lanes_full).toBe(8);
      expect(est.kv_bytes_per_token).toBe(20_480);
    }
  });
});
describe('the Nemotron 3.5 tiles (VIS-177)', () => {
  it('the mock lists Bolt and Super VL as the fourth and fifth tiles, each with its recommended profile\'s best measured cell', async () => {
    const ms = new MockSetup();
    const tiles = (await call(ms, 'GET', '/v1/setup/models')).body.models as { id: string; best_speed: unknown }[];
    expect(tiles[3].best_speed).toEqual({ tok_s: 102.11, task: 'code', profile: 'nemotron-bolt-exl3-2.0' });
    expect(tiles[4].best_speed).toEqual({ tok_s: 53.57, task: 'code', profile: 'nemotron-super-vl-exl3-4.0' });
    for (const id of ['nemotron-3.5-bolt-74b-a9b', 'nemotron-3.5-super-vl-120b-a12b']) {
      const m = (await call(ms, 'GET', `/v1/setup/models/${id}`)).body as SetupModel;
      expect(m.id).toBe(id);
      expect((await call(ms, 'GET', `/v1/setup/models/${id}/current`)).body.selection).toEqual({ model: id });
    }
  });
});
describe('Inkling-2-Mini tile', () => {
  it('the mock lists Inkling-2-Mini with its DFlash2 default profile, required drafter asset, and 8-lane 262k estimate', async () => {
    const ms = new MockSetup();
    const tiles = (await call(ms, 'GET', '/v1/setup/models')).body.models as { id: string; recommended: boolean }[];
    expect(tiles[5]).toMatchObject({ id: 'inkling-2-mini', recommended: false });
    const m = (await call(ms, 'GET', '/v1/setup/models/inkling-2-mini')).body as SetupModel;
    expect(m.profiles.map((p) => p.id)).toEqual(['inkling2-mini-derisked-nvfp4', 'inkling2-mini-nvfp4']);
    expect(m.profiles.find((p) => p.recommended)?.id).toBe('inkling2-mini-derisked-nvfp4');
    expect(m.profiles[0].assets_required).toEqual(['inkling2-mini-dflash2']);
    expect(m.profiles[1].assets_required).toEqual(['inkling2-mini-dflash2']);
    expect(m.assets.some((a) => a.id === 'inkling2-mini-dflash2' && a.hf_repo === 'incoai/Inkling-2-Mini-DFlash2')).toBe(true);
    expect(m.profiles.every((p) => p.max_window === 262_144)).toBe(true);
    const est = (await call(ms, 'POST', '/v1/setup/estimate', { selection: { ...defaults(m), model: m.id } })).body;
    expect(est.fits).toBe(true);
    expect(est.kv_bytes_per_token).toBe(32_768);
    expect((await call(ms, 'GET', '/v1/setup/models/inkling-2-mini/current')).body.selection).toEqual({ model: 'inkling-2-mini' });
  });
});
describe('MiniCPM5-15B-A2.5B tile', () => {
  it('the mock lists MiniCPM5-15B-A2.5B with its calibrated NVFP4 default profile, required DSpark asset, parallel row, and 8-lane 262k estimate', async () => {
    const ms = new MockSetup();
    const tiles = (await call(ms, 'GET', '/v1/setup/models')).body.models as { id: string; recommended: boolean }[];
    expect(tiles[6]).toMatchObject({ id: 'minicpm5-15b-a2.5b', recommended: false });
    const m = (await call(ms, 'GET', '/v1/setup/models/minicpm5-15b-a2.5b')).body as SetupModel;
    expect(m.profiles.map((p) => p.id)).toEqual(['minicpm5-15b-a2.5b-nvfp4', 'minicpm5-15b-a2.5b-mxfp8', 'minicpm5-15b-a2.5b-bf16']);
    expect(m.profiles.find((p) => p.recommended)?.id).toBe('minicpm5-15b-a2.5b-nvfp4');
    expect(m.profiles.every((p) => JSON.stringify(p.assets_required) === JSON.stringify(['minicpm5-15b-a2.5b-dspark']))).toBe(true);
    expect(m.assets.some((a) => a.id === 'minicpm5-15b-a2.5b-dspark' && a.hf_repo === 'openbmb/MiniCPM5-15B-A2.5B-DSpark')).toBe(true);
    expect(m.profiles.every((p) => p.max_window === 262_144)).toBe(true);
    expect(m.parallel?.rows?.[0]).toMatchObject({ profile: 'minicpm5-15b-a2.5b-nvfp4', decode: { code: 176.0, prose: 108.7 } });
    expect(m.profiles[0].tool_eval).toMatchObject({ score: 89, points: 121, max_points: 136, scenarios: 69 });
    const est = (await call(ms, 'POST', '/v1/setup/estimate', { selection: { ...defaults(m), model: m.id } })).body;
    expect(est.fits).toBe(true);
    expect(est.kv_bytes_per_token).toBe(33_792);
    expect(est.lanes_full).toBe(8);
    expect((await call(ms, 'GET', '/v1/setup/models/minicpm5-15b-a2.5b/current')).body.selection).toEqual({ model: 'minicpm5-15b-a2.5b' });
  });
});
describe('Qwen4-35B-A3B tile', () => {
  it('the mock lists Qwen4-35B-A3B with its NVFP4 default profile, required DFlash2 asset, parallel row, tool_eval, and 8-lane 262k estimate', async () => {
    const ms = new MockSetup();
    const tiles = (await call(ms, 'GET', '/v1/setup/models')).body.models as { id: string; recommended: boolean }[];
    expect(tiles[7]).toMatchObject({ id: 'qwen4-35b-a3b', recommended: false });
    const m = (await call(ms, 'GET', '/v1/setup/models/qwen4-35b-a3b')).body as SetupModel;
    expect(m.profiles.map((p) => p.id)).toEqual(['qwen4-35b-a3b-nvfp4']);
    expect(m.profiles.find((p) => p.recommended)?.id).toBe('qwen4-35b-a3b-nvfp4');
    expect(m.profiles[0].assets_required).toEqual(['qwen4-35b-a3b-dflash2']);
    expect(m.assets.some((a) => a.id === 'qwen4-35b-a3b-dflash2' && a.hf_repo === 'RadixArk/Qwen4-35B-A3B-Dflash2')).toBe(true);
    expect(m.profiles[0].max_window).toBe(262_144);
    expect(m.parallel?.rows?.[0]).toMatchObject({ profile: 'qwen4-35b-a3b-nvfp4', decode: { code: 99.4, prose: 60.0 } });
    expect(m.profiles[0].tool_eval).toMatchObject({ score: 96, points: 71, max_points: 74, scenarios: 37 });
    const est = (await call(ms, 'POST', '/v1/setup/estimate', { selection: { ...defaults(m), model: m.id } })).body;
    expect(est.fits).toBe(true);
    expect(est.kv_bytes_per_token).toBe(25_600);
    expect((await call(ms, 'GET', '/v1/setup/models/qwen4-35b-a3b/current')).body.selection).toEqual({ model: 'qwen4-35b-a3b' });
  });
});
describe('HC-Cascade v4.0 Qwen4-35B-A3B tile', () => {
  it('the mock lists HC-Cascade v4.0 with shared Qwen4 NVFP4 base weights, standalone FP32 adapter + DFlash2 assets, tool_eval, and 8-lane 262k estimate', async () => {
    const ms = new MockSetup();
    const tiles = (await call(ms, 'GET', '/v1/setup/models')).body.models as { id: string; recommended: boolean }[];
    expect(tiles[8]).toMatchObject({ id: 'hc-cascade-qwen4-35b-a3b', recommended: false });
    const m = (await call(ms, 'GET', '/v1/setup/models/hc-cascade-qwen4-35b-a3b')).body as SetupModel;
    expect(m.profiles.map((p) => p.id)).toEqual(['hc-cascade-v40-qwen4-35b-a3b-nvfp4']);
    const p = m.profiles[0];
    expect(p.recommended).toBe(true);
    expect(p.hf_repo).toBe('RadixArk/Qwen4-35B-A3B-NVFP4');
    expect(p.hf_revision).toBe('7d83fac3c8f038eebf69d6373e332853fb5001a7');
    expect(p.made_by).toEqual({ kind: 'ours', name: '0xBakeer', github: '0xBakeer', repo: '0xBakeer/HC-Cascade-v4.0-Qwen4-35B-A3B' });
    expect(p.assets_required).toEqual(['hc-cascade-v40-qwen4-35b-a3b', 'qwen4-35b-a3b-dflash2']);
    expect(m.assets.some((a) => a.id === 'hc-cascade-v40-qwen4-35b-a3b' && a.hf_repo === '0xBakeer/HC-Cascade-v4.0-Qwen4-35B-A3B')).toBe(true);
    expect(m.assets.some((a) => a.id === 'qwen4-35b-a3b-dflash2' && a.hf_repo === 'RadixArk/Qwen4-35B-A3B-Dflash2')).toBe(true);
    expect(p.max_window).toBe(262_144);
    expect(p.tool_eval).toMatchObject({ score: 91, points: 126, max_points: 138, scenarios: 69 });
    const est = (await call(ms, 'POST', '/v1/setup/estimate', { selection: { ...defaults(m), model: m.id } })).body;
    expect(est.fits).toBe(true);
    expect(est.kv_bytes_per_token).toBe(25_600);
    expect((await call(ms, 'GET', '/v1/setup/models/hc-cascade-qwen4-35b-a3b/current')).body.selection).toEqual({ model: 'hc-cascade-qwen4-35b-a3b' });
  });
});
describe('NemoChonk-Nano-95B-A7B tile', () => {
  it('the mock lists NemoChonk-Nano-95B-A7B with three EXL3 profiles, standalone Hybrid 3.14 default, H2+MXFP4 overlay asset, and 8-lane 1M estimate', async () => {
    const ms = new MockSetup();
    const tiles = (await call(ms, 'GET', '/v1/setup/models')).body.models as { id: string; recommended: boolean }[];
    expect(tiles[9]).toMatchObject({ id: 'nemochonk-nano-95b-a7b', recommended: false });
    const m = (await call(ms, 'GET', '/v1/setup/models/nemochonk-nano-95b-a7b')).body as SetupModel;
    expect(m.profiles.map((p) => p.id)).toEqual(['nemochonk-exl3-hybrid-3.14', 'nemochonk-exl3-3.0', 'nemochonk-exl3-h2-mxfp4']);
    expect(m.profiles.find((p) => p.recommended)?.id).toBe('nemochonk-exl3-hybrid-3.14');
    expect(m.profiles[0].hf_repo).toBe('0xBakeer/TandemLLM-NemoChonk-Nano-95B-A7B-EXL3-Hybrid-3.14');
    expect(m.profiles[0].assets_required).toEqual([]);
    expect(m.profiles[1].hf_repo).toBe('0xBakeer/TandemLLM-NemoChonk-Nano-95B-A7B-EXL3-3.0');
    expect(m.profiles[2].assets_required).toEqual(['nemochonk-exl3-h2-overlay']);
    expect(m.assets.some((a) => a.id === 'nemochonk-exl3-h2-overlay' && a.hf_repo === '0xBakeer/TandemLLM-NemoChonk-Nano-95B-A7B-EXL3-H2-MXFP4')).toBe(true);
    expect(m.profiles.every((p) => p.max_window === 1_048_576)).toBe(true);
    const est = (await call(ms, 'POST', '/v1/setup/estimate', { selection: { ...defaults(m), model: m.id } })).body;
    expect(est.fits).toBe(true);
    expect(est.kv_bytes_per_token).toBe(5_280);
    const estP2 = (await call(ms, 'POST', '/v1/setup/estimate', { selection: { ...defaults(m), model: m.id, methods: { ...defaults(m).methods, kv_format: 'phase2' } } })).body;
    expect(estP2.kv_bytes_per_token).toBe(2_112);
    const estBf16 = (await call(ms, 'POST', '/v1/setup/estimate', { selection: { ...defaults(m), model: m.id, methods: { ...defaults(m).methods, kv_format: 'bf16' } } })).body;
    expect(estBf16.kv_bytes_per_token).toBe(9_248);
    expect((await call(ms, 'GET', '/v1/setup/models/nemochonk-nano-95b-a7b/current')).body.selection).toEqual({ model: 'nemochonk-nano-95b-a7b' });
  });
});
describe('Muse-Glimmer-1.5-30B tile', () => {
  it('the mock lists Muse-Glimmer-1.5-30B with NVFP4 + EXL3-SC profiles, tool_eval, DFlash-2 assistant asset, and 8-lane 256k estimate', async () => {
    const ms = new MockSetup();
    const tiles = (await call(ms, 'GET', '/v1/setup/models')).body.models as { id: string; recommended: boolean }[];
    expect(tiles[10]).toMatchObject({ id: 'muse-glimmer-1.5-30b', recommended: false });
    const m = (await call(ms, 'GET', '/v1/setup/models/muse-glimmer-1.5-30b')).body as SetupModel;
    expect(m.profiles.map((p) => p.id)).toEqual([
      'muse-glimmer-1.5-30b-nvfp4',
      'muse-glimmer-1.5-30b-exl3-3.25-h5',
      'muse-glimmer-1.5-30b-exl3-4.00-h6',
    ]);
    expect(m.profiles.find((p) => p.recommended)?.id).toBe('muse-glimmer-1.5-30b-nvfp4');
    expect(m.profiles[0].hf_repo).toBe('meta-models/Muse-Glimmer-1.5-30B-NVFP4');
    expect(m.profiles[0].tool_eval).toMatchObject({ score: 91, points: 125, max_points: 138, scenarios: 69 });
    expect(m.profiles[1].hf_repo).toBe('0xBakeer/TandemLLM-Muse-Glimmer-1.5-30B-EXL3-3.25-H5');
    expect(m.profiles[2].hf_repo).toBe('0xBakeer/TandemLLM-Muse-Glimmer-1.5-30B-EXL3-4.00-H6');
    expect(m.profiles.every((p) => p.assets_required.includes('muse-glimmer-1.5-30b-nvfp4-assistant'))).toBe(true);
    expect(m.assets.some((a) => a.id === 'muse-glimmer-1.5-30b-nvfp4-assistant' && a.hf_repo === 'meta-models/Muse-Glimmer-1.5-30B-NVFP4-assistant')).toBe(true);
    const est = (await call(ms, 'POST', '/v1/setup/estimate', { selection: { ...defaults(m), model: m.id } })).body;
    expect(est.fits).toBe(true);
    expect(est.kv_bytes_per_token).toBe(13_312);
    expect((await call(ms, 'GET', '/v1/setup/models/muse-glimmer-1.5-30b/current')).body.selection).toEqual({ model: 'muse-glimmer-1.5-30b' });
  });
});
describe('Nemotron-Labs-Cascade-3-30B-A3B tile', () => {
  it('the mock lists Nemotron-Labs-Cascade-3-30B-A3B with its K6mix-H8 flagship and compact EXL3-SC profiles, quality metrics, and 1M default estimates', async () => {
    const ms = new MockSetup();
    const tiles = (await call(ms, 'GET', '/v1/setup/models')).body.models as { id: string; recommended: boolean }[];
    expect(tiles[11]).toMatchObject({ id: 'nemotron-labs-cascade-3-30b-a3b', recommended: false });
    const m = (await call(ms, 'GET', '/v1/setup/models/nemotron-labs-cascade-3-30b-a3b')).body as SetupModel;
    expect(m.id).toBe('nemotron-labs-cascade-3-30b-a3b');
    expect(m.profiles.map((p) => p.id)).toEqual(['cascade3-exl3-k6mix-h8', 'cascade3-exl3']);
    const p = m.profiles[0];
    expect(p.recommended).toBe(true);
    expect(p.format).toBe('exl3');
    expect(p.bpw).toBe(6.06);
    expect(p.disk_gb).toBe(25.31);
    expect(p.weights_gib).toBe(23.57);
    expect(p.hf_repo).toBe('0xBakeer/TandemLLM-Nemotron-Labs-Cascade-3-30B-A3B-EXL3-6.0');
    expect(p.assets_required).toEqual([]);
    expect(p.max_window).toBe(1_048_576);
    expect(m.parallelism.window.default).toBe(1_048_576);
    expect(m.parallelism.window.max).toBe(1_048_576);
    expect(m.parallelism.floor_gb.default).toBe(10);
    expect(p.quality).toMatchObject({ ppl: 7.2229, kl_vs_bf16: 0.0311, top1_pct: 95.18 });
    const def = defaults(m);
    expect(def.slots).toBe(8);
    expect(def.window).toBe(1_048_576);
    expect(def.floor_gb).toBe(10);
    // Default 8 x 1M on K6mix-H8 (48 GiB worst-case KV across 8 lanes)
    const est = (await call(ms, 'POST', '/v1/setup/estimate', { selection: { ...def, model: m.id } })).body;
    expect(est).toMatchObject({
      fits: true,
      fits_worst: true,
      lanes_full: 8,
      kv_bytes_per_token: 6_144,
      kv_worst_gb: 48,
      lane_full_gb: 6,
      room_gb: 70.21,
      total_gb: 41.79,
      budget_gb: 111.63,
      context_tokens_fit: 8 * 1_048_576,
    });
    // 8 x 262k (12 GiB worst-case KV across 8 lanes)
    const est8x262k = (await call(ms, 'POST', '/v1/setup/estimate', { selection: { ...def, model: m.id, slots: 8, window: 262_144, floor_gb: 10 } })).body;
    expect(est8x262k).toMatchObject({
      fits: true,
      fits_worst: true,
      lanes_full: 8,
      kv_worst_gb: 12,
      lane_full_gb: 1.5,
      room_gb: 71.21,
      total_gb: 40.79,
      context_tokens_fit: 8 * 1_048_576,
    });
    // 13 x 1M (78 GiB worst-case KV > 69.46 GiB room -> 11 full lanes fit)
    const est13x1m = (await call(ms, 'POST', '/v1/setup/estimate', { selection: { ...def, model: m.id, slots: 13, window: 1_048_576, floor_gb: 10 } })).body;
    expect(est13x1m).toMatchObject({
      fits: true,
      fits_worst: false,
      lanes_full: 11,
      kv_worst_gb: 78,
      lane_full_gb: 6,
      room_gb: 69.46,
      total_gb: 42.78,
    });
    expect((await call(ms, 'GET', '/v1/setup/models/nemotron-labs-cascade-3-30b-a3b/current')).body.selection).toEqual({ model: 'nemotron-labs-cascade-3-30b-a3b' });
  });
});
describe('Hy4.1-flash tile', () => {
  it('the mock lists Hy4.1-flash with standalone EXL3 3.65, 4.18, and 3.56 packs, cold Engram row cache, embedded DFly2.1 (zero extra drafter assets), and 8-lane 262k estimate', async () => {
    const ms = new MockSetup();
    const tiles = (await call(ms, 'GET', '/v1/setup/models')).body.models as { id: string; recommended: boolean }[];
    expect(tiles[12]).toMatchObject({ id: 'hy4.1-flash', recommended: false });
    const m = (await call(ms, 'GET', '/v1/setup/models/hy4.1-flash')).body as SetupModel;
    expect(m.id).toBe('hy4.1-flash');
    expect(m.profiles.map((p) => p.id)).toEqual(['hy41-3.65', 'hy41-4.18', 'hy41-3.56']);
    const p365 = m.profiles[0];
    expect(p365.recommended).toBe(true);
    expect(p365.format).toBe('exl3');
    expect(p365.bpw).toBe(3.65);
    expect(p365.disk_gb).toBe(114.67);
    expect(p365.weights_gib).toBe(70.5);
    expect(p365.hf_repo).toBe('0xBakeer/TandemLLM-Hy4.1-flash-EXL3-3.65');
    expect(p365.hf_revision).toBe('49c84633a792a8514628b9f3a140f398e581d41d');
    expect(p365.hf_private).toBe(false);
    expect(p365.assets_required).toEqual([]);
    expect(p365.max_window).toBe(262_144);
    expect(p365.table).toEqual({ gib: 38.11, policy: 'cold', cache_gib: 2.0 });
    expect(p365.quality).toMatchObject({ ppl: 8.097, kl_vs_bf16: 0.0163, top1_pct: 96.4 });
    const p418 = m.profiles[1];
    expect(p418.recommended).toBe(false);
    expect(p418.bpw).toBe(4.18);
    expect(p418.disk_gb).toBe(124.78);
    expect(p418.weights_gib).toBe(79.9);
    expect(p418.hf_repo).toBe('0xBakeer/TandemLLM-Hy4.1-flash-EXL3-4.18');
    expect(p418.hf_revision).toBe('2de9d454cbbf266beb8771e7954a282d04088c79');
    expect(p418.badges).toEqual(['closest to BF16']);
    expect(p418.quality).toMatchObject({ ppl: 8.034, kl_vs_bf16: 0.0097, top1_pct: 97.17 });
    const p356 = m.profiles[2];
    expect(p356.recommended).toBe(false);
    expect(p356.bpw).toBe(3.56);
    expect(p356.hf_repo).toBe('0xBakeer/TandemLLM-Hy4.1-flash-EXL3-3.5');
    expect(p356.hf_revision).toBe('fbfd275a2d35ede6ee7eec99e8f044f420d9d914');
    expect(p356.quality).toMatchObject({ ppl: 8.249, kl_vs_bf16: 0.0223, top1_pct: 95.68 });
    const def = defaults(m);
    expect(def.slots).toBe(8);
    expect(def.window).toBe(262_144);
    expect(def.floor_gb).toBe(15);
    for (const profile of ['hy41-3.65', 'hy41-4.18', 'hy41-3.56']) {
      const est = (await call(ms, 'POST', '/v1/setup/estimate', { selection: { ...def, model: m.id, profile } })).body;
      expect(est.fits).toBe(true);
      expect(est.kv_bytes_per_token).toBe(16_896);
      expect(est.parts.some((x: { id: string; gb: number }) => x.id === 'table' && x.gb === 2.0)).toBe(true);
    }
    expect((await call(ms, 'GET', '/v1/setup/models/hy4.1-flash/current')).body.selection).toEqual({ model: 'hy4.1-flash' });
  });
});
describe('MiniCPM-o 5.5 tile', () => {
  it('the mock lists MiniCPM-o 5.5 with standalone EXL3 3.60 and 2.65 Full Omni packs and 4-lane 65k estimate', async () => {
    const ms = new MockSetup();
    const tiles = (await call(ms, 'GET', '/v1/setup/models')).body.models as { id: string; recommended: boolean }[];
    expect(tiles[13]).toMatchObject({ id: 'minicpm-o-5.5', recommended: false });
    const m = (await call(ms, 'GET', '/v1/setup/models/minicpm-o-5.5')).body as SetupModel;
    expect(m.id).toBe('minicpm-o-5.5');
    expect(m.profiles.map((p) => p.id)).toEqual(['minicpm-o-5.5-exl3-3.60', 'minicpm-o-5.5-exl3-2.65']);
    const p360 = m.profiles[0];
    expect(p360.recommended).toBe(true);
    expect(p360.format).toBe('exl3');
    expect(p360.bpw).toBe(3.6);
    expect(p360.disk_gb).toBe(22.07);
    expect(p360.weights_gib).toBe(21.0);
    expect(p360.hf_repo).toBe('0xBakeer/TandemLLM-MiniCPM-o-5_5-EXL3-3.60');
    expect(p360.hf_revision).toBe('2f467452a089b8af369e4a08b9b466b687bc1685');
    expect(p360.hf_private).toBe(false);
    expect(p360.assets_required).toEqual([]);
    expect(p360.max_window).toBe(262_144);
    expect(p360.quality).toMatchObject({ ppl: 4.462, kl_vs_bf16: 0.0092, top1_pct: 96.3 });
    const p265 = m.profiles[1];
    expect(p265.recommended).toBe(false);
    expect(p265.bpw).toBe(2.65);
    expect(p265.disk_gb).toBe(18.04);
    expect(p265.weights_gib).toBe(17.0);
    expect(p265.hf_repo).toBe('0xBakeer/TandemLLM-MiniCPM-o-5_5-EXL3-2.65');
    expect(p265.hf_revision).toBe('40a117e9187c6d06fa89c1d367f8d14d955b7855');
    expect(p265.hf_private).toBe(false);
    expect(p265.quality).toMatchObject({ ppl: 4.535, kl_vs_bf16: 0.0295, top1_pct: 93.7 });
    const def = defaults(m);
    expect(def.slots).toBe(4);
    expect(def.window).toBe(65_536);
    expect(def.floor_gb).toBe(15);
    for (const profile of ['minicpm-o-5.5-exl3-3.60', 'minicpm-o-5.5-exl3-2.65']) {
      const est = (await call(ms, 'POST', '/v1/setup/estimate', { selection: { ...def, model: m.id, profile } })).body;
      expect(est.fits).toBe(true);
      expect(est.kv_bytes_per_token).toBe(20_480);
    }
    expect((await call(ms, 'GET', '/v1/setup/models/minicpm-o-5.5/current')).body.selection).toEqual({ model: 'minicpm-o-5.5' });
  });
});
describe('the mock answers as the server does', () => {
  it('the reset levels: the words, level 2 the configuration files, level 3 with what the engine clears itself', async () => {
    const ms = new MockSetup();
    const r = await call(ms, 'GET', '/v1/setup/reset');
    const lv = (r.body as SetupResetLevels).levels;
    expect(lv.map((l) => [l.level, l.confirm_word])).toEqual([[2, null], [3, 'delete caches'], [4, 'delete weights'], [5, 'delete history']]);
    const two = lv.find((l) => l.level === 2)!;
    expect(two.items.map((i) => i.path)).toEqual(['~/tandem-live/run/setup.env', '~/tandem-live/run/setup.env.bak-20261010T081200Z']);
    expect(two.what).toContain('The recommended profile is exl3-4.5.');
    const three = lv.find((l) => l.level === 3)!;
    // the running disk tier and the lookup store are emptied by the engine itself (SRV-329)
    expect(three.items.map((i) => [i.kind, i.action])).toEqual([['path', 'engine'], ['path', 'remove'], ['path', 'engine'], ['memory', 'engine'], ['memory', 'engine']]);
    expect(three.restart).toBe(false);
    for (const l of lv) for (const i of l.items) expect(Object.keys(i).sort()).toEqual(['action', 'at_least', 'bytes', 'exists', 'files', 'kind', 'label', 'note', 'path', 'refused', 'restart']);
  });

  it('level 3 beside a running shadow reader: its sessions stay and come back in `failed`', async () => {
    const ms = new MockSetup();
    ms.control({ shadowOn: true });
    const three = (await call(ms, 'GET', '/v1/setup/reset')).body.levels.find((l: SetupResetLevel) => l.level === 3) as SetupResetLevel;
    expect(three.items.find((i) => i.action === 'skip')?.note).toBe('kept while the shadow reader runs');
    const r = await call(ms, 'POST', '/v1/setup/reset', { level: 3, confirm: 'delete caches' });
    const res = r.body as SetupResetResult;
    expect(r.status).toBe(200);
    expect(res.ok).toBe(false);
    expect(res.failed.map((f) => f.path)).toEqual(['~/.qwen38-spark-engine/cache/shadow']);
    expect(res.removed).toHaveLength(5);
  });

  it('the refusals in the server order: level 1, a bad level, no word, busy, a job running', async () => {
    const ms = new MockSetup();
    expect((await call(ms, 'POST', '/v1/setup/reset', { level: 1, confirm: true })).body.error.type).toBe('browser_only');
    expect((await call(ms, 'POST', '/v1/setup/reset', { level: 7, confirm: true })).status).toBe(422);
    const noWord = await call(ms, 'POST', '/v1/setup/reset', { level: 3, confirm: 'delete cache' });
    expect([noWord.status, noWord.body.error.code, noWord.body.level.level]).toEqual([400, 'confirm_required', 3]);
    ms.control({ busy: 2 });
    const busy = await call(ms, 'POST', '/v1/setup/reset', { level: 3, confirm: 'delete caches' });
    expect([busy.status, busy.body.error.type, busy.body.error.running]).toEqual([409, 'busy', 2]);
    ms.control({ busy: 0 });
    const job = await call(ms, 'POST', '/v1/setup/reset', { level: 2, confirm: true });
    expect(job.status).toBe(202);
    expect(job.body.job.kind).toBe('reset');
    expect(job.body.job.profile).toBe('exl3-4.5');
    expect(job.body.job_id).toMatch(/^[0-9a-f]{16}$/);
    const again = await call(ms, 'POST', '/v1/setup/reset', { level: 3, confirm: 'delete caches' });
    expect([again.status, again.body.error.type]).toEqual([409, 'job_running']);
  });

  it("apply's refusals carry the plan, with a code per error", async () => {
    const ms = new MockSetup();
    ms.control({ secretsExist: true });
    const sel = { ...defaults(M), advanced: { ...defaults(M).advanced, admin_password: 'generate' } };
    const r = await call(ms, 'POST', '/v1/setup/apply', { selection: sel });
    expect(r.status).toBe(409);
    expect(r.body.error.code).toBe('secrets_exist');
    expect(r.body.plan.error_codes).toEqual(['secrets_exist']);
    expect(r.body.plan.errors).toHaveLength(1);
    expect(r.body.plan.commands).toContain('bash ops/make-secrets.sh --admin');
  });

  it('a box with a password: 401 until the sign-in, the cookie then opens the setup routes; with the login off the sign-in is a 404', async () => {
    const ms = new MockSetup();
    ms.control({ unauthorized: true });
    expect((await call(ms, 'GET', '/v1/setup/device')).status).toBe(401);
    expect((await call(ms, 'POST', '/v1/dashboard/session', { token: 'wrong' })).status).toBe(401);
    const ok = await call(ms, 'POST', '/v1/dashboard/session', { token: 'mock' });
    expect(ok.status).toBe(204);
    const cookie = ok.headers['Set-Cookie'].split(';')[0];
    expect((await call(ms, 'GET', '/v1/setup/device', undefined, cookie)).status).toBe(200);
    ms.control({ loginOff: true });
    const off = await call(ms, 'POST', '/v1/dashboard/session', { token: 'mock' });
    expect([off.status, off.body.error.message]).toEqual([404, 'the dashboard login is off']);
  });

  it('Wren refused for memory is a 200 with state refused (the page shows "cannot load")', async () => {
    const ms = new MockSetup();
    ms.control({ refuse: true });
    const r = await call(ms, 'POST', '/v1/setup/assistant/load', {});
    expect(r.status).toBe(200);
    expect(r.body.state).toBe('refused');
    expect(r.body.reason).toMatch(/not enough memory/);
  });
});
