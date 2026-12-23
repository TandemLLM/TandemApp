import { describe, expect, it } from 'vitest';
import type { FleetNode } from '../src/api/fleet';
import { managedWords, memberStateWords } from '../src/lib/models';
import { resolveSetupTarget } from '../src/lib/setup-target';
import { linkWords, nodeActions } from '../src/lib/sparks';

function node(over: Partial<FleetNode> = {}): FleetNode {
  return {
    id: 'n-local',
    alias: 'gx10-dc1c',
    colour: 1,
    icon: 'desk',
    tags: [],
    class: 'spark',
    hw: 'NVIDIA DGX Spark',
    dmi: 'ASUSTeK GX10',
    owned: true,
    transport: 'lan',
    address: '192.168.1.150',
    version: '0.20.0',
    status: 'up',
    status_text: 'up',
    since: 1700000000,
    lease_end: null,
    cost_per_hour: null,
    inventory: { serial: 'S1', os: 'Ubuntu', kernel: '6.8', driver: '570', cuda: '12.8', cx7: null, disk: '1 TB', nics: 'eth0' },
    pairing: { state: 'local', via: null, fingerprint: null, host_key: null, paired_at: null },
    drain: null,
    ...over,
  };
}

describe('resolveSetupTarget (deterministic controller routing)', () => {
  it('never probes direct /v1/setup/* while fleet is loading in controller mode', () => {
    const t = resolveSetupTarget({
      explicitNode: null,
      controller: true,
      fleetLoaded: false,
      fleetAbsent: false,
      nodes: [],
    });
    expect(t).toEqual({ kind: 'loading' });
  });

  it('routes to a ready local Spark and skips duplicate SSH rows', () => {
    const local = node({
      capabilities: { 'setup.open': { available: true, via: 'local' } },
      operational: {
        location: 'controller',
        resource_type: 'local_spark',
        telemetry: { via: 'process', state: 'available' },
        agent: { state: 'unreachable', address: '127.0.0.1', port: 7700 },
        maintenance: { state: 'active', inflight: 0 },
        engines: [{ backend: 'engine', address: '127.0.0.1', port: 8020, http: 'up', control: 'local', management: 'managed', setup: 'available', reason: null }],
        duplicate_of: null,
      },
    });
    const dup = node({ id: 'ssh-dup', alias: 'gx10-ssh', transport: 'ssh', address: '127.0.0.1', pairing: { state: 'paired', via: 'ssh', fingerprint: null, host_key: null, paired_at: null } });
    const t = resolveSetupTarget({
      explicitNode: null,
      controller: true,
      fleetLoaded: true,
      fleetAbsent: false,
      nodes: [dup, local],
    });
    expect(t).toEqual({ kind: 'fleet', node: 'n-local', alias: 'gx10-dc1c' });
  });

  it('returns blocked with Health deep link when local Spark engine is unreachable', () => {
    const downLocal = node({
      status: 'off',
      capabilities: { 'setup.open': { available: false, reason: 'local_engine_unreachable' } },
      operational: {
        location: 'controller',
        resource_type: 'local_spark',
        telemetry: { via: 'process', state: 'available' },
        agent: { state: 'unreachable', address: '127.0.0.1', port: 7700 },
        maintenance: { state: 'drained', inflight: 0 },
        engines: [{ backend: 'engine', address: '127.0.0.1', port: 8020, http: 'down', control: 'local', management: 'managed', setup: 'unavailable', reason: 'local_engine_unreachable' }],
        duplicate_of: null,
      },
    });
    const t = resolveSetupTarget({
      explicitNode: null,
      controller: true,
      fleetLoaded: true,
      fleetAbsent: false,
      nodes: [downLocal],
    });
    expect(t.kind).toBe('blocked');
    if (t.kind === 'blocked') {
      expect(t.reason).toBe('local_engine_unreachable');
      expect(t.healthHref).toBe('#/health/node%3An-local');
      expect(t.message).toContain('127.0.0.1:8020');
    }
  });

  it('uses direct engine mode when fleet API is absent and not controller', () => {
    const t = resolveSetupTarget({
      explicitNode: null,
      controller: false,
      fleetLoaded: false,
      fleetAbsent: true,
      nodes: [],
    });
    expect(t).toEqual({ kind: 'engine' });
  });
});

describe('3-way transport, local control actions, and drained member wording', () => {
  it('labels ssh transport as SSH rather than LAN', () => {
    expect(linkWords({ id: 'ssh-1', transport: 'ssh' }, []).main).toBe('SSH · no link reported');
    expect(linkWords({ id: 'tun-1', transport: 'tunnel' }, []).main).toBe('tunnel · no link reported');
    expect(linkWords({ id: 'lan-1', transport: 'lan' }, []).main).toBe('LAN · no link reported');
  });

  it('offers Start engine on a local Spark with LocalControl when its engine is down', () => {
    const n = node({
      capabilities: { 'engine.start': { available: true, via: 'local' }, 'engine.stop': { available: true, via: 'local' } },
      operational: {
        location: 'controller',
        resource_type: 'local_spark',
        telemetry: { via: 'process', state: 'available' },
        agent: { state: 'unreachable', address: '127.0.0.1', port: 7700 },
        maintenance: { state: 'active', inflight: 0 },
        engines: [{ backend: 'engine', address: '127.0.0.1', port: 8020, http: 'down', control: 'local', management: 'managed', setup: 'unavailable', reason: 'local_engine_unreachable' }],
        duplicate_of: null,
      },
    });
    const acts = nodeActions(n).map((a) => a.action);
    expect(acts).toContain('start-engine');
    expect(acts).not.toContain('stop-engine');
  });

  it('distinguishes drained and drained+down from active draining, and describes local control', () => {
    expect(memberStateWords({ state: 'draining', maintenance: 'drained', engine_state: 'down' })).toBe('drained · engine down');
    expect(memberStateWords({ state: 'draining', maintenance: 'drained', engine_state: 'up' })).toBe('drained');
    expect(memberStateWords({ state: 'draining', maintenance: 'draining', engine_state: 'up' })).toBe('draining');
    const mw = managedWords({
      record: true,
      managed: true,
      type: 'single',
      member_states: [{ node: 'n-local', alias: 'gx10', engine: 'engine', backend: 'engine', model: 'm', managed: true, control: 'local', state: 'serving', text: '', routable: true }],
    });
    expect(mw.text).toContain('local engine');
  });
});
