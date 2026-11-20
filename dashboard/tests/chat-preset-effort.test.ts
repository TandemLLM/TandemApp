// SRV-901: a new preset started at the literal effort `high`, so every chat started from it sent an
// explicit word, and the conductor's class no longer decided. A new preset now takes the server's
// default for new chats (`Capabilities.defaults`, `auto`: no effort sent), as the composer's pill
// does before the chat's settings load.
import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import { newPreset } from '../src/chat/settings';
import { defaultEffort } from '../src/chat/types';
import type { Capabilities } from '../src/chat/types';
import { CAPABILITIES } from '../src/chat/mock-data';

describe('a new preset', () => {
  it("takes the server's default effort, auto", () => {
    expect(CAPABILITIES.defaults.effort).toBe('auto');
    expect(newPreset(CAPABILITIES)).toEqual({ name: '', effort: 'auto', thinking: true, tools: [] });
  });
  it("follows a server whose default is another level, and is auto before the server answers", () => {
    const caps: Capabilities = { ...CAPABILITIES, defaults: { ...CAPABILITIES.defaults, effort: 'medium' } };
    expect(newPreset(caps).effort).toBe('medium');
    expect(newPreset(null).effort).toBe('auto');
    expect(defaultEffort(undefined)).toBe('auto');
  });
  it("carries no literal high in the preset form or the composer's pill", () => {
    const settings = readFileSync(new URL('../src/chat/settings.ts', import.meta.url), 'utf8');
    const composer = readFileSync(new URL('../src/chat/composer.ts', import.meta.url), 'utf8');
    expect(settings).not.toMatch(/effort(\?)? \?\? 'high'|effort: 'high'/);
    expect(composer).not.toMatch(/effort \?\? 'high'/);
  });
});
