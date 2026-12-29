import { describe, it, expect, beforeEach } from 'vitest';
import { menuForMode, subPagesForMode } from '../src/lib/menu';
import {
  getWorkspaceMode,
  isHomeSection,
  resetWorkspaceModeForTests,
  setWorkspaceMode,
} from '../src/lib/workspace-mode';
import { formatSparkTime, formatSparkValue } from '../src/ui/mini-spark';

describe('workspace mode & Local / Home vs Datacenter menu', () => {
  beforeEach(() => {
    const store = new Map<string, string>();
    Object.defineProperty(globalThis, 'localStorage', {
      configurable: true,
      value: {
        getItem: (k: string) => store.get(k) ?? null,
        setItem: (k: string, v: string) => store.set(k, v),
        clear: () => store.clear(),
      },
    });
    resetWorkspaceModeForTests();
  });

  it('defaults to home mode and persists mode changes', () => {
    expect(getWorkspaceMode()).toBe('home');
    setWorkspaceMode('datacenter');
    expect(getWorkspaceMode()).toBe('datacenter');
    resetWorkspaceModeForTests();
    expect(getWorkspaceMode()).toBe('datacenter');
  });

  it('keeps Local / Home to 6 flat items including Events & Health and hides datacenter ops', () => {
    const groups = menuForMode('home');
    expect(groups).toHaveLength(1);
    const ids = groups[0].items.map((x) => x.id);
    expect(ids).toEqual(['overview', 'chat', 'models', 'sparks', 'events', 'app']);
    expect(isHomeSection('events')).toBe(true);
    expect(isHomeSection('health')).toBe(true);
    expect(isHomeSection('conductor')).toBe(false);
    expect(isHomeSection('ocr')).toBe(false);
    expect(isHomeSection('access')).toBe(false);
  });

  it('exposes Events & Alerts and System Health sub-pages in Home mode', () => {
    const subs = subPagesForMode('home', { view: 'events', path: [], params: new URLSearchParams() });
    expect(subs.map((s) => s.label)).toEqual(['Events & Alerts', 'System Health']);
    expect(subs[0].on).toBe(true);
    expect(subs[1].on).toBe(false);

    const flat = subPagesForMode('home', { view: 'overview', path: [], params: new URLSearchParams() });
    expect(flat).toEqual([]);
  });

  it('preserves full Datacenter menu groups in datacenter mode', () => {
    const groups = menuForMode('datacenter');
    const labels = groups.map((g) => g.label);
    expect(labels).toContain('Monitor');
    expect(labels).toContain('Fleet');
    expect(labels).toContain('Tune');
    expect(labels).toContain('Settings');
  });

  it('formats mini-spark hover values and timestamps cleanly across 15m/1h/24h', () => {
    expect(formatSparkValue(84.62, ' tok/s', 1)).toBe('84.6 tok/s');
    expect(formatSparkValue(2340.4, ' rpm', 0)).toBe('2,340 rpm');
    expect(formatSparkTime(0, 15, 16, '15m')).toBe('now');
    expect(formatSparkTime(0, 0, 16, '15m')).toBe('-15m');
    expect(formatSparkTime(0, 0, 16, '1h')).toBe('-60m');
    expect(formatSparkTime(0, 0, 16, '24h')).toBe('-24h');
  });
});
