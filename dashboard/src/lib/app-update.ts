// Pure presentation helpers for one-click TandemApp self-updates (release or main).

import type { AppUpdateChannel, AppUpdateJob, AppUpdateView } from '../api/fleet';

export interface ChannelChoice {
  id: AppUpdateChannel;
  title: string;
  target: string;
  sub: string;
  badge: string | null;
  tone: 'ok' | 'warn' | 'muted';
  linkUrl: string | null;
  linkLabel: string | null;
  ready: boolean;
  whyNot: string | null;
  updateAvailable: boolean;
}

export function channelChoices(u: AppUpdateView): ChannelChoice[] {
  const r = u.channels.release;
  const m = u.channels.main;
  const relDate = shortDate(r.published_at);
  const mainDate = shortDate(m.committed_at);
  return [
    {
      id: 'release',
      title: 'Latest GitHub release',
      target: r.tag ?? (r.version ? `v${r.version}` : 'Unavailable'),
      sub: r.available
        ? [relDate ? `published ${relDate}` : '', r.has_sha256 ? 'SHA-256 verified · prebuilt dashboard' : 'missing checksum'].filter(Boolean).join(' · ')
        : 'No published release archive found yet.',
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
      sub: m.available
        ? [m.message ?? 'Latest commit on main', mainDate, m.node_version ? `Node ${m.node_version}` : ''].filter(Boolean).join(' · ')
        : 'Could not read the latest commit on main.',
      badge: m.available ? (m.update_available ? 'Newer commit' : 'Up to date') : 'Unavailable',
      tone: m.available ? (m.update_available ? 'warn' : 'ok') : 'muted',
      linkUrl: m.url,
      linkLabel: 'View commit',
      ready: m.ready,
      whyNot: m.why_not,
      updateAvailable: m.update_available,
    },
  ];
}

export function updateButtonLabel(u: AppUpdateView, channel: AppUpdateChannel, starting: boolean): string {
  if (starting) return 'Starting update…';
  if (u.job?.state === 'running') return `Updating to ${u.job.target_label}…`;
  if (channel === 'release') {
    const r = u.channels.release;
    const tag = r.tag ?? (r.version ? `v${r.version}` : 'latest release');
    if (!r.available) return 'Release unavailable';
    return r.update_available ? `Update to ${tag}` : `Install ${tag}`;
  }
  const m = u.channels.main;
  const label = m.short_commit ? `main (${m.short_commit})` : 'main';
  if (!m.available) return 'Main unavailable';
  return m.update_available ? `Update to ${label}` : `Reinstall ${label}`;
}

export function currentSummary(u: AppUpdateView): string {
  const v = u.current.version ? `v${u.current.version}` : 'unknown version';
  const c = u.current.short_commit ? ` (${u.current.short_commit})` : '';
  const layout =
    u.current.install_kind === 'release'
      ? 'release install'
      : u.current.install_kind === 'git'
        ? 'git checkout'
        : u.current.install_kind === 'container'
          ? 'container image'
          : 'Python package';
  return `TandemApp ${v}${c} · ${layout}`;
}

export function jobSummary(j: AppUpdateJob): string {
  if (j.state === 'running') {
    const cur = j.steps.find((s) => s.state === 'running');
    return cur ? `${cur.label}${cur.detail ? ` — ${cur.detail}` : ''}…` : `Updating to ${j.target_label}…`;
  }
  if (j.state === 'done') {
    const target = j.installed_version ? `v${j.installed_version}` : j.target_label;
    return j.restart_required
      ? `Staged ${target}. Restart TandemApp to load the new version.`
      : `Updated to ${target}.`;
  }
  const msg = j.error?.message ?? 'Update failed.';
  return j.rolled_back ? `${msg} Previous version restored.` : msg;
}

function shortDate(iso: string | null): string {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
}
