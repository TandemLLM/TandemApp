// The fleet API of TandemApp's controller (contracts/fleet-v1, SRV-723, SRV-725, SRV-727,
// SRV-729, SRV-731, VIS-246, VIS-248, VIS-250, VIS-252): the Sparks, the links between them, the deployments,
// per-node metric series, each node's newest sample, the controller's host, memory, events, alerts,
// rules, the node actions, the saved window layouts, discovery and the Add Spark wizard's session;
// SRV-731: the deployment records and their actions, the placement planner and the weights across
// the fleet. Times are Unix seconds. The controller sends every metric per node; the page
// computes Total, Stacked, Lines, Split and Table itself (charts/modes.ts), so one answer serves
// every chart mode.

import { apiBase, request } from './client';

export const FLEET_CONTRACT = '1.0';

export type NodeStatus = 'up' | 'draining' | 'off' | 'alert';
/** `ssh`: an engine host with no TandemNode, controlled over SSH (SRV-829) */
export type Transport = 'lan' | 'tunnel' | 'ssh';

/** What a node's agent read about the box. A field the probe could not read is null, never guessed. */
export interface NodeInventory {
  serial: string | null;
  os: string | null;
  kernel: string | null;
  driver: string | null;
  cuda: string | null;
  cx7: string | null;
  disk: string | null;
  nics: string | null;
}

export interface NodeCapability {
  available: boolean;
  via?: string | null;
  reason?: string | null;
  recovery?: string | null;
}

export interface NodeOperationalEngine {
  backend: string;
  address: string | null;
  port: number | null;
  http: string;
  control: 'agent' | 'local' | 'ssh' | 'none' | string;
  management: 'managed' | 'external' | 'unknown' | string;
  setup: 'available' | 'unavailable' | string;
  reason: string | null;
}

export interface NodeOperational {
  location: 'controller' | 'remote' | 'virtual' | 'unknown' | string;
  resource_type: 'local_spark' | 'spark' | 'ssh_engine_host' | string;
  telemetry: { via: 'agent' | 'process' | 'none' | string; state: 'available' | 'unavailable' | string };
  agent: { state: string; address: string | null; port: number | null; reason?: string | null };
  maintenance: { state: 'active' | 'draining' | 'drained' | string; inflight: number };
  engines: NodeOperationalEngine[];
  duplicate_of: string | null;
}

export type FleetReadiness = 'healthy' | 'idle' | 'setup_required' | 'unknown' | 'degraded' | 'maintenance' | 'restarting' | 'unavailable';

export interface FleetSummary {
  contract_version: string;
  controller: 'online';
  readiness: FleetReadiness;
  deployments: { expected: number; serving: number; degraded: number; stopped: number };
  members: { eligible: number; total: number; drained: number };
  alerts: { active: number; unacked_errors: number };
  duplicates: number;
  primary_reason: string | null;
  primary_target: string | null;
  checked_at: number;
}

export interface DiagnosticsBundle {
  format_version: string;
  generated_at: number;
  incident_id: string;
  versions: Record<string, string>;
  summary: Partial<FleetSummary>;
  targets: unknown[];
  deployments: unknown[];
  findings: { target: string; code: string; severity: string; sentence: string; fix: string; caused_by?: string[]; blocks?: string[] }[];
  alerts: unknown[];
  recent_events: unknown[];
  logs: unknown[];
  collection_errors: { section: string; error: string }[];
  redactions: Record<string, number>;
  user_note: string;
  markdown: string;
}

export interface FleetNode {
  id: string;
  alias: string;
  /** identity colour 1..8: 1..4 are --n1..--n4, 5..8 the same hues hollow and dashed */
  colour: number;
  icon: 'desk' | 'cloud' | 'rack';
  tags: string[];
  /** `backend` (SRV-749): a server reached by URL with no TandemNode on its host; `backend` says more */
  class: 'spark' | 'backend';
  backend?: BackendMember;
  hw: string;
  dmi: string;
  owned: boolean;
  transport: Transport;
  /** how the controller reaches the node's agent (host:port) */
  address: string;
  version: string;
  status: NodeStatus;
  status_text: string;
  /** paired at */
  since: number;
  lease_end: number | null;
  cost_per_hour: number | null;
  inventory: NodeInventory;
  inventory_source?: 'agent' | 'process' | 'none';
  operational?: NodeOperational;
  capabilities?: Record<string, NodeCapability>;
  pairing: NodePairing;
  /** maintenance (VIS-250): no new requests through the gateway; null when the node takes them */
  drain: NodeDrain | null;
}

/** SRV-749: the backend behind a member of class `backend`. Never its API key. */
export interface BackendMember {
  id: string;
  kind: string;
  cloud: boolean;
  url: string;
  key_set: boolean;
  state: 'up' | 'down' | 'key_rejected' | 'unknown' | 'disabled';
  error: string | null;
  latency_ms: number | null;
  models: string[];
  routes: string[];
  /** its own metrics page, or what the gateway measured (requests in flight and TTFT only) */
  figures: 'own' | 'gateway';
  engine_api: { engine_api: string; assumed: boolean; ok: boolean; why: string | null } | null;
}

/** a member with a machine TandemNode reads: a Spark, not a backend by URL */
export const isSpark = (n: { class?: string }) => n.class !== 'backend';
export const sparksOf = <T extends { class?: string }>(ns: readonly T[] | null | undefined): T[] => (ns ?? []).filter(isSpark);
/** what a list of members is called: Sparks, or members once a backend is among them */
export const membersWord = (ns: readonly { class?: string }[], n = ns.length) => `${ns.every(isSpark) ? 'Spark' : 'member'}${n === 1 ? '' : 's'}`;
/** a member's own page: a Spark's sheet, or the Backends screen for a backend */
export const memberHref = (n: { id: string; class?: string }) => (isSpark(n) ? `#/sparks/${encodeURIComponent(n.id)}` : '#/api/backends');
/** SRV-749: what a page says where a backend has no machine figures */
export const NO_FIGURES = 'No host figures: no TandemNode runs on this backend’s host.';

/** A drained node: `draining` while requests are in flight, `drained` once none are. */
export interface NodeDrain {
  state: 'draining' | 'drained';
  since: number;
  by: string | null;
  inflight: number;
}

export const NODE_ACTIONS = ['drain', 'undrain', 'start-engine', 'stop-engine', 'restart-engine', 'reboot', 'update', 'forget', 'release-lease'] as const;
export type NodeAction = (typeof NODE_ACTIONS)[number];

/** A job the node's agent runs for an action (an engine's restart, a reboot, an update). */
export interface AgentJob {
  id?: string;
  action?: string;
  state?: 'running' | 'done' | 'failed';
  simulated?: boolean;
  started_at?: number;
  ended_at?: number | null;
  message?: string | null;
  [k: string]: unknown;
}

/** What an action would do, said before it is done (GET /v1/fleet/nodes/{id}/actions/{action}). */
export interface ActionPlan {
  contract_version: string;
  node: string;
  action: NodeAction;
  title: string;
  allowed: boolean;
  /** why it may not run here; null when it may */
  blocked: string | null;
  /** it stops or removes something: the POST needs `confirm` */
  destructive: boolean;
  impact: string[];
  removes: string[];
  keeps: string[];
  /** restart-engine: the node's engines, the one to restart first */
  engines: { id: string; kind: string | null; port: number | null; managed: boolean; state: string | null; job: AgentJob | null }[];
  job: AgentJob | null;
  /** single use until `expires_at` */
  confirm: string | null;
  expires_at: number | null;
}

export interface ActionResult {
  contract_version: string;
  node: string;
  action: NodeAction;
  state: 'done' | 'running';
  text: string;
  job: AgentJob | null;
  at: number;
}

export interface LinkTest {
  contract_version: string;
  link: FleetLink;
  result: {
    rtt: { n: number; min_ms: number; median_ms: number; p90_ms: number } | null;
    bandwidth: { gbps?: number; bytes?: number; streams?: number; s?: number; error?: string };
    notes: string[];
  };
}

/** How the controller trusts a node (SEC-4): its own machine, a pinned certificate from pairing by
 *  code or SSH once, or a record not paired yet. */
export interface NodePairing {
  state: 'local' | 'paired' | 'unpaired';
  via: 'code' | 'ssh' | null;
  /** SHA-256 of the node's pinned certificate, hex */
  fingerprint: string | null;
  paired_at: number | null;
  /** the SSH host key (SHA256:...) an SSH pairing confirmed */
  host_key: string | null;
}

/** POST /v1/fleet/pair: the 6-digit code `tandem node pair` shows on the node. */
export interface PairByCode {
  address: string;
  code: string;
  /** the pairing window's port, default the agent's port + 1 */
  port?: number;
}

/** POST /v1/fleet/pair/ssh: a password or a key for this call only; neither uses the controller
 *  host's ssh agent and keys. */
export interface PairBySsh {
  host: string;
  user: string;
  port?: number;
  password?: string;
  key?: string;
  /** a private key file on the controller's machine (the ssh line's -i) */
  key_file?: string;
  /** the jump hosts in order (the ssh line's -J) */
  jumps?: { user: string | null; host: string; port: number }[];
  /** a rented or remote node: reached through an SSH tunnel to its loopback */
  tunnel?: boolean;
  /** the host key fingerprint the user confirmed */
  host_key?: string;
  takeover?: boolean;
}

