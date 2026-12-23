// Deterministic Setup Guide target resolver (P0.2).
// Ensures a controller-served dashboard NEVER fires direct /v1/setup/* requests that fail with
// 403 unmapped_route: resolves the exact node target before mounting the guide, Wren, or polling.

import { sparksOf, type FleetNode } from '../api/fleet';

export type SetupTarget =
  | { kind: 'engine' }
  | { kind: 'fleet'; node: string; alias: string }
  | { kind: 'loading' }
  | { kind: 'blocked'; node: string | null; alias: string | null; reason: string; message: string; healthHref: string };

let controllerFlag = false;

/** Marked true when `/health` sends `X-Tandem-Controller: 1` (or `X-Tandem-Auth: accounts`). */
export function setControllerMode(on: boolean): void {
  controllerFlag = on;
}

export function isControllerMode(): boolean {
  return controllerFlag;
}

/** True when a Spark can serve the Setup Guide now (agent or responsive local engine). */
function isSetupReady(n: FleetNode): boolean {
  const cap = n.capabilities?.['setup.open'];
  if (cap) return cap.available;
  return n.status !== 'off' && n.transport !== 'ssh';
}

/** True when a Spark is the controller's own local machine. */
function isLocalSpark(n: FleetNode): boolean {
  return n.operational?.location === 'controller' || n.pairing?.state === 'local';
}

export function resolveSetupTarget(opts: {
  explicitNode: string | null;
  controller: boolean;
  fleetLoaded: boolean;
  fleetAbsent: boolean;
  nodes: readonly FleetNode[];
}): SetupTarget {
  const sparks = sparksOf(opts.nodes).filter((n) => n.transport !== 'ssh' && !n.operational?.duplicate_of);

  // Explicit ?node=<id> always targets that node via the controller relay
  if (opts.explicitNode) {
    const found = opts.nodes.find((n) => n.id === opts.explicitNode);
    if (found) {
      const cap = found.capabilities?.['setup.open'];
      if (cap && !cap.available) {
        const reason = cap.reason ?? 'unreachable';
        const msg =
          reason === 'local_engine_unreachable'
            ? `The local engine on ${found.alias} isn't answering. Start it in Health to open the Setup Guide.`
            : reason === 'no_engine'
              ? `No TandemLLM engine is configured on ${found.alias}.`
              : `${found.alias}'s Setup Guide isn't reachable right now (${reason}).`;
        return {
          kind: 'blocked',
          node: found.id,
          alias: found.alias,
          reason,
          message: msg,
          healthHref: `#/health/${encodeURIComponent(`node:${found.id}`)}`,
        };
      }
      return { kind: 'fleet', node: found.id, alias: found.alias };
    }
    return { kind: 'fleet', node: opts.explicitNode, alias: opts.explicitNode };
  }

  // Standalone engine dashboard (no controller) uses direct /v1/setup/*
  if (!opts.controller && opts.fleetAbsent) {
    return { kind: 'engine' };
  }

  // In controller mode, NEVER probe direct /v1/setup/* while fleet is still loading
  if (!opts.fleetLoaded) {
    return opts.controller ? { kind: 'loading' } : { kind: 'engine' };
  }

  // Prefer a ready local Spark, then any ready Spark
  const local = sparks.find(isLocalSpark);
  if (local && isSetupReady(local)) {
    return { kind: 'fleet', node: local.id, alias: local.alias };
  }
  const anyReady = sparks.find(isSetupReady);
  if (anyReady) {
    return { kind: 'fleet', node: anyReady.id, alias: anyReady.alias };
  }

  // Local Spark exists but its engine/agent is down: show honest recovery instead of 403 unmapped_route
  if (local) {
    const cap = local.capabilities?.['setup.open'];
    const reason = cap?.reason ?? 'local_engine_unreachable';
    const eng = local.operational?.engines?.[0];
    const where = eng ? `${eng.address ?? '127.0.0.1'}:${eng.port ?? 8020}` : 'its local port';
    const msg =
      reason === 'local_engine_unreachable'
        ? `The local engine on ${local.alias} (${where}) isn't answering. Start it in Health, then open the Setup Guide.`
        : reason === 'no_engine'
          ? `No TandemLLM engine is configured on ${local.alias} yet.`
          : `${local.alias} isn't answering Setup Guide requests (${reason}). Open Health to recover it.`;
    return {
      kind: 'blocked',
      node: local.id,
      alias: local.alias,
      reason,
      message: msg,
      healthHref: `#/health/${encodeURIComponent(`node:${local.id}`)}`,
    };
  }

  if (opts.controller) {
    return {
      kind: 'blocked',
      node: null,
      alias: null,
      reason: 'no_engine',
      message: 'No Spark with an answering engine is available for the Setup Guide. Add or recover an engine first.',
      healthHref: '#/health',
    };
  }
  return { kind: 'engine' };
}
