// Pure presentation helpers for per-Spark safe TandemEngine updates (release or main).

import type { EngineCtlPlan, EngineUpdateChannel, EngineUpdateView, EngineUpgradeJob } from '../api/fleet';

export interface EngineChannelChoice {
  id: EngineUpdateChannel;
  title: string;
  target: string;
  sub: string;
  badge: string;
  tone: 'ok' | 'warn' | 'muted';
  linkUrl: string | null;
  linkLabel: string | null;
  ready: boolean;
  whyNot: string | null;
  updateAvailable: boolean | null;
}

export interface EngineJobStep {
  id: string;
  label: string;
  state: 'todo' | 'running' | 'done' | 'failed';
  detail: string | null;
}

export function isEngineJobActive(j: EngineUpgradeJob | null | undefined): boolean {
  return j?.state === 'waiting' || j?.state === 'acting';
}

export function engineControlBadge(kind: EngineUpdateView['current']['control_kind']): { label: string; tone: 'ok' | 'warn' | 'muted' } {
  switch (kind) {
    case 'local':
      return { label: 'Local', tone: 'ok' };
    case 'ssh':
      return { label: 'SSH', tone: 'ok' };
    case 'agent':
      return { label: 'TandemNode', tone: 'warn' };
    default:
      return { label: 'Unmanaged', tone: 'muted' };
  }
}

export function engineCurrentLine(u: EngineUpdateView): string {
  const c = u.current;
  const ver = c.version ? (c.version.startsWith('v') ? c.version : `v${c.version}`) : 'version unknown';
  const sha = c.short_commit ? ` (${c.short_commit})` : '';
  const api = c.engine_api ? ` · API ${c.engine_api}` : '';
  return `${ver}${sha}${api} · ${u.repo}`;
}

export function engineChannelChoices(u: EngineUpdateView): EngineChannelChoice[] {
  const r = u.channels.release;
  const m = u.channels.main;
  const relDate = shortDate(r.published_at);
  const mainDate = shortDate(m.committed_at);
  return [
    {
      id: 'release',
      title: 'Latest GitHub release',
      target: r.tag ?? (r.version ? `v${r.version}` : 'Unavailable'),
      sub: r.available ? (relDate ? `Published ${relDate}` : 'Published release tag') : 'No published release found.',
      badge: r.available ? (r.update_available ? 'Update available' : 'Up to date') : 'Unavailable',
      tone: r.available ? (r.update_available ? 'warn' : 'ok') : 'muted',
      linkUrl: r.notes_url,
      linkLabel: 'Release notes',
      ready: r.ready,
      whyNot: r.why_not,
      updateAvailable: r.update_available,
    },
    {
      id: 'main',
      title: 'GitHub main branch',
      target: m.short_commit ? `main · ${m.short_commit}` : 'Unavailable',
      sub: m.available ? [m.message ?? 'Latest commit on main', mainDate].filter(Boolean).join(' · ') : 'Could not read latest main commit.',
      badge: m.available ? (m.update_available === true ? 'Newer commit' : m.update_available === false ? 'Up to date' : 'Compare in plan') : 'Unavailable',
      tone: m.available ? (m.update_available === true ? 'warn' : m.update_available === false ? 'ok' : 'muted') : 'muted',
      linkUrl: m.url,
      linkLabel: 'View commit',
      ready: m.ready,
      whyNot: m.why_not,
      updateAvailable: m.update_available,
    },
  ];
}

export function engineUpdateButtonLabel(u: EngineUpdateView, ch: EngineUpdateChannel, planning: boolean): string {
  if (planning) return 'Preparing upgrade plan…';
  if (isEngineJobActive(u.job)) return 'Upgrade in progress…';
  if (ch === 'release') {
    const r = u.channels.release;
    const tag = r.tag ?? (r.version ? `v${r.version}` : 'latest release');
    if (!r.available) return 'Release unavailable';
    return r.update_available ? `Review & update to ${tag}…` : `Review & reinstall ${tag}…`;
  }
  const m = u.channels.main;
  const label = m.short_commit ? `main (${m.short_commit})` : 'main';
  if (!m.available) return 'Main unavailable';
  return m.update_available === false ? `Review & reinstall ${label}…` : `Review & update to ${label}…`;
}

export function planVersionTransition(p: EngineCtlPlan): { from: string; to: string } {
  const fmt = (ver: string | null | undefined, commit: string | undefined, ref?: string) => {
    const v = ver ? (ver.startsWith('v') ? ver : `v${ver}`) : ref || 'unknown';
    const c = commit && commit !== 'unknown' ? ` (${commit.slice(0, 8)})` : '';
    return `${v}${c}`;
  };
  return {
    from: fmt(p.from.version, p.from.commit),
    to: fmt(p.to.version, p.to.commit, p.to.ref),
  };
}

export function engineJobSteps(j: EngineUpgradeJob): EngineJobStep[] {
  const wait = j.when.mode === 'idle';
  const s = j.state;
  const phase = (j.phase || '').toLowerCase();
  const inRestart = phase.includes('restart') || phase.includes('health') || phase.includes('verify') || phase.includes('start');
  const stepWait: EngineJobStep = {
    id: 'wait',
    label: wait ? 'Wait for idle' : 'Schedule restart',
    state: s === 'waiting' ? 'running' : s === 'cancelled' ? 'failed' : 'done',
    detail: s === 'waiting' ? j.waiting_for ?? 'Active requests finishing' : null,
  };
  const stepApply: EngineJobStep = {
    id: 'apply',
    label: 'Fetch & switch revision',
    state: s === 'waiting' ? 'todo' : s === 'acting' && !inRestart ? 'running' : s === 'done' || inRestart ? 'done' : 'failed',
    detail: s === 'acting' && !inRestart ? j.phase ?? null : j.upgrade?.venv === 'synced' ? 'venv synced' : null,
  };
  const stepVerify: EngineJobStep = {
    id: 'verify',
    label: 'Restart & verify health',
    state: s === 'done' ? 'done' : s === 'acting' && inRestart ? 'running' : s === 'failed' || s === 'lost' ? (inRestart || j.rolled_back ? 'failed' : 'todo') : 'todo',
    detail: s === 'acting' && inRestart ? j.phase ?? null : j.rolled_back ? `rolled back to ${j.rolled_back.commit.slice(0, 8)}` : null,
  };
  return [stepWait, stepApply, stepVerify];
}

export function engineJobSummary(j: EngineUpgradeJob): string {
  const target = j.upgrade?.version ? `v${j.upgrade.version.replace(/^v/, '')}` : j.upgrade?.ref || j.upgrade?.to_commit?.slice(0, 8) || 'target revision';
  if (j.state === 'waiting') return j.waiting_for ? `Waiting: ${j.waiting_for}` : `Waiting for active requests to finish before upgrading to ${target}…`;
  if (j.state === 'acting') return j.phase ? `Upgrading to ${target} (${j.phase})…` : `Upgrading TandemEngine to ${target}…`;
  if (j.state === 'done') return `TandemEngine updated to ${target}.`;
  const base = j.message || `TandemEngine upgrade ${j.state}.`;
  if (j.rolled_back) {
    return `${base} Automatically rolled back to ${j.rolled_back.commit.slice(0, 8)} (${j.rolled_back.healthy ? 'healthy' : 'unhealthy'}).`;
  }
  return base;
}

function shortDate(iso: string | null): string {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
}