export interface HostKey {
  contract_version: string;
  host: string;
  port: number;
  type: string;
  fingerprint: string;
  known: 'new' | 'same' | 'changed';
  stored: string | null;
}

export interface Released {
  contract_version: string;
  id: string;
  node: 'unpinned' | 'unreachable' | 'refused' | 'not_paired';
}

export interface TrustAudit {
  t: number;
  action: 'pair' | 'takeover' | 'release' | 'forget';
  node: string;
  who: string;
  via: string | null;
  fingerprint: string | null;
  detail: string;
}

export interface FleetTrust {
  contract_version: string;
  controller: { id: string; name: string; fingerprint: string; since: number };
  audit: TrustAudit[];
}

export interface FleetSession {
  contract_version: string;
  password_set: boolean;
  authenticated: boolean;
  expires_at: string | null;
}

/** What the user sets on a node (PATCH /v1/fleet/nodes/{id}): any of these; an alias or a colour
 *  another node has is refused. */
export interface NodePatch {
  alias?: string;
  colour?: number;
  icon?: FleetNode['icon'];
  tags?: string[];
}

export type LinkKind = 'lan' | 'wan' | 'fabric';
export type LinkState = 'up' | 'degraded' | 'down';

export interface FleetLink {
  id: string;
  /** a node id or an infra id (topology `infra[]`) */
  a: string;
  b: string;
  kind: LinkKind;
  speed: string;
  rtt_ms: number | null;
  mtu: number | null;
  state: LinkState;
  note: string | null;
  /** the last link test (B4): `gbps` null when the bandwidth part failed (`note` says why) */
  test?: { gbps: number | null; at: number; rtt_ms?: number | null; note?: string | null };
  roce?: 'on' | 'off';
  /** logical interfaces up of those the port has (a fabric port on one interface runs at half) */
  interfaces?: { up: number; total: number };
  port?: string;
}

export interface InfraItem {
  id: string;
  kind: 'host' | 'lan' | 'internet' | 'gateway' | 'switch';
  label: string;
}

export type DeploymentType = 'single' | 'replicas' | 'split' | 'role';
export type DeploymentStatus = 'serving' | 'starting' | 'degraded' | 'down' | 'stopped';

export interface DeploymentStage {
  node: string;
  layers: string;
  gib: number;
}

/** SRV-817: one stage's side of a Split's cut on its node; every figure is computed from the
 *  engine's estimate unless its part's basis is `margin` (the planner's slot margin) */
export interface SplitSide {
  node: string;
  alias: string;
  role: 'front' | 'tail';
  /** LO:HI */
  layers: string;
  need_gib: number;
  estimate_gib?: number;
  margin_gib?: number;
  budget_gib: number;
  headroom_gib: number;
  fits: boolean;
  slot_gib?: number;
  table?: boolean;
  parts: { id: string; gib: number; basis: string }[];
  disk: { pack_gib: number | null; cache_gib: number | null; free_gib: number | null };
}
export type SplitPhase = 'stopped' | 'starting-front' | 'starting-tail' | 'linked' | 'degraded' | 'partial' | 'stopping' | 'down';
export interface SplitLink {
  kind: 'fabric' | 'lan' | 'loopback' | 'given';
  listen: string;
  peer: string;
  front_iface?: string | null;
  tail_iface?: string | null;
  /** a LAN or hand-given pair: the data link is neither signed nor encrypted after its handshake */
  warn: string | null;
  /** a deployment's link now */
  state?: 'up' | 'down' | 'unknown';
  epoch?: number | null;
  reason?: string | null;
  transport?: string | null;
}
/** SRV-817: the plan of a Split (POST /v1/fleet/placement), kept in its record */
export interface SplitPlan {
  cut: number;
  layers: number;
  family?: string | null;
  rule: string;
  why?: string;
  window?: number;
  slots?: number;
  shape: Record<string, unknown>;
  margin: { slot_factor: number; text: string };
  front: SplitSide;
  tail: SplitSide;
  headroom_gib?: number;
  carry_bytes_per_row?: number | null;
  table_on?: string | null;
  candidates: { cut: number; front_gib: number; tail_gib: number; headroom_gib: number; fits: boolean; chosen: boolean; why: string | null }[];
  computed: boolean;
  /** what a split of this family was measured to cost on a GPU; every other number is computed */
  measured: Record<string, unknown>[];
  notes?: string[];
  link: SplitLink;
  built?: boolean;
  phase?: SplitPhase;
}
/** a Split's stage on a member: the plan's role and layers, and its engine's stage block now */
export interface MemberStage {
  role: 'front' | 'tail';
  layers: string | null;
  need_gib: number | null;
  budget_gib?: number | null;
  runs: boolean;
  link: 'up' | 'down' | null;
  epoch: number | null;
  reason: string | null;
  transport?: string | null;
  identity?: string | null;
}

export interface FleetDeployment {
  id: string;
  name: string;
  model: string;
  pack: string;
  type: DeploymentType;
  members: string[];
  /** a Split's stages: the front's, then the tail's */
  stages?: DeploymentStage[];
  /** SRV-817: a Split's plan with its phase and link now */
  split?: SplitPlan;
  /** the model id clients send to the one API */
  api_id: string;
  /** context window, tokens */
  ctx: number;
  status: DeploymentStatus;
  status_text: string;
  /** a Role's main deployment and what the role does */
  role_of?: string;
  role?: string;
  warn?: string;
  /** SRV-731: a record (false: a Single derived from what an engine serves that no record covers) */
  record?: boolean;
  /** SRV-731: what the record says should be */
  state?: 'serving' | 'stopped';
  /** SRV-731: TandemNode starts and stops every member's engine */
  managed?: boolean;
  member_states?: DeploymentMember[];
  /** SRV-731: the record's last start, stop or move */
  job?: DeploymentJobShort | null;
  /** SRV-731: a Replicas' conversation key: root keeps a chat and its workers on one member */
  affinity?: 'root' | 'own';
}

export type MemberState = 'serving' | 'starting' | 'down' | 'draining' | 'leaving' | 'mismatch' | 'off' | 'gone' | 'waiting';
export interface DeploymentMember {
  node: string;
  alias: string;
  engine: string | null;
  /** the backend through which the gateway reaches the member's engine */
  backend: string | null;
  /** the id that backend serves the model under */
  model: string;
  managed: boolean;
  control?: 'agent' | 'local' | 'ssh' | 'none';
  maintenance?: 'active' | 'draining' | 'drained';
  engine_state?: string;
  state: MemberState;
  text: string;
  /** takes requests now (only `serving` does) */
  routable: boolean;
  stage?: MemberStage;
}

export type DeploymentAction = 'start' | 'stop' | 'move';
export type DeployJobState = 'running' | 'done' | 'failed';
export interface DeploymentJobShort {
  id: string;
  action: DeploymentAction;
  state: DeployJobState;
  started_at: number;
  ended_at: number | null;
  text: string;
  error: { type: string; message: string } | null;
}
export interface DeploymentJob {
  id: string;
  kind: 'deploy';
  deployment: string;
  action: DeploymentAction;
  state: DeployJobState;
  by: string;
  started_at: number;
  ended_at: number | null;
  steps: { node: string; alias: string; phase: 'start' | 'warm' | 'serving' | 'stop' | 'stopped' | 'kept' | 'failed'; text: string }[];
  log: { t: number; text: string }[];
  error: { type: string; message: string } | null;
  from: string | null;
  to: string | null;
}
export interface DeploymentJobView {
  contract_version: string;
  deployment: string;
  action: DeploymentAction;
  state: DeployJobState;
  job: DeploymentJob;
}
/** POST /v1/fleet/deployments: a member is a node id or {node, engine?, model?} */
export interface DeploymentNew {
  model: string;
  type: DeploymentType;
  members: (string | { node: string; engine?: string; model?: string })[];
  pack?: string;
  name?: string;
  id?: string;
  api_id?: string;
  ctx?: number;
  stages?: DeploymentStage[];
  split?: SplitPlan;
  role?: string;
  role_of?: string;
  affinity?: 'root' | 'own';
  state?: 'serving' | 'stopped';
}
export type DeploymentPatch = Partial<Pick<DeploymentNew, 'name' | 'api_id' | 'ctx' | 'pack' | 'type' | 'members' | 'stages' | 'role' | 'role_of' | 'affinity'>>;
export interface DeploymentPlan {
  contract_version: string;
  deployment: string;
  action: DeploymentAction;
  title: string;
  allowed: boolean;
  blocked: string | null;
  destructive: boolean;
  impact: string[];
  keeps: string[];
  /** single use, five minutes: a stop's and a move's POST needs it */
  confirm: string | null;
  expires_at: number | null;
  job: DeploymentJobShort | null;
  from: string | null;
  to: string | null;
  engine?: string;
}

/** POST /v1/fleet/placement: a Setup Guide model and pack, the context a lane holds; `nodes`: a
 *  Split's front node, then its tail's (without it every node is planned); `split` asks for a
 *  Split's plan (true: every default) */
