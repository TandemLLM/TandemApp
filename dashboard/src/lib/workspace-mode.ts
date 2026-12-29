// Workspace mode: cleanly separates the everyday Local / Home workspace (1–8 local DGX Sparks or
// GPU rigs) from the full Datacenter operations console, without removing any Datacenter feature.

import type { Section } from './menu';

export type WorkspaceMode = 'home' | 'datacenter';

const KEY = 'tandem.workspaceMode';

/** Sections reachable inside Local / Home mode (6 flat sidebar items; Health shares Events & Health). */
export const HOME_SECTIONS: ReadonlySet<Section> = new Set<Section>([
  'overview',
  'chat',
  'models',
  'sparks',
  'events',
  'health',
  'app',
]);

let cached: WorkspaceMode | null = null;
const listeners = new Set<(m: WorkspaceMode) => void>();

function readStored(): WorkspaceMode {
  try {
    const v = typeof localStorage !== 'undefined' ? localStorage.getItem(KEY) : null;
    if (v === 'datacenter' || v === 'home') return v;
  } catch {
    /* private mode or test env without storage */
  }
  return 'home';
}

export function getWorkspaceMode(): WorkspaceMode {
  if (cached === null) cached = readStored();
  return cached;
}

export function setWorkspaceMode(next: WorkspaceMode): WorkspaceMode {
  cached = next;
  try {
    if (typeof localStorage !== 'undefined') localStorage.setItem(KEY, next);
  } catch {
    /* ignore */
  }
  for (const fn of listeners) fn(next);
  return next;
}

export function onWorkspaceMode(fn: (m: WorkspaceMode) => void): () => void {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

export function isHomeSection(s: Section): boolean {
  return HOME_SECTIONS.has(s);
}

/** Reset in-memory cache (for tests). */
export function resetWorkspaceModeForTests(): void {
  cached = null;
}
