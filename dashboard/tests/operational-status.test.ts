import { describe, expect, it } from 'vitest';
import type { FleetSummary } from '../src/api/fleet';
import { operationalPill } from '../src/lib/operational-status';

function makeSummary(over: Partial<FleetSummary> = {}): FleetSummary {
  return {
    contract_version: '1.0',
    controller: 'online',
    readiness: 'healthy',
    deployments: { expected: 1, serving: 1, degraded: 0, stopped: 0 },
    members: { eligible: 1, total: 1, drained: 0 },
    alerts: { active: 0, unacked_errors: 0 },
    duplicates: 0,
    primary_reason: null,
    primary_target: null,
    checked_at: 1800000000,
    ...over,
  };
}

describe('operationalPill (9-level truthful status hierarchy)', () => {
  it('prioritizes restarting, setup mode, and offline before fleet summary', () => {
    expect(operationalPill({ offline: false, restarting: true, setupMode: false, liveStatus: 'ok', summary: makeSummary() })).toMatchObject({
      readiness: 'restarting',
      label: 'restarting',
      tone: 'warn',
    });
    expect(operationalPill({ offline: false, restarting: false, setupMode: true, liveStatus: 'ok', summary: makeSummary() })).toMatchObject({
      readiness: 'setup',
      label: 'setup',
      tone: 'warn',
      href: '#/models/serve',
    });
    expect(operationalPill({ offline: true, restarting: false, setupMode: false, liveStatus: 'ok', summary: makeSummary() })).toMatchObject({
      readiness: 'offline',
      label: 'offline',
      tone: 'err',
    });
  });

  it('never shows healthy/ok when fleet summary is unavailable, maintenance, or degraded', () => {
    const unavail = operationalPill({
      offline: false,
      restarting: false,
      setupMode: false,
      liveStatus: 'ok',
      summary: makeSummary({
        readiness: 'unavailable',
        deployments: { expected: 1, serving: 0, degraded: 0, stopped: 0 },
        members: { eligible: 0, total: 1, drained: 1 },
        alerts: { active: 2, unacked_errors: 1 },
        duplicates: 1,
        primary_target: 'node:n-8517cb3be867',
      }),
    });
    expect(unavail.readiness).toBe('unavailable');
    expect(unavail.label).toBe('unavailable');
    expect(unavail.tone).toBe('err');
    expect(unavail.href).toBe('#/health/node%3An-8517cb3be867');
    expect(unavail.detail).toContain('0/1 serving');
    expect(unavail.detail).toContain('1 drained');
    expect(unavail.detail).toContain('2 alerts');
    expect(unavail.detail).toContain('1 duplicate');

    const maint = operationalPill({
      offline: false,
      restarting: false,
      setupMode: false,
      liveStatus: 'ok',
      summary: makeSummary({ readiness: 'maintenance', members: { eligible: 0, total: 1, drained: 1 } }),
    });
    expect(maint).toMatchObject({ readiness: 'maintenance', label: 'maintenance', tone: 'drain' });

    const deg = operationalPill({
      offline: false,
      restarting: false,
      setupMode: false,
      liveStatus: 'ok',
      summary: makeSummary({ readiness: 'degraded', alerts: { active: 1, unacked_errors: 0 } }),
    });
    expect(deg).toMatchObject({ readiness: 'degraded', label: 'degraded', tone: 'warn' });
  });

  it('renders idle, setup_required, restarting, unknown, and healthy states accurately', () => {
    expect(operationalPill({ offline: false, restarting: false, setupMode: false, liveStatus: 'ok', summary: makeSummary({ readiness: 'idle' }) })).toMatchObject({
      readiness: 'idle',
      label: 'idle',
      tone: 'muted',
      href: '#/models',
    });
    expect(operationalPill({ offline: false, restarting: false, setupMode: false, liveStatus: 'ok', summary: makeSummary({ readiness: 'setup_required' }) })).toMatchObject({
      readiness: 'setup_required',
      label: 'setup',
      tone: 'muted',
      href: '#/add-engine',
    });
    expect(operationalPill({ offline: false, restarting: false, setupMode: false, liveStatus: 'ok', summary: makeSummary({ readiness: 'restarting' }) })).toMatchObject({
      readiness: 'restarting',
      label: 'starting',
      tone: 'warn',
    });
    expect(operationalPill({ offline: false, restarting: false, setupMode: false, liveStatus: 'ok', summary: makeSummary({ readiness: 'unknown' }) })).toMatchObject({
      readiness: 'unknown',
      label: 'checking',
      tone: 'muted',
    });
    expect(operationalPill({ offline: false, restarting: false, setupMode: false, liveStatus: 'ok', summary: makeSummary({ readiness: 'healthy' }) })).toMatchObject({
      readiness: 'healthy',
      label: 'healthy',
      tone: 'ok',
    });
    expect(operationalPill({ offline: false, restarting: false, setupMode: false, liveStatus: 'ok', summary: null, controller: true })).toMatchObject({
      readiness: 'unknown',
      label: 'checking',
      tone: 'muted',
    });
  });
});