export interface PlacementRequest {
  requires?: ('vision' | 'speculation' | 'graphs')[];
  generations?: Record<string, string>;
  inspect_capabilities?: boolean;
  model: string;
  pack: string;
  ctx: number;
  slots?: number;
  nodes?: string[];
  split?: boolean | Record<string, unknown>;
}
export interface PlacementNode {
  capability_reason?: string;
  capabilities?: {
    features: Record<'vision' | 'speculation' | 'graphs', boolean | null>;
    generation: string | null;
    backend: string | null;
    pool: string | null;
  };
  node: string;
  alias: string;
  status: string;
  version: string | null;
  transport: string;
  fits: boolean;
  /** the new engine's own parts: the estimate's total less the OS, GiB */
  need_gib: number | null;
  /** MemAvailable now, GiB */
  free_gib: number | null;
  budget_gib: number | null;
  total_gib: number | null;
  /** serves something now: the new engine must fit beside it */
  serving: boolean;
  /** engine: its Setup Guide's estimate; agent: the agent's own; process: the controller's machine */
  source: 'engine' | 'agent' | 'process' | 'none';
  /** why it does not fit ("needs 98 GiB, Gold has 61 free") */
  reason: string | null;
  parts: { id: string; label: string; gib: number }[];
}
export interface PlacementType {
  type: DeploymentType;
  allowed: boolean;
  built: boolean;
  nodes: string[];
  reason: string | null;
  warn: string | null;
  stages: DeploymentStage[];
  /** SRV-817: an allowed Split's plan */
  split?: SplitPlan;
}
export interface Placement {
  contract_version: string;
  model: string;
  pack: string;
  ctx: number;
  slots: number;
  nodes: PlacementNode[];
  types: PlacementType[];
}

export interface WeightsCopyJob {
  id: string;
  kind: 'weights';
  state: 'running' | 'done' | 'failed' | 'stopped';
  from: string;
  to: string;
  from_alias: string;
  to_alias: string;
  profile: string;
  /** direct: the source's agent pushes to the receiver's; relay: through the controller */
  via: 'direct' | 'relay';
  via_why: string;
  by: string;
  started_at: number;
  ended_at: number | null;
  bytes_total: number | null;
  bytes_done: number;
  files_total: number | null;
  files_done: number;
  rate_gbps: number | null;
  content_id: { source: string | null; expected: string | null; copy: string | null };
  /** the copy's content id is the source's (or its hashes') */
  verified: boolean;
  log: { t: number; text: string }[];
  error: { type: string; message: string } | null;
}
export interface WeightsOnNode {
  node: string;
  present: boolean;
  source: 'setup' | 'store';
  dir: string | null;
  bytes: number | null;
  gib: number | null;
  content_id: string | null;
  /** a copy arriving there now: its job id */
  copy: string | null;
}
export interface WeightsMatrix {
  contract_version: string;
  nodes: { node: string; alias: string; status: string; store: string | null; free_gib: number | null; note: string | null }[];
  packs: { profile: string; model: string | null; nodes: WeightsOnNode[]; same: boolean }[];
  copies: WeightsCopyJob[];
}
export interface WeightsPlan {
  contract_version: string;
  node: string;
  profile: string;
  title: string;
  allowed: boolean;
  blocked: string | null;
  impact: string[];
  keeps: string[];
  bytes: number | null;
  confirm: string | null;
  expires_at: number | null;
}

/** VIS-252: GET /v1/fleet/nodes/{id}/setup-confirm/{route}: what a write of that node's Setup Guide
 *  does there, whether it may, and the confirm its POST through the relay sends as ?confirm= */
export type SetupWrite = 'apply' | 'remove' | 'reset' | 'assistant/load' | `jobs/${string}/retry`;
export interface SetupConfirm {
  contract_version: string;
  node: string;
  route: string;
  title: string;
  allowed: boolean;
  blocked: string | null;
  impact: string[];
  keeps: string[];
  confirm: string | null;
  expires_at: number | null;
}

export interface TopologyGroup {
  deployment: string;
  type: DeploymentType;
  members: string[];
}

export interface FleetTopology {
  contract_version: string;
  host: { name: string; address: string; api_url: string; may_sleep: boolean };
  infra: InfraItem[];
  nodes: FleetNode[];
  links: FleetLink[];
  /** the deployments drawn as hulls over their members */
  groups: TopologyGroup[];
}

export type Agg = 'sum' | 'mean' | 'max' | 'maxmean';
export type MetricKey = 'tps' | 'req' | 'ttft' | 'gpu' | 'power' | 'temp' | 'sm' | 'memclk' | 'mem' | 'cpu' | 'disk' | 'lan' | 'fabric' | 'rtt';
export type Range = '5m' | '1h' | '6h' | '24h' | '7d' | '30d';

export interface MetricInfo {
  label: string;
  unit: string;
  /** how nodes combine in Total: tok/s and power add up, temperatures show max and mean */
  agg: Agg;
  decimals: number;
  /** a fixed axis top (percentages) */
  max?: number;
}

/** Every metric the fleet reports per node (concept §5), with how it aggregates. */
export const METRICS: Record<MetricKey, MetricInfo> = {
  tps: { label: 'Decode', unit: 'tok/s', agg: 'sum', decimals: 0 },
  req: { label: 'Active requests', unit: 'req', agg: 'sum', decimals: 0 },
  ttft: { label: 'TTFT p50', unit: 'ms', agg: 'mean', decimals: 0 },
  gpu: { label: 'GPU utilisation', unit: '%', agg: 'mean', decimals: 0, max: 100 },
  power: { label: 'Power', unit: 'W', agg: 'sum', decimals: 0 },
  temp: { label: 'GPU temperature', unit: '°C', agg: 'maxmean', decimals: 0 },
  sm: { label: 'SM clock', unit: 'MHz', agg: 'mean', decimals: 0 },
  memclk: { label: 'Memory clock', unit: 'MHz', agg: 'mean', decimals: 0 },
  mem: { label: 'Unified memory used', unit: 'GiB', agg: 'sum', decimals: 1 },
  cpu: { label: 'CPU', unit: '%', agg: 'mean', decimals: 0, max: 100 },
  disk: { label: 'Disk read + write', unit: 'MB/s', agg: 'sum', decimals: 0 },
  lan: { label: 'LAN rx + tx', unit: 'MB/s', agg: 'sum', decimals: 1 },
  fabric: { label: 'Fabric rx + tx', unit: 'Gb/s', agg: 'sum', decimals: 1 },
  rtt: { label: 'RTT from the controller', unit: 'ms', agg: 'max', decimals: 1 },
};
export const METRIC_KEYS = Object.keys(METRICS) as MetricKey[];

/** span and sample count per range; the step is span / (count - 1) */
export const RANGES: Record<Range, { span: number; count: number; label: string }> = {
  '5m': { span: 300, count: 151, label: '5 min' },
  '1h': { span: 3600, count: 121, label: '1 h' },
  '6h': { span: 21600, count: 145, label: '6 h' },
  '24h': { span: 86400, count: 145, label: '24 h' },
  '7d': { span: 604800, count: 169, label: '7 d' },
  // VIS-254: hourly over the store's retention, for a month of energy on Usage
  '30d': { span: 2592000, count: 721, label: '30 d' },
};
/** the ranges the scope bar offers */
export const RANGE_KEYS: Range[] = ['5m', '1h', '6h', '24h', '7d'];

export interface MetricSeries {
  contract_version: string;
  /** all | node:<id> | deployment:<id> */
  source: string;
  metric: MetricKey;
  unit: string;
  agg: Agg;
  range: Range;
  step_s: number;
  /** the first sample's time; sample i is at t0 + i * step_s */
  t0: number;
  /** per-node capacity (memory: the usable unified memory), null when the metric has none */
  cap: number | null;
  /** one series per node in the source; null = no sample (node off, not yet paired, no fabric) */
  series: {
    node: string;
    values: (number | null)[];
    current?: {
      value: number | null;
      state: 'fresh' | 'stale' | 'unavailable';
      sampled_at: number | null;
      age_s: number | null;
      reason: string | null;
    };
    attribution?: {
      scope: 'node' | 'backend';
      backend: string | null;
      exclusive: boolean;
    };
  }[];
}

export interface NodeMemory {
  node: string;
  weights: number;
  kv: number;
  cache: number;
  other: number;
  page: number;
  /** the engine's memory ceiling and its 24 h peak */
  ceiling: number;
  peak: number;
  usable: number;
}

export interface FleetMemory {
  contract_version: string;
  unit: 'GiB';
  nodes: NodeMemory[];
}

/** One GPU in a node's sample; a field the board does not expose is absent (a GB10 has no power
 *  cap and no memory clock of its own). */
export interface SampleGpu {
  index?: number;
  name?: string;
  util?: number;
  sm_mhz?: number;
  mem_mhz?: number;
  power_w?: number;
  power_cap_w?: number;
  temp_c?: number;
  /** the driver answered for its clock event reasons; `throttle` names the active ones */
  throttled?: boolean;
  throttle?: string[];
  /** the video encoder and decoder, % */
  enc?: number;
  dec?: number;
}

export interface SampleCore {
  cpu: number;
  util?: number;
  mhz?: number;
  kind?: 'performance' | 'efficiency';
}

/** A node's newest one-second sample (GET /v1/fleet/nodes/{id}/sample): every block its agent reads,
 *  each present only when the board exposes it. */
