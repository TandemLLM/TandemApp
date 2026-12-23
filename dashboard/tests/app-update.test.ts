import { describe, expect, it } from 'vitest';
import type { AppUpdateView } from '../src/api/fleet';
import { channelChoices, currentSummary, jobSummary, updateButtonLabel } from '../src/lib/app-update';

function sampleView(overrides: Partial<AppUpdateView> = {}): AppUpdateView {
  return {
    contract_version: '1.0',
    repo: 'TandemLLM/TandemApp',
    channel: 'release',
    current: {
      version: '0.20.0',
      commit: '3996dfe100000000000000000000000000000000',
      short_commit: '3996dfe1',
      bundle_sha256: 'a'.repeat(64),
      install_kind: 'release',
      service_manager: 'systemd',
      unit: 'tandem-app.service',
      git_dirty: false,
      can_self_update: true,
      why_not: null,
    },
    channels: {
      release: {
        available: true,
        version: '0.21.0',
        tag: 'v0.21.0',
        published_at: '2026-12-23T12:00:00Z',
        notes_url: 'https://github.com/TandemLLM/TandemApp/releases/tag/v0.21.0',
        asset_name: 'tandemapp-0.21.0.tar.gz',
        has_sha256: true,
        update_available: true,
        ready: true,
        why_not: null,
      },
      main: {
        available: true,
        commit: '4b7c9e1200000000000000000000000000000000',
        short_commit: '4b7c9e12',
        committed_at: '2026-12-23T14:00:00Z',
        message: 'Add one-click updater',
        url: 'https://github.com/TandemLLM/TandemApp/commit/4b7c9e12',
        update_available: true,
        ready: true,
        needs_node: true,
        node_version: '22.14.0',
        why_not: null,
      },
    },
    checked_at: 1800200000,
    check_error: null,
    job: null,
    ...overrides,
  };
}

describe('one-click TandemApp self-update helpers', () => {
  it('builds release and main channel cards with availability badges', () => {
    const v = sampleView();
    const cs = channelChoices(v);
    expect(cs.map((c) => c.id)).toEqual(['release', 'main']);
    expect(cs[0].target).toBe('v0.21.0');
    expect(cs[0].badge).toBe('Update available');
    expect(cs[0].ready).toBe(true);
    expect(cs[1].target).toBe('main · 4b7c9e12');
    expect(cs[1].badge).toBe('Newer commit');
    expect(cs[1].ready).toBe(true);
  });

  it('computes accurate 1-click button labels for release and main', () => {
    const v = sampleView();
    expect(updateButtonLabel(v, 'release', false)).toBe('Update to v0.21.0');
    expect(updateButtonLabel(v, 'main', false)).toBe('Update to main (4b7c9e12)');
    expect(updateButtonLabel(v, 'release', true)).toBe('Starting update…');

    const upToDate = sampleView({
      channels: {
        ...v.channels,
        release: { ...v.channels.release, update_available: false },
        main: { ...v.channels.main, update_available: false },
      },
    });
    expect(updateButtonLabel(upToDate, 'release', false)).toBe('Install v0.21.0');
    expect(updateButtonLabel(upToDate, 'main', false)).toBe('Reinstall main (4b7c9e12)');
  });

  it('summarizes current installation layout and job states including rollback', () => {
    const v = sampleView();
    expect(currentSummary(v)).toBe('TandemApp v0.20.0 (3996dfe1) · release install');
    expect(
      jobSummary({
        id: 'j1',
        state: 'failed',
        channel: 'release',
        repo: 'TandemLLM/TandemApp',
        target_label: 'v0.21.0',
        target_version: '0.21.0',
        target_commit: null,
        from_version: '0.20.0',
        from_commit: null,
        by: 'admin',
        started_at: 1,
        updated_at: 2,
        ended_at: 3,
        rolled_back: true,
        restart_required: false,
        installed_version: null,
        installed_commit: null,
        steps: [],
        log: [],
        error: { type: 'health_failed', message: 'New release failed /health.' },
      }),
    ).toContain('Previous version restored');
  });
});
