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

describe('composer drag-and-drop, chip layout, and vision banner', () => {
  const src = readFileSync(new URL('../src/chat/composer.ts', import.meta.url), 'utf8');
  const css = readFileSync(new URL('../src/styles/chat.css', import.meta.url), 'utf8');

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

  it('renders a consolidated one-click vision banner and vision helper selector without noisy chip text', () => {
    expect(src).toContain('ch-vision-banner');
    expect(src).toContain('ch-vision-switch');
    expect(src).toContain('shortFileName(a.name)');
    expect(src).toContain('data-pop-vision-helper');
    expect(src).not.toContain('>no vision<');
  });

  it('keeps chip size unwrapped, phone grid head grouped, and desktop composer row on one line without clipping popovers', () => {
    const rule = (sel: string) => {
      const i = css.indexOf(`\n${sel} {`) > -1 ? css.indexOf(`\n${sel} {`) : css.indexOf(`  ${sel} {`);
      expect(i, sel).toBeGreaterThan(-1);
      return css.slice(i, css.indexOf('}', i));
    };
    expect(rule('.ch-chip-name')).toMatch(/min-width:\s*0/);
    expect(rule('.ch-chip-size')).toMatch(/white-space:\s*nowrap/);
    expect(rule('.ch-chip-size')).toMatch(/flex:\s*none/);
    expect(rule('.ch-composer-row')).toMatch(/flex-wrap:\s*nowrap/);
    expect(rule('.ch-pills')).not.toMatch(/overflow-x/);
    expect(src).toContain('class="ch-composer-head"');
    expect(rule('.ch-composer .ch-composer-head')).toMatch(/grid-area:\s*att/);
  });
});