export interface NodeSample {
  node?: Partial<Record<MetricKey, number>>;
  gpus?: SampleGpu[];
  memory?: Partial<Record<'total' | 'available' | 'used' | 'swap_total' | 'swap_used' | 'weights' | 'kv' | 'cache' | 'other' | 'ceiling' | 'page', number>> & { unified?: boolean };
  cpu?: { util?: number; load?: number[]; temp_c?: number; cores?: SampleCore[] };
  disks?: {
    devices?: { name: string; nvme?: boolean; read_mbps?: number; write_mbps?: number; busy?: number }[];
    fs?: { path: string; total_gb?: number; free_gb?: number }[];
    nvme?: { name: string; temp_c: number }[];
  };
  net?: {
    lan?: { iface: string; rx_mbps?: number; tx_mbps?: number; speed_mbps?: number; state?: string }[];
    fabric?: {
      iface: string;
      state?: string;
      speed_mbps?: number;
      mtu?: number;
      rx_gbps?: number;
      tx_gbps?: number;
      rdma?: { device?: string; port?: string; state?: string; link_layer?: string; rx_gbps?: number; tx_gbps?: number };
    }[];
  };
  board?: { zones?: { zone: string; type?: string; temp_c: number }[]; fans?: { name: string; rpm: number }[]; uptime_s?: number };
}

export interface FleetSample {
  contract_version: string;
  node: string;
  /** agent: the node's TandemNode stream; process: this machine without its agent (the fleet's keys,
   *  GPUs and memory only); none: no source, `note` says why */
  via: 'agent' | 'process' | 'none';
  t: number | null;
  age_s: number | null;
  sample: NodeSample | null;
  note: string | null;
}

/** The machine the controller runs on and the controller's own process (GET /v1/fleet/host). */
export interface FleetHost {
  contract_version: string;
  name: string;
  os: string | null;
  address: string;
  /** this machine's node id when it is a node, else null */
  node: string | null;
  may_sleep: boolean;
  cpu: { util: number | null; cores: number | null };
  memory: { used_gib: number | null; total_gib: number | null };
  controller: { rss_mib: number | null; cpu: number | null; threads: number; uptime_s: number };
}

export const EVENT_TYPES = ['alert', 'failover', 'deploy', 'link', 'weights', 'node', 'update', 'engine', 'controller'] as const;
export type EventType = (typeof EVENT_TYPES)[number];
export type Severity = 'warn' | 'err' | 'resolved';

export interface FleetEvent {
  id: string;
  at: number;
  type: EventType;
  severity: Severity | null;
  /** a node id, `all` or `host` */
  node: string;
  deployment: string | null;
  text: string;
  detail: string;
}

export interface FleetAlert {
  id: string;
  severity: 'warn' | 'err';
  node: string;
  title: string;
  since: number;
  rule: string;
  detail: string;
  action: { label: string; route: string } | null;
  acked: boolean;
  acked_at: number | null;
}

export interface FleetRule {
  id: string;
  name: string;
  metric: string;
  condition: string;
  /** `all`, `node:<id>`, `host`, or a mock-only group */
  scope: string;
  notify: ('app' | 'system')[];
  enabled: boolean;
  /** null for a rule without one (a node that does not answer) */
  threshold: number | null;
  unit: string | null;
  /** how long the condition holds before it fires */
  for_s: number;
  severity: 'warn' | 'err';
}

/** the body of PATCH /v1/fleet/rules/{id}, any of these */
export type RulePatch = Partial<Pick<FleetRule, 'enabled' | 'notify' | 'threshold' | 'for_s' | 'scope'>>;

export interface EventQuery {
  since?: number;
  before?: number;
  /** a node id, `all` or `host` */
  node?: string;
  type?: EventType[];
  limit?: number;
}

export type LayoutDevice = 'desk' | 'tablet' | 'phone';
export const WINDOW_KINDS = ['terminal', 'files', 'editor', 'diff', 'markdown', 'plan', 'preview', 'image', 'pdf', 'video', 'audio', 'binary', 'logs', 'chart', 'inspector', 'chat', 'playground', 'context'] as const;
export type WindowKind = (typeof WINDOW_KINDS)[number];

export interface LayoutWindow {
  id: string;
  kind: WindowKind;
  /** what the window shows (a node, a file, a metric): the kind's own keys */
  ref: Record<string, unknown>;
  at: 'right' | 'bottom' | 'float' | 'min';
  /** where a minimised window goes back to */
  prev?: 'right' | 'bottom' | 'float';
  x: number;
  y: number;
  w: number;
  h: number;
  z: number;
}

/** A page's window layout on one device class (VIS-256). Dock `f` is the dock's share of the work area. */
export interface Layout {
  page: string;
  device: LayoutDevice;
  rail: { open: boolean; w: number };
  ctx: { open: boolean; w: number };
  windows: LayoutWindow[];
  docks: { right: { f: number; act: string | null }; bottom: { f: number; act: string | null } };
  /** when it was saved; null for the default a page gets before its first save */
  saved_at?: number | null;
}

export type LogLevel = 'debug' | 'info' | 'warn' | 'error';

/** A line of a node's log (its agent and its engines), oldest first in an answer. */
export interface FleetLogLine {
  t: number;
  node: string;
  level: LogLevel;
  /** what wrote it: `agent`, `engine`, `gateway` */
  source: string;
  msg: string;
}

export interface FleetLogs {
  contract_version: string;
  node: string;
  lines: FleetLogLine[];
}

/** Discovery (SRV-727): what a found device is. */
export type DiscoveryKind = 'spark' | 'gb10' | 'host' | 'owned' | 'unknown';
export type DiscoverySource = 'mdns' | 'scan' | 'ssh_config' | 'address' | 'login' | 'pair';

/** One box, however many sources found it (merged by node id, SSH host key, address or name). */
export interface DiscoveryRow {
  id: string;
  kind: DiscoveryKind;
  /** the kind in words: "Spark with TandemLLM 0.15.0", "GB10 box, nothing installed", "Linux host, not a Spark", … */
  title: string;
  /** the box and its state: "ASUS Ascent GX10 · TandemLLM 0.15.0 · not paired" */
  detail: string;
  name: string | null;
  addresses: string[];
  sources: DiscoverySource[];
  /** what its TandemNode says over mDNS */
  node: {
    id: string | null;
    class: string;
    version: string | null;
    hw: string | null;
    accelerator?: 'cpu' | 'gpu' | 'unified' | null;
    paired: boolean;
    owner: 'this' | 'other' | null;
    listen: string;
    /** the pairing window's port while `tandem node pair` shows a code */
    window: number | null;
    port: number | null;
    virtual: boolean;
  } | null;
  hw: { label: string; spark: boolean; source: 'mdns' | 'dmi' } | null;
  ssh: { port: number; banner: string | null; os: string | null; host_key: string | null } | null;
  ssh_config: { alias: string; hostname: string; user: string | null; port: number; identity_file: string | null; proxy_jump: string | null } | null;
  /** the fleet's node id when the box is in the fleet */
  fleet: string | null;
  /** what the Connect step can do */
  connect: ('code' | 'ssh' | 'takeover')[];
  evidence: string[];
  seen_at: number;
  seq: number;
}

export type LocalNetwork = 'not_needed' | 'not_asked' | 'granted' | 'denied';

/** GET /v1/fleet/discovery: the list and each source's state; with `since` only what changed. */
export interface Discovery {
  contract_version: string;
  run: number;
  cursor: number;
  /** `rows` is the whole list; else only the rows changed after `since` */
  full: boolean;
  rows: DiscoveryRow[];
  gone: string[];
  mdns: { state: 'idle' | 'browsing' | 'done' | 'denied' | 'failed'; types: string[]; started_at: number | null; ended_at: number | null; found: number; note: string | null };
  scan: {
    state: 'none' | 'ask' | 'running' | 'done' | 'stopped' | 'denied';
    subnet: string | null;
    interface: string | null;
    /** "Scan 192.0.2.0/24 for SSH?": nothing goes out until POST /scan names this subnet */
    question: string | null;
    total: number;
    done: number;
    open: number;
    started_at: number | null;
    ended_at: number | null;
    rate_per_s: number;
    timeout_ms: number;
    by: string | null;
  };
  ssh_config: { state: 'idle' | 'read' | 'none' | 'failed'; hosts: number; note: string | null };
  local_network: { state: LocalNetwork; text: string; settings: string | null };
  interfaces: { name: string; address: string; subnet: string }[];
}

/** POST /v1/fleet/discovery/target: a pasted ssh line, read. */
export interface SshTarget {
  user: string | null;
  host: string;
  port: number;
  identity_file: string | null;
  jumps: { user: string | null; host: string; port: number }[];
  /** the hops in order, the node last */
  route: { kind: 'jump' | 'node'; user: string | null; host: string; port: number }[];
  remote: boolean;
  warnings: string[];
}

/** The Add Spark wizard (VIS-246): its steps, in order. */
export const ADD_STEPS = ['find', 'connect', 'check', 'install', 'link', 'name', 'done'] as const;
export type AddStep = (typeof ADD_STEPS)[number];

/** One preflight check: its value and, for anything but ok, the fix in words. */
export interface PreflightRow {
  id: string;
  label: string;
  state: 'ok' | 'warn' | 'fail';
  value: string;
  fix: string | null;
}

