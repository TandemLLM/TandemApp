import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import { QseChatComposer } from '../src/chat/composer';
import type { Attachment } from '../src/chat/types';

function defineProps<T extends object>(obj: T, props: Record<string, unknown>): T {
  for (const [k, v] of Object.entries(props)) {
    Object.defineProperty(obj, k, { value: v, writable: true, configurable: true });
  }
  return obj;
}

describe('composer drag-and-drop and attachment cleanup', () => {
  const src = readFileSync(new URL('../src/chat/composer.ts', import.meta.url), 'utf8');

  it('stops drop propagation on the composer form so view.ts does not attach the same files twice', () => {
    const dropIdx = src.indexOf('@drop=${(e: DragEvent) => {');
    expect(dropIdx).toBeGreaterThan(-1);
    const handler = src.slice(dropIdx, src.indexOf('}}>', dropIdx));
    const prevent = handler.indexOf('e.preventDefault();');
    const stop = handler.indexOf('e.stopPropagation();');
    const add = handler.indexOf('this.addFiles(e.dataTransfer.files)');
    expect(prevent).toBeGreaterThan(-1);
    expect(stop).toBeGreaterThan(prevent);
    expect(add).toBeGreaterThan(stop);
  });

  it('clears dragging when acceptFiles receives a drop forwarded from the thread view', () => {
    let called = 0;
    const el = defineProps(Object.create(QseChatComposer.prototype), {
      dragging: true,
      addFiles: async () => {
        called++;
      },
    }) as {
      dragging: boolean;
      acceptFiles: (list: FileList | File[]) => void;
    };
    el.acceptFiles([]);
    expect(el.dragging).toBe(false);
    expect(called).toBe(1);
  });

  it('removes both the draft chip and its cached File blob when removeFile is called', () => {
    const a1: Attachment = { id: 'a1', name: 'one.png', kind: 'image', bytes: 10, mime: 'image/png' };
    const a2: Attachment = { id: 'a2', name: 'two.png', kind: 'image', bytes: 20, mime: 'image/png' };
    const blobs = new Map<string, File>([
      ['a1', { name: 'one.png' } as File],
      ['a2', { name: 'two.png' } as File],
    ]);
    const el = defineProps(Object.create(QseChatComposer.prototype), {
      files: [a1, a2],
      blobs,
    }) as {
      files: Attachment[];
      removeFile: (id: string) => void;
      fileOf: (id: string) => File | undefined;
    };
    el.removeFile('a1');
    expect(el.files.map((x) => x.id)).toEqual(['a2']);
    expect(el.fileOf('a1')).toBeUndefined();
    expect(el.fileOf('a2')).toBeDefined();
  });

  it('shows the no vision chip badge and passes model vision context to attachmentWords', () => {
    expect(src).toContain('no vision');
    expect(src).toContain('attachmentWords(a, attCtx)');
  });
});
