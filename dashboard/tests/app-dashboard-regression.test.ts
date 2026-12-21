import { readFileSync } from 'node:fs';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { parseHash } from '../src/lib/router';
import { poll } from '../src/lib/poll';
import { clearAccountDrafts, onAccountDraftsCleared } from '../src/lib/account-drafts';
import { draft } from '../src/lib/settings-draft';
import { api } from '../src/api/client';
import type { RequestRow } from '../src/api/types';
import { ocrApi, type ComposeJobStatus } from '../src/api/ocr';
import { QseDev } from '../src/views/dev';
import { QseOcrCompose } from '../src/views/ocr-compose';
import { QseChat } from '../src/chat/view';
import { RunToken } from '../src/lib/run-token';
import type { Conversation } from '../src/chat/types';
import { pages } from './hooks-rig';

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  draft.clear();
});

describe('app-dashboard audit regressions', () => {
  it('stop invalidates an in-flight poll', async () => {
    vi.stubGlobal('document', { visibilityState: 'visible', addEventListener() {}, removeEventListener() {} });
    let current = () => true;
    let release = () => {};
    const p = poll(async (isCurrent) => {
      current = isCurrent;
      await new Promise<void>((resolve) => { release = resolve; });
    }, 1000);
    p.start();
    p.stop();
    release();
    await Promise.resolve();
    expect(current()).toBe(false);
  });

  it('keeps a malformed route segment literal instead of throwing', () => {
    expect(() => parseHash('#/chat/%E0%A4%A')).not.toThrow();
    expect(parseHash('#/chat/%E0%A4%A').path).toEqual(['%E0%A4%A']);
  });

  it('clears memory and origin-wide account drafts but preserves unrelated storage', () => {
    const data = new Map([
      ['qse.chat.last', 'a'],
      ['qse.chat.draft.a', 'secret'],
      ['qse.playground.draft', 'secret'],
      ['unrelated', 'keep'],
    ]);
    vi.stubGlobal('localStorage', {
      get length() { return data.size; },
      key(i: number) { return [...data.keys()][i] ?? null; },
      removeItem(k: string) { data.delete(k); },
    });
    draft.set('engine', 'eh', 'TOKEN', 'secret', null, true);
    clearAccountDrafts();
    expect(draft.empty).toBe(true);
    expect(data.has('qse.chat.last')).toBe(false);
    expect(data.has('qse.chat.draft.a')).toBe(false);
    expect(data.has('qse.playground.draft')).toBe(false);
    expect(data.get('unrelated')).toBe('keep');
  });

  it('does not let an older trace response overwrite a newer request', async () => {
    const p = pages();
    await p.flow.load();
    const a = p.r.reg.request(p.r.now());
    const b = p.r.reg.request(p.r.now() + 1);
    const original = p.r.hooks.trace;
    const gates = new Map<string, () => void>();
    p.r.hooks.trace = (id) => new Promise((resolve, reject) => {
      gates.set(id, () => original(id).then(resolve, reject));
    });
    const first = p.flow.readTrace(a);
    await vi.waitFor(() => expect(gates.has(a)).toBe(true));
    const second = p.flow.readTrace(b);
    await vi.waitFor(() => expect(gates.has(b)).toBe(true));
    gates.get(b)!();
    await second;
    gates.get(a)!();
    await first;
    expect(p.flow.trace.request).toBe(b);
    expect(p.flow.trace.trace?.request).toBe(b);
  });

  it('keeps preview content inside the sandboxed iframe', () => {
    const src = readFileSync(new URL('../src/chat/panes.ts', import.meta.url), 'utf8');
    const preview = src.slice(src.indexOf('private renderPreview'), src.indexOf('private renderFiles'));
    expect(preview).not.toContain('window.open');
    expect(preview).toContain('sandbox="allow-scripts allow-forms allow-popups allow-modals"');
  });

  it('bounds fleet dedup state and keeps load-older working across 10s polls while rejecting resets', async () => {
    const src = readFileSync(new URL('../src/views/dev.ts', import.meta.url), 'utf8');
    expect(src).toContain('this.fleetSeen.size >= MAX_LINES');
    expect(src).toContain('resetGen !== this.resetSeq ||');
    expect(src).toContain('internal !== this.showInternal ||');
    expect(src).toContain('fromKey !== JSON.stringify(this.ledgerQuery())');

    const row = (id: number): RequestRow => ({ id, request_id: `r-${id}`, ts: '2026-12-21T00:00:00Z' } as RequestRow);
    type DevView = {
      params: URLSearchParams;
      fleet: unknown;
      source: string;
      requests: { state: string; data?: RequestRow[] };
      nextBefore: number | null;
      expanded: number | null;
      showInternal: boolean;
      loadingMore: boolean;
      reqSeq: number;
      moreSeq: number;
      resetSeq: number;
      grepTimer: null;
      stream: null;
      fleetLog: null;
      reqPoll: { refresh: () => Promise<void>; stop: () => void } | null;
      testCtrl: null;
      offFleet: null;
      openLog: () => void;
      loadRequests: () => Promise<void>;
      loadMore: () => Promise<void>;
      switchSource: () => void;
      setShowInternal: (checked: boolean) => void;
      disconnectedCallback: () => void;
    };
    const makeDev = (): DevView => {
      const el = Object.create(QseDev.prototype) as DevView;
      for (const [k, v] of Object.entries({
        params: new URLSearchParams(),
        fleet: { nodes: [{ id: 'desk', class: 'spark' }, { id: 'r1', class: 'spark' }], deployments: [], alerts: [], tps: {}, gateway: true },
        source: 'here',
        requests: { state: 'ready', data: [row(50), row(49)] },
        nextBefore: 49,
        expanded: null,
        showInternal: false,
        loadingMore: false,
        reqSeq: 1,
        moreSeq: 0,
        resetSeq: 0,
        grepTimer: null,
        stream: null,
        fleetLog: null,
        reqPoll: { refresh: async () => {}, stop: () => {} },
        testCtrl: null,
        offFleet: null,
      })) Object.defineProperty(el, k, { value: v, writable: true });
      Object.defineProperty(el, 'openLog', { value: () => {} });
      return el;
    };

    // 1) A concurrent 10s loadRequests() tick must NOT discard an in-flight loadMore().
    const el = makeDev();
    let releaseOlder!: () => void;
    vi.spyOn(api, 'requests').mockImplementation(async (opts = {}) => {
      if (opts.before != null) {
        await new Promise<void>((r) => { releaseOlder = r; });
        return { contract_version: '1.0', requests: [row(48), row(47)], next_before: 47 };
      }
      return { contract_version: '1.0', requests: [row(51), row(50), row(49)], next_before: 49 };
    });
    const moreFlight = el.loadMore();
    await vi.waitFor(() => expect(releaseOlder).toBeTypeOf('function'));
    await el.loadRequests();
    expect(el.requests.data?.map((r) => r.id)).toEqual([51, 50, 49]);
    releaseOlder();
    await moreFlight;
    expect(el.requests.data?.map((r) => r.id)).toEqual([51, 50, 49, 48, 47]);
    expect(el.nextBefore).toBe(47);
    expect(el.loadingMore).toBe(false);

    // 2) Switching source while loadMore() is in flight MUST discard the stale response.
    const el2 = makeDev();
    let releaseStale!: () => void;
    vi.spyOn(api, 'requests').mockImplementation(async (opts = {}) => {
      if (opts.before != null) {
        await new Promise<void>((r) => { releaseStale = r; });
        return { contract_version: '1.0', requests: [row(1)], next_before: null };
      }
      return { contract_version: '1.0', requests: [row(99)], next_before: 99 };
    });
    const staleMore = el2.loadMore();
    await vi.waitFor(() => expect(releaseStale).toBeTypeOf('function'));
    el2.params = new URLSearchParams('node=desk');
    el2.switchSource();
    expect(el2.loadingMore).toBe(false);
    await el2.loadRequests();
    expect(el2.requests.data?.map((r) => r.id)).toEqual([99]);
    releaseStale();
    await staleMore;
    expect(el2.requests.data?.map((r) => r.id)).toEqual([99]);
    expect(el2.nextBefore).toBe(99);

    // 3) Toggling showInternal while loadMore() is in flight discards the stale response.
    const el3 = makeDev();
    let releaseIntStale!: () => void;
    vi.spyOn(api, 'requests').mockImplementation(async (opts = {}) => {
      if (opts.before != null) {
        await new Promise<void>((r) => { releaseIntStale = r; });
        return { contract_version: '1.0', requests: [row(2)], next_before: null };
      }
      return { contract_version: '1.0', requests: [row(80)], next_before: 80 };
    });
    const intMore = el3.loadMore();
    await vi.waitFor(() => expect(releaseIntStale).toBeTypeOf('function'));
    el3.setShowInternal(true);
    await vi.waitFor(() => expect(el3.requests.state).toBe('ready'));
    releaseIntStale();
    await intMore;
    expect(el3.requests.data?.map((r) => r.id)).toEqual([80]);

    // 4) Disconnecting invalidates both in-flight loadRequests() and loadMore().
    const el4 = makeDev();
    let releaseDiscReq!: () => void;
    let releaseDiscMore!: () => void;
    vi.spyOn(api, 'requests').mockImplementation(async (opts = {}) => {
      if (opts.before != null) {
        await new Promise<void>((r) => { releaseDiscMore = r; });
        return { contract_version: '1.0', requests: [row(3)], next_before: null };
      }
      await new Promise<void>((r) => { releaseDiscReq = r; });
      return { contract_version: '1.0', requests: [row(70)], next_before: 70 };
    });
    const discMore = el4.loadMore();
    const discReq = el4.loadRequests();
    await vi.waitFor(() => expect(releaseDiscMore).toBeTypeOf('function'));
    await vi.waitFor(() => expect(releaseDiscReq).toBeTypeOf('function'));
    el4.disconnectedCallback();
    releaseDiscReq();
    releaseDiscMore();
    await Promise.all([discReq, discMore]);
    expect(el4.requests.data?.map((r) => r.id)).toEqual([50, 49]);
  });

  it('guards OCR submit, poll, and cancel by mount, job id, and compose generation', async () => {
    const src = readFileSync(new URL('../src/views/ocr-compose.ts', import.meta.url), 'utf8');
    expect(src).toContain('if (!this.mounted) return;');
    expect(src).toContain('seq !== this.composeSeq || !this.mounted');
    expect(src).toContain('this.pollJob(job.id, mount, seq)');

    const mkJob = (id: string, stage: ComposeJobStatus['stage'] = 'OCR_RUNNING'): ComposeJobStatus => ({
      id,
      status: stage === 'CANCELLED' ? 'cancelled' : 'running',
      stage,
      status_url: `/v1/ocr/compose/jobs/${id}`,
      result_url: `/v1/ocr/compose/jobs/${id}/result`,
      progress: { models_total: 1, models_completed: 0, pages_total: 1, pages_extracted: 0, pages_verified: 0, pages_composed: 0, discrepancies_detected: 0, discrepancies_resolved: 0 },
    });
    type OcrView = {
      mounted: boolean;
      mount: number;
      composeSeq: number;
      pollTimer: ReturnType<typeof setInterval> | null;
      file: File | null;
      model1: string;
      model2: string;
      model3: string;
      composerModel: string;
      composerInput: string;
      reasoningEffort: string;
      pagesSpec: string;
      language: string;
      profile: string;
      hintPerson: string;
      hintCategory: string;
      hintSubcategory: string;
      verify: boolean;
      targetedReocr: boolean;
      detectHandwriting: boolean;
      detectCheckboxes: boolean;
      preserveTables: boolean;
      generateSummary: boolean;
      generateFrontmatter: boolean;
      returnSources: boolean;
      allowPartial: boolean;
      existingMd: string;
      mergeStrategy: string;
      job: ComposeJobStatus | null;
      result: unknown;
      err: string | null;
      pollJob: (jobId: string, mount?: number, seq?: number) => Promise<void>;
      cancelJob: () => Promise<void>;
      startCompose: (e: Event) => Promise<void>;
    };
    const makeOcr = (job: ComposeJobStatus): OcrView => {
      const el = Object.create(QseOcrCompose.prototype) as OcrView;
      for (const [k, v] of Object.entries({
        mounted: true,
        mount: 1,
        composeSeq: 1,
        pollTimer: null,
        file: new File(['pdf'], 'doc.pdf', { type: 'application/pdf' }),
        model1: 'lightonocr-3-4b',
        model2: '',
        model3: '',
        composerModel: 'TandemLLM',
        composerInput: 'text_only',
        reasoningEffort: 'high',
        pagesSpec: '',
        language: 'auto',
        profile: 'familienablage',
        hintPerson: '',
        hintCategory: '',
        hintSubcategory: '',
        verify: false,
        targetedReocr: false,
        detectHandwriting: true,
        detectCheckboxes: true,
        preserveTables: true,
        generateSummary: true,
        generateFrontmatter: true,
        returnSources: true,
        allowPartial: false,
        existingMd: '',
        mergeStrategy: 'preserve_user_content',
        job,
        result: null,
        err: null,
      })) Object.defineProperty(el, k, { value: v, writable: true });
      return el;
    };

    // 1) An in-flight pollJob() cannot overwrite a cancelled job.
    const el1 = makeOcr(mkJob('job-1'));
    let releaseStatus!: () => void;
    vi.spyOn(ocrApi, 'composeStatus').mockImplementation(async () => {
      await new Promise<void>((r) => { releaseStatus = r; });
      return mkJob('job-1', 'COMPLETED');
    });
    const resultSpy = vi.spyOn(ocrApi, 'composeResult').mockResolvedValue({} as never);
    vi.spyOn(ocrApi, 'composeCancel').mockResolvedValue({ id: 'job-1', status: 'cancelled' });

    const pollFlight = el1.pollJob('job-1', 1, 1);
    await vi.waitFor(() => expect(releaseStatus).toBeTypeOf('function'));
    await el1.cancelJob();
    expect(el1.job?.stage).toBe('CANCELLED');
    releaseStatus();
    await pollFlight;
    expect(el1.job?.stage).toBe('CANCELLED');
    expect(resultSpy).not.toHaveBeenCalled();

    // 2) An in-flight cancelJob() cannot clobber a newly submitted job.
    const el2 = makeOcr(mkJob('job-1'));
    let releaseCancel!: () => void;
    vi.spyOn(ocrApi, 'composeCancel').mockImplementation(async () => {
      await new Promise<void>((r) => { releaseCancel = r; });
      return { id: 'job-1', status: 'cancelled' };
    });
    vi.spyOn(ocrApi, 'composeSubmit').mockResolvedValue(mkJob('job-2', 'QUEUED'));

    const cancelFlight = el2.cancelJob();
    await vi.waitFor(() => expect(releaseCancel).toBeTypeOf('function'));
    await el2.startCompose({ preventDefault() {} } as Event);
    if (el2.pollTimer) clearInterval(el2.pollTimer);
    expect(el2.job?.id).toBe('job-2');
    releaseCancel();
    await cancelFlight;
    expect(el2.job?.id).toBe('job-2');
    expect(el2.job?.stage).toBe('QUEUED');
    expect(el2.err).toBeNull();

    // 3) A failing cancelJob() after disconnect does not overwrite error or job state.
    const el3 = makeOcr(mkJob('job-3'));
    let rejectCancel!: (err: Error) => void;
    vi.spyOn(ocrApi, 'composeCancel').mockImplementation(
      () => new Promise((_, rej) => { rejectCancel = rej; }),
    );
    const failCancel = el3.cancelJob();
    await vi.waitFor(() => expect(rejectCancel).toBeTypeOf('function'));
    el3.mounted = false;
    el3.mount += 1;
    el3.composeSeq += 1;
    rejectCancel(new Error('network down'));
    await failCancel;
    expect(el3.err).toBeNull();
    expect(el3.job?.stage).toBe('OCR_RUNNING');
  });

  it('keeps inline panes per conversation with a bounded FIFO cap and clears on close/sign-out/disconnect', async () => {
    const src = readFileSync(new URL('../src/chat/view.ts', import.meta.url), 'utf8');
    expect(src).toContain('this.inline.set(`${c.id}:${id}`, inline)');
    expect(src).toContain('private inlineFor');
    expect(src).toContain('if (this.boots.live(run)) this.tools = t;');

    const mkConv = (id: string): Conversation => ({
      id,
      title: id,
      ui: { panes: [], active: null },
    } as unknown as Conversation);
    type ChatView = {
      conv: Conversation | null;
      inline: Map<string, { content: string; lang: string }>;
      boots: RunToken;
      unhook: (() => void)[];
      portTimer: null;
      sub: null;
      globalSub: null;
      listPoll: null;
      tick: null;
      reprobe: null;
      downClock: null;
      openPane: (pane: { kind: 'preview'; ref: string; title?: string }, inline?: { content: string; lang: string } | null) => Promise<void>;
      closePane: (id: string) => Promise<void>;
      inlineFor: (pane: { id: string; kind: 'preview'; ref: string }) => { content: string; lang: string } | null;
      disconnectedCallback: () => void;
    };
    vi.stubGlobal('window', { removeEventListener() {} });
    vi.stubGlobal('document', { removeEventListener() {} });

    const el = Object.create(QseChat.prototype) as ChatView;
    const boots = new RunToken();
    boots.start();
    const convA = mkConv('conv-a');
    const convB = mkConv('conv-b');
    for (const [k, v] of Object.entries({
      conv: convA,
      caps: null,
      needSignIn: false,
      inline: new Map(),
      boots,
      unhook: [],
      portTimer: null,
      sub: null,
      globalSub: null,
      listPoll: null,
      tick: null,
      reprobe: null,
      downClock: null,
    })) Object.defineProperty(el, k, { value: v, writable: true });
    Object.defineProperty(el, 'saveUi', {
      value: async (ui: Conversation['ui']) => {
        if (el.conv) el.conv = { ...el.conv, ui };
      },
    });
    el.unhook.push(onAccountDraftsCleared(() => el.inline.clear()));

    // 1) Switching Chat A -> Chat B -> Chat A preserves Chat A's inline pane without leaking to B.
    const paneA = { kind: 'preview' as const, ref: 'inline:html:a1', title: 'html block' };
    await el.openPane(paneA, { content: '<p>A</p>', lang: 'html' });
    const openA = { ...paneA, id: 'preview:inline:html:a1' };
    expect(el.inlineFor(openA)).toEqual({ content: '<p>A</p>', lang: 'html' });

    el.conv = convB;
    expect(el.inlineFor(openA)).toBeNull();
    const paneB = { kind: 'preview' as const, ref: 'inline:html:b1', title: 'html block' };
    await el.openPane(paneB, { content: '<p>B</p>', lang: 'html' });
    const openB = { ...paneB, id: 'preview:inline:html:b1' };
    expect(el.inlineFor(openB)).toEqual({ content: '<p>B</p>', lang: 'html' });

    el.conv = convA;
    expect(el.inlineFor(openA)).toEqual({ content: '<p>A</p>', lang: 'html' });

    // 2) closePane() removes only the closed pane for the current conversation.
    await el.closePane(openA.id);
    expect(el.inlineFor(openA)).toBeNull();
    el.conv = convB;
    expect(el.inlineFor(openB)).toEqual({ content: '<p>B</p>', lang: 'html' });

    // 3) Bounded FIFO cap (64 entries) evicts the oldest entry.
    for (let i = 0; i < 65; i++) {
      await el.openPane({ kind: 'preview', ref: `inline:html:cap-${i}` }, { content: `v${i}`, lang: 'html' });
    }
    expect(el.inline.size).toBe(64);
    expect(el.inline.has('conv-b:preview:inline:html:b1')).toBe(false);
    expect(el.inline.has('conv-b:preview:inline:html:cap-0')).toBe(false);
    expect(el.inline.has('conv-b:preview:inline:html:cap-1')).toBe(true);
    expect(el.inline.has('conv-b:preview:inline:html:cap-64')).toBe(true);

    // 4) Sign-out / account switch (clearAccountDrafts) and needSignIn clear inline cache.
    clearAccountDrafts();
    expect(el.inline.size).toBe(0);

    await el.openPane(paneB, { content: '<p>B-cap</p>', lang: 'html' });
    expect(el.inline.size).toBe(1);
    Object.defineProperty(el, 'backend', {
      value: {
        kind: 'remote',
        capabilities: async () => ({ session: { password_set: true, signed_in: false } }),
      },
      writable: true,
    });
    await (el as unknown as { loadCaps: (run: number) => Promise<void> }).loadCaps(boots.current());
    expect(el.inline.size).toBe(0);

    // 5) disconnectedCallback() clears inline cache and unsubscribes.
    await el.openPane(paneB, { content: '<p>B2</p>', lang: 'html' });
    expect(el.inline.size).toBe(1);
    el.disconnectedCallback();
    expect(el.inline.size).toBe(0);
  });

  it('uses the patched Vite release in both manifests', () => {
    const pkg = JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8'));
    const lock = JSON.parse(readFileSync(new URL('../package-lock.json', import.meta.url), 'utf8'));
    expect(pkg.devDependencies.vite).toBe('8.3.7');
    expect(lock.packages[''].devDependencies.vite).toBe('8.3.7');
    expect(lock.packages['node_modules/vite'].version).toBe('8.3.7');
  });
});