export interface InstallStep {
  id: 'check' | 'upload' | 'agent' | 'engine' | 'unit' | 'pair';
  label: string;
  state: 'todo' | 'running' | 'done' | 'failed' | 'skip';
  detail: string | null;
  started_at: number | null;
  ended_at: number | null;
}

/** A target's install: skipped (TandemLLM at the fleet's version runs there), or its job. */
export interface InstallView {
  state: 'skip' | 'queued' | 'running' | 'done' | 'failed';
  why?: string;
  version?: string;
  node?: string | null;
  error?: { type: string; message: string } | null;
  started_at?: number | null;
  ended_at?: number | null;
  options?: { prefix: string; port: number; unit: string; engine: boolean };
  steps?: InstallStep[];
  log?: { t: number; step: string; level: 'info' | 'warn'; text: string }[];
}

/** A device picked in Find, as the controller keeps it for the rest of the wizard. */
export interface AddTarget {
  id: string;
  /** the discovery row it came from (null: an ssh line) */
  row: string | null;
  label: string;
  kind: DiscoveryKind | 'rented' | 'remote';
  title: string;
  detail: string;
  address: string;
  connect: ('code' | 'ssh' | 'takeover')[];
  hw: string | null;
  version: string | null;
  /** the pairing window's port while the node shows a code */
  window: number | null;
  ssh: { host: string; port: number; user: string | null; jumps: { user: string | null; host: string; port: number }[]; key_file: string | null; auth: 'password' | 'key' | 'key_file' | 'agent' | null };
  rented: { lease_end: number; cost_per_hour: number | null } | null;
  transport: Transport;
  /** paired; bare: reached over SSH, nothing installed (Install installs it) */
  state: 'todo' | 'paired' | 'bare';
  via: 'code' | 'ssh' | 'takeover' | null;
  host_key: { type: string; fingerprint: string; known: 'new' | 'same' | 'changed'; stored: string | null; confirmed: boolean } | null;
  error: { type: string; message: string } | null;
  node: string | null;
  preflight: { at: number; via: 'agent' | 'ssh' | null; rows: PreflightRow[]; verdict: { fails: number; warns: number; install: 'needed' | 'skip' | 'refused'; why: string } | null; error: { type: string; message: string } | null } | null;
  install: InstallView | null;
  name: { alias?: string; colour?: number; icon?: FleetNode['icon']; tags?: string[] } | null;
  /** whether this controller's memory holds the password or key (never the secret itself) */
  secret: { held: boolean; until: number | null };
}

/** An Add Spark session: kept on the controller, so it resumes after a reload or on another device. */
export interface AddSession {
  contract_version: string;
  id: string;
  state: 'active' | 'done' | 'abandoned';
  step: AddStep;
  created_at: number;
  updated_at: number;
  by: string;
  fleet_version: string;
  targets: AddTarget[];
  link: { state: 'todo' | 'not_needed' | 'skipped' | 'testing' | 'done'; why: string | null; results: { node: string; link: string; test: FleetLink['test'] | null; error: { type: string; message: string } | null }[] };
  done_at: number | null;
  seq: number;
  /** when the lease rule reminds of each rented node's lease */
  reminders: { node: string; target: string; lease_end: number; at: number; hours: number; rule: 'lease'; enabled: boolean }[];
}

export interface AddConnect {
  method: 'code' | 'ssh' | 'takeover';
  code?: string;
  user?: string;
  password?: string;
  key?: string;
  key_file?: string;
  agent?: boolean;
  host_key?: string;
}

export interface AddRun {
  secrets?: Record<string, { password?: string; key?: string }>;
  targets?: string[];
  options?: Record<string, { prefix?: string; state_dir?: string; port?: number; unit?: string; virtual?: string; engine?: boolean }>;
}

/** A poll answer applied to the list the page holds: a full answer replaces it, a partial one
 *  updates its changed rows and drops the gone ones. */
export function mergeDiscovery(prev: Discovery | null, next: Discovery): Discovery {
  if (next.full || !prev || prev.run !== next.run) return next;
  const rows = new Map(prev.rows.map((r) => [r.id, r]));
  for (const id of next.gone) rows.delete(id);
  for (const r of next.rows) rows.set(r.id, r);
  const order = (r: DiscoveryRow) => ['spark', 'gb10', 'host', 'owned', 'unknown'].indexOf(r.kind);
  const ip = (r: DiscoveryRow) => (r.addresses[0] ?? '999').split('.').map((x) => x.padStart(3, '0')).join('.');
  const all = [...rows.values()].sort((a, b) => order(a) - order(b) || ip(a).localeCompare(ip(b)) || (a.name ?? '').localeCompare(b.name ?? '') || a.id.localeCompare(b.id));
  return { ...next, full: true, rows: all, gone: [] };
}

// ---- the fleet update and the controller's host (OPS-234) ------------------------------------------
export type UpdateStepKind = 'idle' | 'replica' | 'single' | 'split';

export interface UpdateStep {
  n: number;
  kind: UpdateStepKind;
  /** more than one only for a Split, whose members update together */
  nodes: string[];
  drain: boolean;
  deployments: string[];
  /** what is not served while the step runs; null when every model stays served */
  downtime: string | null;
  words: string;
}

export interface UpdateRefused {
  deployment: string;
  name: string;
  nodes: string[];
  why: string;
}

export interface UpdatePlan {
  contract_version: string;
  target: string;
  controller: string | null;
  allowed: boolean;
  blocked: string | null;
  steps: UpdateStep[];
  skipped: { node: string; why: string }[];
  refused: UpdateRefused[];
  current: string[];
  nodes: { id: string; alias: string; version: string | null; status: NodeStatus; updatable: boolean; why: string | null }[];
  selected: string[] | null;
  confirm: string | null;
  expires_at: number | null;
}

export type UpdatePhase = 'todo' | 'drain' | 'drained' | 'update' | 'rejoin' | 'done' | 'failed' | 'skipped';

export interface UpdateJobNode {
  alias: string;
  from: string | null;
  to: string;
  phase: UpdatePhase;
  detail: string | null;
  started_at: number | null;
  ended_at: number | null;
  drained_before: boolean;
}

export interface UpdateJob {
  id: string;
  kind: 'update';
  state: 'running' | 'done' | 'failed' | 'stopped';
  target: string;
  by: string;
  started_at: number;
  ended_at: number | null;
  stop: boolean;
  error: { type: string; message: string } | null;
  log: { t: number; text: string }[];
  refused: UpdateRefused[];
  skipped: { node: string; why: string }[];
  steps: (UpdateStep & { state: 'todo' | 'running' | 'done' | 'failed' })[];
  nodes: Record<string, UpdateJobNode>;
}

export interface UpdateView {
  contract_version: string;
  target: string;
  job: UpdateJob | null;
}

export interface MoveNode {
  id: string;
  alias: string;
  /** repin: its owner pin handed over; release: the new controller's own machine; own: this
   *  controller's machine; stays: not moved, with why; carry: an engine host over SSH, its key
   *  pair inside the sealed export (a pull, SRV-841) */
  how: 'repin' | 'release' | 'own' | 'stays' | 'carry';
  why: string | null;
  state?: 'handed' | 'failed';
  accepted?: boolean;
}

export interface MoveJob {
  id: string;
  kind: 'move';
  direction: 'push' | 'pull' | 'give';
  state: 'running' | 'done' | 'failed';
  by: string;
  started_at: number;
  ended_at: number | null;
  error: { type: string; message: string } | null;
  log: { t: number; text: string }[];
  result: { api_url: string; nodes: MoveNode[] } | null;
  steps: { id: string; label: string; state: 'todo' | 'running' | 'done' | 'failed'; detail: string | null }[];
  api_url: string;
  nodes: MoveNode[];
  to?: string;
  alias?: string;
  port?: number;
  url?: string;
  from?: string;
  old_refused?: boolean | null;
  /** a pull from another host: backends at the giver's loopback, now at its host (SRV-841) */
  rebased?: { backend: string; from: string; to: string }[];
}

export interface ControllerView {
  contract_version: string;
  host: { name: string; os: string | null; kind: 'mac' | 'linux' | 'spark'; node: string | null; may_sleep: boolean; address: string };
  api_url: string;
  moved_to: { api_url: string; name: string; fingerprint: string | null; at: number } | null;
  sleep_warning: string | null;
  targets: { node: string; alias: string; allowed: boolean; why: string | null; virtual: boolean }[];
  job: MoveJob | null;
}

export interface MovePlan {
  contract_version: string;
  to: string;
  title: string;
  allowed: boolean;
  blocked: string | null;
  api_url: string;
  port: number;
  impact: string[];
  removes: string[];
  keeps: string[];
  nodes: MoveNode[];
  needs_password: boolean;
  confirm: string | null;
  expires_at: number | null;
}

// ---- App settings (6.3b, /v1/fleet/app*: proxy/appsettings.py, proxy/adminpw.py) -------------------

