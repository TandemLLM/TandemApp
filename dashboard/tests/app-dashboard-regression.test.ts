import { readFileSync } from 'node:fs';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { parseHash } from '../src/lib/router';
import { poll } from '../src/lib/poll';
import { clearAccountDrafts } from '../src/lib/account-drafts';
import { draft } from '../src/lib/settings-draft';
import { pages } from './hooks-rig';

afterEach(() => {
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

  it('bounds fleet dedup state and rejects stale load-older responses', () => {
    const src = readFileSync(new URL('../src/views/dev.ts', import.meta.url), 'utf8');
    expect(src).toContain('this.fleetSeen.size >= MAX_LINES');
    expect(src).toContain('requestGen !== this.reqSeq');
    expect(src).toContain('fromKey !== JSON.stringify(this.ledgerQuery())');
  });

  it('guards OCR work by mount and submit generation', () => {
    const src = readFileSync(new URL('../src/views/ocr-compose.ts', import.meta.url), 'utf8');
    expect(src).toContain('if (!this.mounted) return;');
    expect(src).toContain('seq !== this.composeSeq || !this.mounted');
    expect(src).toContain('this.pollJob(job.id, mount, seq)');
  });

  it('keys inline panes by conversation and guards chat boot reads', () => {
    const src = readFileSync(new URL('../src/chat/view.ts', import.meta.url), 'utf8');
    expect(src).toContain('this.inline.set(`${c.id}:${id}`, inline)');
    expect(src).toContain('private inlineFor');
    expect(src).toContain('if (this.boots.live(run)) this.tools = t;');
  });

  it('uses the patched Vite release in both manifests', () => {
    const pkg = JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8'));
    const lock = JSON.parse(readFileSync(new URL('../package-lock.json', import.meta.url), 'utf8'));
    expect(pkg.devDependencies.vite).toBe('8.3.7');
    expect(lock.packages[''].devDependencies.vite).toBe('8.3.7');
    expect(lock.packages['node_modules/vite'].version).toBe('8.3.7');
  });
});
