// Truthful 9-level top-bar operational status hierarchy (P0.6).
// Pure decision logic: separates controller liveness from inference readiness, intentional
// maintenance, intentional stop (idle), degraded service, and active outages.

import type { FleetSummary, FleetReadiness } from '../api/fleet';
import type { LiveStatus } from '../api/types';

export type PillTone = 'ok' | 'warn' | 'err' | 'muted' | 'drain';

export interface OperationalPill {
  readiness: FleetReadiness | 'offline' | 'restarting' | 'setup';
  label: string;
  tone: PillTone;
  detail: string;
  href: string;
}

export interface PillInputs {
  offline: boolean;
  restarting: boolean;
  setupMode: boolean;
  liveStatus: LiveStatus | null;
  summary: FleetSummary | null;
  controller?: boolean;
}

export function operationalPill(i: PillInputs): OperationalPill {
  if (i.restarting) {
    return { readiness: 'restarting', label: 'restarting', tone: 'warn', detail: 'Restarting — waiting for server', href: '#/health' };
  }
  if (i.setupMode) {
    return { readiness: 'setup', label: 'setup', tone: 'warn', detail: 'Setup mode — finish configuring a model', href: '#/models/serve' };
  }
  if (i.offline) {
    return { readiness: 'offline', label: 'offline', tone: 'err', detail: 'Controller unreachable', href: '#/health' };
  }
  const s = i.summary;
  if (!s) {
    if (i.controller) {
      return {
        readiness: 'unknown',
        label: 'checking',
        tone: 'muted',
        detail: 'Checking fleet readiness',
        href: '#/health',
      };
    }
    const st = i.liveStatus ?? 'ok';
    return {
      readiness: st === 'ok' || st === 'busy' ? 'healthy' : st === 'draining' ? 'maintenance' : 'unavailable',
      label: st,
      tone: st === 'ok' || st === 'busy' ? 'ok' : st === 'draining' ? 'drain' : 'err',
      detail: 'Controller answering',
      href: '#/health',
    };
  }
  const target = s.primary_target ? `#/health/${encodeURIComponent(s.primary_target)}` : '#/health';
  const parts: string[] = [];
  if (s.deployments.expected > 0) parts.push(`${s.deployments.serving}/${s.deployments.expected} serving`);
  if (s.members.drained > 0) parts.push(`${s.members.drained} drained`);
  if (s.alerts.active > 0) parts.push(`${s.alerts.active} alert${s.alerts.active === 1 ? '' : 's'}`);
  if (s.duplicates > 0) parts.push(`${s.duplicates} duplicate${s.duplicates === 1 ? '' : 's'}`);
  const tail = parts.join(' · ');

  switch (s.readiness) {
    case 'unavailable':
      return { readiness: 'unavailable', label: 'unavailable', tone: 'err', detail: tail || 'No models serving', href: target };
    case 'maintenance':
      return { readiness: 'maintenance', label: 'maintenance', tone: 'drain', detail: tail || 'All nodes drained', href: target };
    case 'degraded':
      return { readiness: 'degraded', label: 'degraded', tone: 'warn', detail: tail || 'Degraded fleet state', href: target };
    case 'restarting':
      return { readiness: 'restarting', label: 'starting', tone: 'warn', detail: tail || 'Starting models', href: target };
    case 'setup_required':
      return { readiness: 'setup_required', label: 'setup', tone: 'muted', detail: 'No engine or model configured yet', href: '#/add-engine' };
    case 'idle':
      return { readiness: 'idle', label: 'idle', tone: 'muted', detail: 'All deployments stopped', href: '#/models' };
    case 'unknown':
      return { readiness: 'unknown', label: 'checking', tone: 'muted', detail: 'Checking fleet readiness', href: '#/health' };
    case 'healthy':
    default:
      return { readiness: 'healthy', label: 'healthy', tone: 'ok', detail: tail || 'All expected services ready', href: '#/health' };
  }
}