/** A permission the controller can read for its machine (concept A14), `unknown` where it cannot. */
export interface AppPermission {
  id: 'local_network' | 'keys' | 'notifications' | 'node_sudo';
  title: string;
  /** false: it does not apply on this platform (Linux has no Local Network prompt, no Keychain here) */
  applies: boolean;
  state: 'granted' | 'lan_denied' | 'not_asked' | 'not_applicable' | 'unknown' | 'file' | 'too_open' | 'keychain' | 'in_browser' | 'per_action';
  why: string;
  detail: string;
  fallback: string | null;
  action: { kind: 'check' | 'browser'; label: string } | null;
  /** where the user turns it on (macOS) */
  settings?: string;
  files?: { what: string; path: string; mode: string | null; state: 'ok' | 'too_open' | 'missing' | 'unknown' }[];
}

/** How the controller process runs: a systemd user unit, a launchd agent, or from a terminal. */
export interface AppService {
  manager: 'systemd' | 'launchd' | 'none' | 'unknown';
  unit: string | null;
  starts_at_boot: boolean | null;
  restarts: boolean | null;
  linger: boolean | null;
  text: string;
}

/** The admin password's state (never the password): one set here, the env file's token, or both. */
export interface PasswordState {
  set: boolean;
  password: boolean;
  token: boolean;
  set_at: number | null;
  min_length: number;
  max_length: number;
  /** the request comes from the controller's own machine (the first password is set from there) */
  this_machine: boolean;
}

export interface AppView {
  contract_version: string;
  platform: 'mac' | 'linux';
  release: string | null;
  permissions: AppPermission[];
  service: AppService;
  export: { kind: 'tandemapp-fleet-config'; version: 1 | 2; secrets: 'excluded'; excluded: string[] };
  password: PasswordState;
  setup: AppSetup;
}

/** OPS-282: the first run's wizard opens while nothing serves here (no engine host, no other node,
 *  no backend on); proxy/fleethealth.py setup_state */
export interface AppSetup {
  needs_setup: boolean;
  engines: number;
  nodes: number;
  backends: number;
  first_page: 'add_engine' | null;
}

export type AppUpdateChannel = 'release' | 'main';

export interface AppUpdateStep {
  id: string;
  label: string;
  state: 'todo' | 'running' | 'done' | 'failed';
  detail: string | null;
}

export interface AppUpdateJob {
  id: string;
  state: 'running' | 'done' | 'failed';
  channel: AppUpdateChannel;
  repo: string;
  target_label: string;
  target_version: string | null;
  target_commit: string | null;
  from_version: string | null;
  from_commit: string | null;
  by: string;
  started_at: number;
  updated_at: number;
  ended_at: number | null;
  rolled_back: boolean;
  restart_required: boolean;
  installed_version: string | null;
  installed_commit: string | null;
  steps: AppUpdateStep[];
  log: { t: number; text: string }[];
  error: { type: string; message: string } | null;
}

export interface AppUpdateReleaseInfo {
  available: boolean;
  version: string | null;
  tag: string | null;
  published_at: string | null;
  notes_url: string | null;
  asset_name: string | null;
  has_sha256: boolean;
  update_available: boolean;
  ready: boolean;
  why_not: string | null;
}

export interface AppUpdateMainInfo {
  available: boolean;
  commit: string | null;
  short_commit: string | null;
  committed_at: string | null;
  message: string | null;
  url: string | null;
  update_available: boolean;
  ready: boolean;
  needs_node: boolean;
  node_version: string | null;
  why_not: string | null;
}

export interface AppUpdateView {
  contract_version: string;
  repo: string;
  channel: AppUpdateChannel;
  current: {
    version: string | null;
    commit: string | null;
    short_commit: string | null;
    bundle_sha256: string | null;
    install_kind: 'release' | 'git' | 'container' | 'package';
    service_manager: string;
    unit: string | null;
    git_dirty: boolean;
    can_self_update: boolean;
    why_not: string | null;
  };
  channels: {
    release: AppUpdateReleaseInfo;
    main: AppUpdateMainInfo;
  };
  checked_at: number;
  check_error: string | null;
  job: AppUpdateJob | null;
}

export type EngineUpdateChannel = 'release' | 'main';
export type EngineUpgradeWhen = 'idle' | 'now';

export interface EngineUpgradeJob {
  id: string;
  kind: 'upgrade';
  state: 'waiting' | 'acting' | 'done' | 'failed' | 'cancelled' | 'lost';
  phase?: string | null;
  when: { mode: 'now' | 'idle' | 'at'; at?: string; deadline_s?: number };
  created_at: string | null;
  ended_at?: string | null;
  message?: string | null;
  waiting_for?: string | null;
  upgrade?: {
    source: 'ref' | 'archive';
    ref?: string;
    commit?: string;
    version?: string;
    from_commit: string;
    from_version?: string | null;
    venv: 'kept' | 'synced';
    to_commit?: string;
  } | null;
  rolled_back?: { commit: string; healthy: boolean } | null;
}

export interface EngineUpdateDeployment {
  id: string;
  name: string;
  type: string;
  status: string;
  covered_elsewhere: string | null;
}

export interface EngineUpdateView {
  contract_version: string;
  node: { id: string; alias: string };
  detected: boolean;
  repo: string;
  checked_at: number | null;
  check_error: string | null;
  current: {
    version: string | null;
    commit: string | null;
    short_commit: string | null;
    engine_api: string | null;
    ctl_version: string | null;
    engine_state: string | null;
    model: string | null;
    control_kind: 'local' | 'ssh' | 'agent' | 'none';
    can_upgrade: boolean;
    why_not: string | null;
  };
  channels: {
    release: {
      available: boolean;
      tag: string | null;
      version: string | null;
      published_at: string | null;
      notes_url: string | null;
      update_available: boolean;
      ready: boolean;
      why_not: string | null;
    };
    main: {
      available: boolean;
      branch: string;
      commit: string | null;
      short_commit: string | null;
      committed_at: string | null;
      message: string | null;
      url: string | null;
      update_available: boolean | null;
      ready: boolean;
      why_not: string | null;
    };
  };
  inflight: number;
  deployments: EngineUpdateDeployment[];
  job: EngineUpgradeJob | null;
}

export interface EngineCtlPlan {
  from: {
    commit: string;
    version: string | null;
    engine_api: string | null;
    ctl: string | null;
    lock: string | null;
    venv_lock: string | null;
  };
  to: {
    source: 'ref' | 'archive';
    ref?: string;
    commit?: string;
    version: string | null;
    engine_api: string | null;
    ctl: string | null;
    lock: string | null;
  };
  venv: 'kept' | 'synced';
  keeps: string[];
  steps: string[];
  rollback: string;
  warnings: string[];
  confirm: string;
}

export interface EngineUpdatePlan {
  contract_version: string;
  node: { id: string; alias: string };
  channel: EngineUpdateChannel;
  ref: string;
  target_label: string;
  plan: EngineCtlPlan;
  inflight: number;
  deployments: EngineUpdateDeployment[];
  default_when: EngineUpgradeWhen;
}

export interface EngineUpdateApply {
  contract_version: string;
  node: { id: string; alias: string };
  ref: string;
  when: EngineUpgradeWhen;
  job: EngineUpgradeJob | null;
}

/** OPS-288: what this TandemApp runs (proxy/appparts.py, GET /v1/fleet/app/parts). A new install
 *  is bare: Chat and the conductor off, no MCP server; each is switched here by an admin, and the
 *  switch wins over the install's setting from then on (`switched`). */
export type PartId = 'chat' | 'conductor';
export interface AppParts {
  contract_version: string;
  chat: {
    on: boolean;
    switched: boolean;
    /** what the install said (TANDEM_CHAT) */
    install: 'off' | 'external' | 'own';
    /** who runs chatd while Chat is on */
    runner: 'own' | 'external' | null;
    running: boolean | null;
    /** an own chatd's sandbox runtime: a socket, the cluster, or none (chat without its sandbox tools) */
    sandbox: 'socket' | 'none' | 'kubernetes' | null;
    note: string | null;
  };
  conductor: { on: boolean; switched: boolean; install: 'off' | 'on'; dir: string | null };
  /** the engine hosts paired over SSH: each one's own mode is switched on its page (POST /v1/fleet/engines/{id}/mode) */
  engines: { id: string; alias: string }[];
  backends: { id: string; label: string | null; kind: string; enabled: boolean; env: boolean }[];
  /** the MCP servers are chatd's: listed through the Chat tab's API while Chat is on */
  mcp: { where: 'chat'; available: boolean };
  /** the answer of an applied switch */
  done?: { part: PartId; on: boolean; said: string };
}

/** POST /v1/fleet/app/parts/{part} {on}: what the switch changes, and its confirm */
export interface PartPlan {
  contract_version: string;
  part: PartId;
  on: boolean;
  changed: boolean;
  needs_confirm: boolean;
  confirm: string | null;
  changes: string[];
}

