import { describe, expect, it } from 'vitest';
import type { EngineCtlPlan, EngineUpdateView, EngineUpgradeJob } from '../src/api/fleet';
import {
  engineChannelChoices,
  engineControlBadge,
  engineCurrentLine,
  engineJobSteps,
  engineJobSummary,
  engineUpdateButtonLabel,
  isEngineJobActive,
  planVersionTransition,
} from '../src/lib/engine-update';

function sampleView(overrides: Partial<EngineUpdateView> = {}): EngineUpdateView {
  return {
    contract_version: '1.0',
    node: { id: 'n-1', alias: 'spark-1' },
    detected: true,
    repo: 'TandemLLM/TandemEngine',
    checked_at: 1800300000,
    check_error: null,
    current: {
      version: '0.24.0',
      commit: '11223344556677889900aabbccddeeff00112233',
      short_commit: '11223344',
      engine_api: '1.9',
      ctl_version: '1.1',
      engine_state: 'healthy',
      model: 'Qwen3.8-27B',
      control_kind: 'ssh',
      can_upgrade: true,
      why_not: null,
    },
    channels: {
      release: {
        available: true,
        tag: 'v0.25.0',
        version: '0.25.0',
        published_at: '2026-12-20T12:00:00Z',
        notes_url: 'https://github.com/TandemLLM/TandemEngine/releases/tag/v0.25.0',
        update_available: true,
        ready: true,
        why_not: null,
      },
      main: {
        available: true,
        branch: 'main',
        commit: 'abcdef0123456789abcdef0123456789abcdef01',
        short_commit: 'abcdef01',
        committed_at: '2026-12-22T18:00:00Z',
        message: 'Faster prefill on long prompts',
        url: 'https://github.com/TandemLLM/TandemEngine/commit/abcdef0123456789abcdef0123456789abcdef01',
        update_available: true,
        ready: true,
        why_not: null,
      },
    },
    inflight: 0,
    deployments: [],
    job: null,
    ...overrides,
  };
}

describe('per-Spark TandemEngine update helpers', () => {
  it('builds channel cards, control badge, and button labels', () => {
    const v = sampleView();
    const cs = engineChannelChoices(v);
    expect(cs.map((c) => c.id)).toEqual(['release', 'main']);
    expect(cs[0].target).toBe('v0.25.0');
    expect(cs[0].badge).toBe('Update available');
    expect(cs[1].target).toBe('main · abcdef01');
    expect(cs[1].badge).toBe('Newer commit');
    expect(engineControlBadge('ssh')).toEqual({ label: 'SSH', tone: 'ok' });
    expect(engineControlBadge('agent')).toEqual({ label: 'TandemNode', tone: 'warn' });
    expect(engineCurrentLine(v)).toBe('v0.24.0 (11223344) · API 1.9 · TandemLLM/TandemEngine');
    expect(engineUpdateButtonLabel(v, 'release', false)).toBe('Review & update to v0.25.0…');
    expect(engineUpdateButtonLabel(v, 'main', false)).toBe('Review & update to main (abcdef01)…');
    expect(engineUpdateButtonLabel(v, 'release', true)).toBe('Preparing upgrade plan…');

    const unknownCommit = sampleView({
      channels: { ...v.channels, main: { ...v.channels.main, update_available: null } },
    });
    expect(engineChannelChoices(unknownCommit)[1].badge).toBe('Compare in plan');
    expect(engineUpdateButtonLabel(unknownCommit, 'main', false)).toBe('Review & update to main (abcdef01)…');
  });

  it('formats plan version transitions and tracks active/rolled-back jobs', () => {
    const plan: EngineCtlPlan = {
      from: { commit: '112233445566', version: '0.24.0', engine_api: '1.9', ctl: '1.1', lock: 'a', venv_lock: 'a' },
      to: { source: 'ref', ref: 'v0.25.0', commit: '998877665544', version: '0.25.0', engine_api: '1.9', ctl: '1.1', lock: 'a' },
      venv: 'kept',
      keeps: ['Weights'],
      steps: ['Fetch v0.25.0'],
      rollback: 'Automatic rollback',
      warnings: [],
      confirm: '0123456789abcdef',
    };
    expect(planVersionTransition(plan)).toEqual({ from: 'v0.24.0 (11223344)', to: 'v0.25.0 (99887766)' });

    const waiting: EngineUpgradeJob = {
      id: 'j1',
      kind: 'upgrade',
      state: 'waiting',
      when: { mode: 'idle' },
      created_at: '2026-12-23T12:00:00Z',
      waiting_for: '2 active requests',
      upgrade: { source: 'ref', ref: 'v0.25.0', from_commit: '11223344', venv: 'kept' },
    };
    expect(isEngineJobActive(waiting)).toBe(true);
    expect(engineJobSteps(waiting)[0].state).toBe('running');
    expect(engineJobSummary(waiting)).toContain('2 active requests');

    const rolledBack: EngineUpgradeJob = {
      id: 'j2',
      kind: 'upgrade',
      state: 'failed',
      phase: 'verify',
      when: { mode: 'now' },
      created_at: '2026-12-23T12:00:00Z',
      message: 'Health check failed',
      rolled_back: { commit: '112233445566', healthy: true },
    };
    expect(isEngineJobActive(rolledBack)).toBe(false);
    expect(engineJobSummary(rolledBack)).toContain('rolled back to 11223344');
  });
});
