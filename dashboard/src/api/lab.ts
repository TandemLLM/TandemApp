// The TandemLLM Lab's API: the app's management API (/v1/dashboard/lab) and the shapes it answers.
// Writes carry the session's CSRF header automatically (lib/csrf.ts wraps fetch).

import { request } from './client';

export interface LabTestResult {
  /** passed | failed | not run */
  status?: string;
  command?: string;
  code?: number | null;
  output?: string;
  reason?: string;
  seconds?: number;
}

export interface LabPlugin {
  id: string;
  name: string;
  version: string;
  summary: string;
  kind: string;
  reload: string;
  enabled: boolean;
  installed_at: string;
  source: string;
  files: string[];
  requires: string[];
  /** the plugins the manifest says this one needs, enabled first */
  needs?: string[];
  stack_commit: string;
  panel: boolean;
  /** `[ui] element`: the one custom element the panel registers (lab-<lower-kebab-case>) */
  ui_element: string;
  /** the last check found a newer version of this plugin */
  update_available: boolean;
  /** the newest version the last check found; empty when unknown */
  latest_version: string;
  /** ISO time of the last check for a newer version; empty when never checked */
  last_checked: string;
  has_patch: boolean;
  has_ext: boolean;
  has_app: boolean;
  env?: string[];
  /** the declared knobs' values, and whether they are in the engine's effective environment */
  knobs?: Record<string, string>;
  env_ok?: boolean | null;
  missing?: string[];
  /** tests.verify after the last enable: true/false, null when not run (e.g. disabled) */
  verify_ok?: boolean | null;
  verify?: LabTestResult | null;
  unit?: { status?: string; command?: string; code?: number | null } | null;
  error?: string;
}

export interface LabPaper {
  title?: string;
  url?: string;
  authors?: string;
  license?: string;
}

export interface LabSkill {
  name: string;
  description: string;
  path?: string;
}

export interface LabAuditLine {
  ts: string;
  actor: string;
  action: string;
  id: string;
  version: string;
  outcome: string;
  [k: string]: unknown;
}

export interface LabDetail {
  plugin: LabPlugin;
  manifest: Record<string, unknown>;
  readme: string;
  credits: string;
  paper: LabPaper | null;
  skills: LabSkill[];
  files: string[];
  audit: LabAuditLine[];
  tests?: { unit: LabTestResult; verify: LabTestResult };
  stack_commit: string;
  requires: string[];
}

export interface LabRegistryEntry {
  id: string;
  name?: string;
  version?: string;
  kind?: string;
  reload?: string;
  summary?: string;
  authors?: string[];
  license?: string;
  homepage?: string;
  paper?: LabPaper;
  url?: string;
  repo?: string;
  source?: string;
  ref?: string;
  subdir?: string;
  [k: string]: unknown;
}

export interface LabRegistry {
  plugins: LabRegistryEntry[];
  fetched_at?: string;
  cached?: boolean;
  error?: string;
  source?: string;
}

export interface LabEnginePlugin {
  id: string;
  version?: string;
  kind?: string;
  reload?: string;
  enabled?: boolean;
  hot?: boolean;
  loaded?: boolean;
  routes?: string[];
  errors?: Record<string, number>;
  health?: Record<string, unknown>;
  load_error?: string | null;
}

export interface LabEngineStatus {
  backend: { id: string; label: string; url: string };
  status: {
    lab?: string;
    ext_api?: string;
    safe_mode?: boolean;
    state_error?: string | null;
    plugins?: LabEnginePlugin[];
    [k: string]: unknown;
  } | null;
  /** false when the engine answers but has no Lab host: a state, not an error */
  lab_host?: boolean;
  note?: string;
  host_on: boolean;
  config: LabConfig;
  safe_mode: boolean;
}

export interface LabConfig {
  engine_repo: string;
  engine_unit: string;
  backend_id: string;
  /** an executable interpreter file; runs tests.unit / tests.verify (CPU only) */
  engine_python?: string;
}

export interface LabList {
  plugins: LabPlugin[];
  epoch: string;
  lab_dir: string;
}

/** `POST /v1/dashboard/lab/plugins/<id>/update`: the plugin replaced by the version the registry has */
export interface LabUpdateResult {
  ok: boolean;
  plugin: LabPlugin;
  updated_from: string;
  updated_to: string;
}

/** `POST /v1/dashboard/lab/updates/check` (runs the check now) and `GET /v1/dashboard/lab/updates`
 *  (the last check's result, no network): the newer version of each plugin that has one */
export interface LabUpdates {
  checked_at: string;
  updates: Record<string, string>;
}

export interface LabResult {
  ok?: boolean;
  id?: string;
  enabled?: boolean;
  restarted?: boolean;
  reload?: string;
  loaded?: boolean | null;
  env_ok?: boolean | null;
  knobs?: Record<string, string>;
  effective?: Record<string, string | null> | null;
  missing?: string[];
  verify_ok?: boolean | null;
  verify?: LabTestResult;
  tests?: { unit: LabTestResult; verify: LabTestResult };
  requires?: string[];
  stack_commit?: string;
  disabled?: string[];
  host_changed?: boolean;
  uninstalled?: string;
  message?: string;
  [k: string]: unknown;
}

const P = '/v1/dashboard/lab';
const send = (method: string, body?: unknown): RequestInit => ({
  method,
  headers: { 'Content-Type': 'application/json' },
  ...(body === undefined ? {} : { body: JSON.stringify(body) }),
});

export const labApi = {
  plugins: () => request<LabList>(`${P}/plugins`),
  plugin: (id: string) => request<LabDetail>(`${P}/plugins/${encodeURIComponent(id)}`),
  registry: () => request<LabRegistry>(`${P}/registry`),
  engine: () => request<LabEngineStatus>(`${P}/engine`),
  install: (body: { url: string; ref?: string; subdir?: string }) => request<LabResult>(`${P}/install`, send('POST', body)),
  enable: (id: string, confirmRestart = false) =>
    request<LabResult>(`${P}/plugins/${encodeURIComponent(id)}/enable`, send('POST', { confirm_restart: confirmRestart })),
  disable: (id: string, confirmRestart = false, cascade = false) =>
    request<LabResult>(`${P}/plugins/${encodeURIComponent(id)}/disable`, send('POST', { confirm_restart: confirmRestart, ...(cascade ? { cascade: true } : {}) })),
  uninstall: (id: string) => request<LabResult>(`${P}/plugins/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  config: (body: LabConfig) => request<{ config: LabConfig }>(`${P}/config`, send('POST', body)),
  /** the plugin must be disabled (409 `enabled` otherwise) */
  update: (id: string) => request<LabUpdateResult>(`${P}/plugins/${encodeURIComponent(id)}/update`, send('POST', {})),
  /** ask the registry for newer versions now */
  checkUpdates: () => request<LabUpdates>(`${P}/updates/check`, send('POST', {})),
  /** the last check's result, without asking the registry */
  updates: () => request<LabUpdates>(`${P}/updates`),
};

/** Where the page asks for a plugin's panel: the sandbox document `/dashboard/lab/<id>/frame`
 *  (embedded as an iframe) and its full-page form `/dashboard/lab/<id>/page`. The page itself
 *  never loads a plugin's files: the bridge in the frame imports the panel module. */
export const LAB_PANEL_BASE = '/dashboard/lab';
/** The engine routes a panel may reach, through the page: `/v1/engine/lab/<id>/…` */
export const LAB_RELAY_BASE = '/v1/engine/lab';