/** GET /v1/fleet/app/export: the fleet's configuration as a file, secrets left out. */
export interface FleetConfigFile {
  kind: 'tandemapp-fleet-config';
  /** 2 since SRV-847: the hooks, providers, plugins, engine overlays and conductor documents too */
  version: 1 | 2;
  release: string | null;
  exported_at: number;
  from: { name: string | null; fingerprint: string | null; node: string | null };
  secrets: 'excluded';
  excluded: string[];
  nodes: {
    id: string; alias: string; colour: number; icon: FleetNode['icon']; tags: string[]; class: string; hw: string | null; address: string | null; transport: string;
    lease_end_ms: number | null; cost_per_hour: number | null; controller_host: boolean; paired: boolean; pin_sha256: string | null;
  }[];
  deployments: { id: string; state: 'serving' | 'stopped'; name: string; model: string; pack: string; type: DeploymentType; members: { node: string | null; engine?: string | null; backend?: string | null; model?: string | null }[]; stages: unknown[]; options: Record<string, unknown> }[];
  rules: { id: string; enabled: boolean; notify: ('app' | 'system')[]; threshold: number | null; for_s: number; scope: string }[];
  layouts: { page: string; device: LayoutDevice; doc: Record<string, unknown> }[];
  settings: Record<string, unknown>;
  /** version 2 (SRV-847): secrets by name only */
  hooks?: Record<string, unknown>[];
  decision_providers?: Record<string, unknown>[];
  plugins?: Record<string, unknown>[];
  engines?: Record<string, { label?: string; values: Record<string, unknown>; secrets?: string[] }>;
  conductor?: Record<string, Record<string, unknown>>;
  notes?: string[];
}

export type ImportMode = 'merge' | 'replace';
export interface ImportItem {
  kind: 'node' | 'deployment' | 'rule' | 'layout' | 'setting' | 'hook' | 'provider' | 'plugin' | 'engine' | 'conductor';
  id: string;
  label: string;
  op: 'add' | 'change' | 'remove' | 'keep' | 'conflict';
  detail: string | null;
  fields: string[];
}
export interface ImportPlan {
  contract_version: string;
  mode: ImportMode;
  from: { name: string | null; fingerprint: string | null; exported_at: number | null; release: string | null; same_controller: boolean };
  identity: string;
  items: ImportItem[];
  counts: Record<'add' | 'change' | 'remove' | 'keep' | 'conflict', number>;
  allowed: boolean;
  blocked: string | null;
  confirm: string | null;
  expires_at: number | null;
  /** version 2: keys that feed an engine's disk-cache fingerprint, and grants outside the LAN;
   *  the apply carries each one's confirm as well (428 without) */
  fingerprint_keys?: string[];
  grant_keys?: string[];
  confirm_fingerprint?: string | null;
  confirm_grant?: string | null;
}
/** an import's second confirms, sent with its apply */
export interface ImportConfirms {
  confirm_fingerprint?: string;
  confirm_grant?: string;
}
export interface ImportResult {
  contract_version: string;
  mode: ImportMode;
  applied: { add: number; change: number; remove: number };
  skipped: number;
  items: ImportItem[];
}

/** SRV-733: whether this page's own /v1 (the data plane) reaches TandemApp's controller, which says
 *  so on its /v1/models answer (`X-Tandem-Gateway`); an engine's does not. */
export async function gatewayHere(): Promise<boolean> {
  try {
    const r = await fetch(apiBase() + '/v1/models', { credentials: 'same-origin', cache: 'no-store' });
    return r.headers.get('X-Tandem-Gateway') === 'tandem-app';
  } catch {
    return false;
  }
}

