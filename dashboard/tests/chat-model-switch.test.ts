// VIS-286 (QA VIS-287): an open Chat page kept showing "Qwen Flash-Next" after the engine switched to
// Hy4-flash (ledger 2026-11-20 14:05Z). The view read /capabilities only when it started, on a
// reprobe and on a sign-in. chatd now sends `models.changed` on the global stream when the list it
// answers changes (chatd/service.py `_follow_models`), and the view reads /capabilities again on it.
import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import { QseChat } from '../src/chat/view';
import { RunToken } from '../src/lib/run-token';
import type { Capabilities, ModelInfo } from '../src/chat/types';
import { CAPABILITIES } from '../src/chat/mock-data';

// our engine's model id stays `TandemLLM` across a switch; its name and weights change
const FLASH: ModelInfo = { id: 'TandemLLM', name: 'Qwen Flash-Next', weights: 'flashnext-3.05', max_len: 262_144, profiles: [], backend: 'engine' };
const HY4: ModelInfo = { id: 'TandemLLM', name: 'Hy4-flash', weights: 'hy4-3.56', max_len: 262_144, profiles: [], backend: 'engine' };
const before: Capabilities = { ...CAPABILITIES, models: [FLASH] };
const after: Capabilities = { ...CAPABILITIES, models: [HY4] };

type Global = { type: string; conversation_id?: string; status?: string };
type View = { caps: Capabilities | null; onGlobal(ev: Global): Promise<void> };

/** The view as it is after its boot: the old caps, a live mount, a backend whose /capabilities
 *  answers the new list (the element's own state fields are plain fields here) */
function booted(answer: Capabilities) {
  const el = Object.create(QseChat.prototype) as View;
  const boots = new RunToken();
  boots.start();
  const asked = { caps: 0, list: 0 };
  const backend = {
    kind: 'remote',
    capabilities: async () => {
      asked.caps++;
      return answer;
    },
  };
  for (const [k, v] of Object.entries({ boots, backend, caps: before, needSignIn: false, list: [], listSoon: null }))
    Object.defineProperty(el, k, { value: v, writable: true });
  Object.defineProperty(el, 'loadList', { value: async () => void asked.list++ });
  return { el, boots, asked };
}

describe('an engine switch with the Chat page open', () => {
  it('the page reads /capabilities again and names the model that answers now', async () => {
    const { el, asked } = booted(after);
    expect(el.caps?.models[0].name).toBe('Qwen Flash-Next');
    await el.onGlobal({ type: 'models.changed' });
    expect(asked.caps).toBe(1);
    expect(el.caps?.models[0].name).toBe('Hy4-flash');
    expect(el.caps?.models[0].weights).toBe('hy4-3.56');
    // the event is not a list change: no list refresh, no notification
    expect(asked.list).toBe(0);
  });

  it('the other global events leave the capabilities alone', async () => {
    const { el, asked } = booted(after);
    await el.onGlobal({ type: 'run.done', conversation_id: 'c1', status: 'done' });
    await el.onGlobal({ type: 'web_search.changed' });
    expect(asked.caps).toBe(0);
    expect(el.caps?.models[0].name).toBe('Qwen Flash-Next');
  });

  it('a view that left while the capabilities loaded shows nothing for a failed read', async () => {
    const { el, boots } = booted(after);
    Object.defineProperty(el, 'backend', {
      value: {
        capabilities: async () => {
          boots.stop();
          throw new Error('gone');
        },
      },
    });
    let said = 0;
    let lost = 0;
    Object.defineProperty(el, 'say', { value: () => void said++ });
    Object.defineProperty(el, 'onLost', { value: () => void lost++ });
    await el.onGlobal({ type: 'models.changed' });
    expect([said, lost]).toEqual([0, 0]);
    expect(el.caps?.models[0].name).toBe('Qwen Flash-Next');
  });
});

describe('the view wires it with the mount token', () => {
  const src = readFileSync(new URL('../src/chat/view.ts', import.meta.url), 'utf8');
  it('takes the token before the await and hands it to loadCaps', () => {
    const on = src.slice(src.indexOf('private async onGlobal'), src.indexOf('private get query'));
    const branch = on.slice(on.indexOf("ev.type === 'models.changed'"));
    const take = branch.indexOf('const run = this.boots.current();');
    const load = branch.indexOf('await this.loadCaps(run);');
    expect(take).toBeGreaterThan(-1);
    expect(load).toBeGreaterThan(take);
  });
  it('the global stream is what the view listens on for it', () => {
    expect(src).toContain('this.globalSub = b.subscribeGlobal((ev) => void this.onGlobal(ev));');
  });
});