export const fleet = {
  nodes: () => request<{ contract_version: string; nodes: FleetNode[]; backends?: FleetNode[] }>('/v1/fleet/nodes'),
  node: (id: string) => request<FleetNode>(`/v1/fleet/nodes/${encodeURIComponent(id)}`),
  patchNode: (id: string, p: NodePatch) =>
    request<FleetNode>(`/v1/fleet/nodes/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(p),
    }),
  links: () => request<{ contract_version: string; links: FleetLink[] }>('/v1/fleet/links'),
  topology: () => request<FleetTopology>('/v1/fleet/topology'),
  deployments: () => request<{ contract_version: string; deployments: FleetDeployment[] }>('/v1/fleet/deployments'),
  // SRV-731: the records, their plans and jobs; the planner; the weights across the fleet
  deployment: (id: string) => request<FleetDeployment & { contract_version: string }>(`/v1/fleet/deployments/${encodeURIComponent(id)}`),
  createDeployment: (b: DeploymentNew) => request<FleetDeployment & { contract_version: string }>('/v1/fleet/deployments', post(b)),
  patchDeployment: (id: string, p: DeploymentPatch) =>
    request<FleetDeployment & { contract_version: string }>(`/v1/fleet/deployments/${encodeURIComponent(id)}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(p) }),
  deleteDeployment: (id: string) => request<{ contract_version: string; deleted: string }>(`/v1/fleet/deployments/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  deploymentPlan: (id: string, action: DeploymentAction, p: { from?: string; to?: string; engine?: string } = {}) => {
    const q = new URLSearchParams(Object.entries(p).filter((e): e is [string, string] => !!e[1]));
    return request<DeploymentPlan>(`/v1/fleet/deployments/${encodeURIComponent(id)}/actions/${action}${q.size ? `?${q}` : ''}`);
  },
  deploymentAct: (id: string, action: DeploymentAction, body: { confirm?: string; from?: string; to?: string; engine?: string } = {}) =>
    request<DeploymentJobView>(`/v1/fleet/deployments/${encodeURIComponent(id)}/actions/${action}`, post(body)),
  deploymentJob: (job: string) => request<DeploymentJobView>(`/v1/fleet/deployments/jobs/${encodeURIComponent(job)}`),
  placement: (b: PlacementRequest) => request<Placement>('/v1/fleet/placement', post(b)),
  weights: () => request<WeightsMatrix>('/v1/fleet/weights'),
  copyWeights: (b: { from: string; to: string; profile: string }) => request<{ contract_version: string; job: WeightsCopyJob }>('/v1/fleet/weights/copy', post(b)),
  weightsCopy: (id: string) => request<{ contract_version: string; job: WeightsCopyJob }>(`/v1/fleet/weights/copy/${encodeURIComponent(id)}`),
  stopWeightsCopy: (id: string) => request<{ contract_version: string; job: WeightsCopyJob }>(`/v1/fleet/weights/copy/${encodeURIComponent(id)}/stop`, post({})),
  weightsPlan: (node: string, profile: string) => request<WeightsPlan>(`/v1/fleet/weights/${encodeURIComponent(node)}/${encodeURIComponent(profile)}`),
  deleteWeights: (node: string, profile: string, confirm: string) =>
    request<{ contract_version: string; node: string; profile: string; deleted: true; bytes: number | null }>(
      `/v1/fleet/weights/${encodeURIComponent(node)}/${encodeURIComponent(profile)}?confirm=${encodeURIComponent(confirm)}`,
      { method: 'DELETE' },
    ),
  // VIS-252: a node's Setup Guide is /v1/fleet/nodes/{id}/setup/* (setup/api.ts); a write's plan first
  setupConfirm: (node: string, route: SetupWrite, p: { model?: string; profile?: string; profiles?: string[]; level?: number } = {}) => {
    const q = new URLSearchParams();
    if (p.model) q.set('model', p.model);
    if (p.profile) q.set('profile', p.profile);
    if (p.profiles?.length) q.set('profiles', p.profiles.join(','));
    if (p.level != null) q.set('level', String(p.level));
    return request<SetupConfirm>(`/v1/fleet/nodes/${encodeURIComponent(node)}/setup-confirm/${route}${q.size ? `?${q}` : ''}`);
  },
  metrics: (p: { source: string; metric: MetricKey; range: Range }) => {
    const q = new URLSearchParams({ source: p.source, metric: p.metric, range: p.range });
    return request<MetricSeries>(`/v1/fleet/metrics?${q}`);
  },
  memory: () => request<FleetMemory>('/v1/fleet/memory'),
  sample: (id: string) => request<FleetSample>(`/v1/fleet/nodes/${encodeURIComponent(id)}/sample`),
  host: () => request<FleetHost>('/v1/fleet/host'),
  events: (p: EventQuery = {}) => {
    const q = new URLSearchParams();
    for (const k of ['since', 'before', 'node', 'limit'] as const) if (p[k] != null) q.set(k, String(p[k]));
    if (p.type?.length) q.set('type', p.type.join(','));
    return request<{ contract_version: string; events: FleetEvent[] }>(`/v1/fleet/events${q.size ? `?${q}` : ''}`);
  },
  alerts: () => request<{ contract_version: string; alerts: FleetAlert[] }>('/v1/fleet/alerts'),
  ack: (id: string) => request<FleetAlert>(`/v1/fleet/alerts/${encodeURIComponent(id)}/ack`, { method: 'POST' }),
  rules: () => request<{ contract_version: string; rules: FleetRule[] }>('/v1/fleet/rules'),
  editRule: (id: string, p: RulePatch) =>
    request<FleetRule>(`/v1/fleet/rules/${encodeURIComponent(id)}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(p) }),
  /** `info` and up unless `level` says otherwise; HTTP access lines only with `access` */
  logs: (p: { node: string; level?: LogLevel; q?: string; limit?: number; access?: boolean }) => {
    const q = new URLSearchParams({ node: p.node });
    if (p.level) q.set('level', p.level);
    if (p.access) q.set('access', '1');
    if (p.q) q.set('q', p.q);
    if (p.limit) q.set('limit', String(p.limit));
    return request<FleetLogs>(`/v1/fleet/logs?${q}`);
  },
  layout: (page: string, device: LayoutDevice) => request<Layout>(`/v1/fleet/layouts/${encodeURIComponent(page)}?device=${device}`),
  saveLayout: (l: Layout) =>
    request<Layout>(`/v1/fleet/layouts/${encodeURIComponent(l.page)}?device=${l.device}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(l),
    }),
  // node trust (SEC-4): pairing, release and take-over need the admin password's session (or a
  // caller on the controller's machine); signIn sets it for the controller's routes
  pair: (p: PairByCode) => request<FleetNode>('/v1/fleet/pair', post(p)),
  pairSsh: (p: PairBySsh) => request<FleetNode>('/v1/fleet/pair/ssh', post(p)),
  hostKey: (host: string, port?: number) => request<HostKey>('/v1/fleet/pair/ssh/hostkey', post(port == null ? { host } : { host, port })),
  release: (id: string, force = false) => request<Released>(`/v1/fleet/nodes/${encodeURIComponent(id)}${force ? '?force=1' : ''}`, { method: 'DELETE' }),
  trust: () => request<FleetTrust>('/v1/fleet/trust'),
  // node actions (VIS-250): read the plan, then run it with the plan's confirm (destructive ones)
  plan: (id: string, action: NodeAction, engine?: string) =>
    request<ActionPlan>(`/v1/fleet/nodes/${encodeURIComponent(id)}/actions/${action}${engine ? `?engine=${encodeURIComponent(engine)}` : ''}`),
  act: (id: string, action: NodeAction, body: { confirm?: string; engine?: string } = {}) =>
    request<ActionResult>(`/v1/fleet/nodes/${encodeURIComponent(id)}/actions/${action}`, post(body)),
  // per-Spark safe TandemEngine update (proxy/engineupdate.py)
  engineUpdate: (id: string, refresh = false) =>
    request<EngineUpdateView>(`/v1/fleet/nodes/${encodeURIComponent(id)}/engine-update${refresh ? '?refresh=1' : ''}`),
  engineUpdatePlan: (id: string, body: { channel: EngineUpdateChannel; ref?: string }) =>
    request<EngineUpdatePlan>(`/v1/fleet/nodes/${encodeURIComponent(id)}/engine-update/plan`, post(body)),
  engineUpdateApply: (id: string, body: { ref: string; confirm: string; when?: EngineUpgradeWhen; deadline?: number }) =>
    request<EngineUpdateApply>(`/v1/fleet/nodes/${encodeURIComponent(id)}/engine-update/apply`, post(body)),
  testLink: (id: string) => request<LinkTest>(`/v1/fleet/links/${encodeURIComponent(id)}/test`, { method: 'POST' }),
  // discovery (SRV-727): start a run, poll with the cursor, say yes to the scan's question
  discovery: (since?: number) => request<Discovery>(`/v1/fleet/discovery${since != null ? `?since=${since}` : ''}`),
  discover: (iface?: string) => request<Discovery>('/v1/fleet/discovery', post(iface ? { interface: iface } : {})),
  scan: (subnet: string) => request<Discovery>('/v1/fleet/discovery/scan', post({ subnet })),
  stopScan: () => request<Discovery>('/v1/fleet/discovery/scan', { method: 'DELETE' }),
  discoverAddress: (address: string, port?: number) =>
    request<{ contract_version: string; row: DiscoveryRow }>('/v1/fleet/discovery/address', post(port == null ? { address } : { address, port })),
  sshTarget: (line: string) => request<{ contract_version: string; target: SshTarget }>('/v1/fleet/discovery/target', post({ line })),
  // the Add Spark wizard (VIS-246): the session on the controller, resumable from any device
  addSession: () => request<{ contract_version: string; fleet_version: string; session: AddSession | null }>('/v1/fleet/add'),
  startAdd: (replace = false) => request<AddSession>('/v1/fleet/add', post(replace ? { replace: true } : {})),
  patchAdd: (id: string, p: { step?: AddStep; names?: Record<string, NonNullable<AddTarget['name']>> }) =>
    request<AddSession>(`/v1/fleet/add/${encodeURIComponent(id)}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(p) }),
  endAdd: (id: string) => request<AddSession>(`/v1/fleet/add/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  addTarget: (id: string, body: { row: string } | { ssh: SshTarget | string; rented?: { lease_end: number; cost_per_hour?: number | null }; key?: string }) =>
    request<AddSession>(`/v1/fleet/add/${encodeURIComponent(id)}/targets`, post(body)),
  dropTarget: (id: string, tid: string) => request<AddSession>(`/v1/fleet/add/${encodeURIComponent(id)}/targets/${encodeURIComponent(tid)}`, { method: 'DELETE' }),
  targetHostKey: (id: string, tid: string) => request<AddSession>(`/v1/fleet/add/${encodeURIComponent(id)}/targets/${encodeURIComponent(tid)}/hostkey`, post({})),
  connectTarget: (id: string, tid: string, body: AddConnect) => request<AddSession>(`/v1/fleet/add/${encodeURIComponent(id)}/targets/${encodeURIComponent(tid)}/connect`, post(body)),
  checkAdd: (id: string, body: AddRun = {}) => request<AddSession>(`/v1/fleet/add/${encodeURIComponent(id)}/check`, post(body)),
  installAdd: (id: string, body: AddRun = {}) => request<AddSession>(`/v1/fleet/add/${encodeURIComponent(id)}/install`, post(body)),
  linkAdd: (id: string, action: 'test' | 'skip' | 'configure') => request<AddSession>(`/v1/fleet/add/${encodeURIComponent(id)}/link`, post({ action })),
  // the fleet update (OPS-234): its plan with a confirm, the job per node, stop after a step
  update: () => request<UpdateView>('/v1/fleet/update'),
  updatePlan: (nodes?: string[]) => request<UpdatePlan>(`/v1/fleet/update/plan${nodes?.length ? `?nodes=${nodes.map(encodeURIComponent).join(',')}` : ''}`),
  startUpdate: (body: { confirm: string; nodes?: string[] }) => request<UpdateView>('/v1/fleet/update', post(body)),
  stopUpdate: () => request<UpdateView>('/v1/fleet/update/stop', post({})),
  // where the controller runs and moving it (OPS-234)
  controller: () => request<ControllerView>('/v1/fleet/controller'),
  movePlan: (to: string, port?: number) => request<MovePlan>(`/v1/fleet/controller/move?to=${encodeURIComponent(to)}${port ? `&port=${port}` : ''}`),
  move: (body: { to: string; confirm: string; port?: number; password?: string }) => request<MoveJob>('/v1/fleet/controller/move', post(body)),
  take: (body: { url: string; password?: string }) => request<MoveJob>('/v1/fleet/controller/take', post(body)),
  // 6.3b: App settings
  app: () => request<AppView>('/v1/fleet/app'),
  appUpdate: (refresh = false) => request<AppUpdateView>(`/v1/fleet/app/update${refresh ? '?refresh=1' : ''}`),
  setAppUpdateChannel: (channel: AppUpdateChannel) => request<AppUpdateView>('/v1/fleet/app/update/channel', post({ channel })),
  startAppUpdate: (channel: AppUpdateChannel) => request<{ contract_version: string; job: AppUpdateJob }>('/v1/fleet/app/update', post({ channel })),
  checkLan: () => request<AppView>('/v1/fleet/app/permissions/local-network', post({})),
  setPassword: (body: { current?: string; password: string }) => request<PasswordState & { contract_version: string }>('/v1/fleet/app/password', { ...post(body), method: 'PUT' }),
  removePassword: (current: string) => request<PasswordState & { contract_version: string }>('/v1/fleet/app/password', { ...post({ current }), method: 'DELETE' }),
  exportConfig: () => request<FleetConfigFile>('/v1/fleet/app/export'),
  importPlan: (config: unknown, mode: ImportMode) => request<ImportPlan>('/v1/fleet/app/import', post({ config, mode })),
  importApply: (config: unknown, mode: ImportMode, confirm: string, more: ImportConfirms = {}) => request<ImportResult>('/v1/fleet/app/import/apply', post({ config, mode, confirm, ...more })),
  // OPS-288: what this TandemApp runs, switched with a plan and its confirm
  parts: () => request<AppParts>('/v1/fleet/app/parts'),
  planPart: (part: PartId, on: boolean) => request<PartPlan>(`/v1/fleet/app/parts/${part}`, post({ on })),
  switchPart: (part: PartId, on: boolean, confirm: string) => request<AppParts | PartPlan>(`/v1/fleet/app/parts/${part}`, post({ on, confirm })),
  session: () => request<FleetSession>('/v1/fleet/session'),
  signIn: (password: string) => request<void>('/v1/fleet/session', post({ token: password }), 'none'),
  signOut: () => request<void>('/v1/fleet/session', { method: 'DELETE' }, 'none'),
  summary: () => request<FleetSummary>('/v1/fleet/summary'),
  diagnostics: (body: { target?: string | null; window_s?: number; include_logs?: boolean; include_network_details?: boolean; note?: string } = {}) =>
    request<DiagnosticsBundle>('/v1/fleet/diagnostics', post(body)),
};

function post(body: unknown): RequestInit {
  return { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
}

/** The sample times of a series answer. */
export function sampleTimes(m: Pick<MetricSeries, 't0' | 'step_s' | 'series'>): number[] {
  const n = Math.max(0, ...m.series.map((s) => s.values.length));
  return Array.from({ length: n }, (_, i) => m.t0 + i * m.step_s);
}
