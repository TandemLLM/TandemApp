// The Context panel's figures in words: a value, or why there is none. A bare "—" told the reader
// nothing (2026-10-14: "KV for this chat —", "resident prefix —", "running, 0 B", "— tokens").

import { bytes, compact, exact } from '../lib/format';
import type { Attachment, Capabilities, ChatSettings, ContextReport, HarnessMemory, ModelInfo, Run, SandboxCallData, SandboxStatus } from './types';

export const NOT_TRACKED = 'not tracked for this model';
/** a cloud model's tokens per round and acceptance: nothing drafts on this box */
export const NO_DRAFTING = 'no drafting (cloud)';
/** a cloud model's thinking: DeepSeek's reasoning has no budget knob, OpenAI's a word only */
export const PROVIDER_DECIDES = 'the provider decides';
export const AFTER_TURN = 'measured after the first turn';
export const NEXT_TURN = 'counted on its next turn';
/** no usage frame from the engine yet (a new chat, another server) */
export const HARNESS_PENDING = 'its picks arrive with the next turn';

type Mem = ContextReport['memory'];
type Backend = ContextReport['model']['backend'];

/** a figure of the last turn: the value, else why it has none */
export function turnFigure(v: number | null | undefined, fmt: (v: number) => string, hadTurn: boolean): string {
  if (v != null && Number.isFinite(v)) return fmt(v);
  return hadTurn ? NOT_TRACKED : AFTER_TURN;
}

/** a Now figure while a run is live: the value, else why there is none at this moment. Live
 *  (2026-10-16, an agent turn on Nemotron 3.5 Super VL) every gap read "not tracked for this
 *  model": between two model calls, in a call's first 50 tokens, before a call had ended. */
export function liveFigure(v: number | null | undefined, fmt: (v: number) => string, r: Pick<Run, 'phase'>, kind: 'tps' | 'round' | 'accepted', backend: Backend, drafter: string | null): string {
  if (v != null && Number.isFinite(v)) return fmt(v);
  const relayed = !!backend && backend !== 'engine';
  if (kind !== 'tps' && backend === 'cloud') return NO_DRAFTING;
  if (kind !== 'tps' && relayed) return NOT_TRACKED;
  if (kind !== 'tps' && !drafter) return 'no drafter';
  if (r.phase === 'queued') return 'queued';
  // a relayed call's tok/s is chatd's own count of the stream (0.11.3): until its first token
  // the backend reads the prompt where nobody sees it
  if (r.phase === 'prefill') return relayed ? 'waiting for the first token' : 'prefilling';
  if (r.phase === 'tool' || r.phase === 'permission') return kind === 'tps' ? 'between model calls' : 'measured when a model call ends';
  return kind === 'tps' ? 'warming up, the first 50 tokens' : 'measured when a model call ends';
}

/** a figure of the last turn that only a drafter has: a cloud model drafts nothing */
export function draftFigure(v: number | null | undefined, fmt: (v: number) => string, hadTurn: boolean, backend: Backend): string {
  if ((v == null || !Number.isFinite(v)) && backend === 'cloud') return NO_DRAFTING;
  return turnFigure(v, fmt, hadTurn);
}

/** the thinking budget row: the call's cap, off, or for a cloud model that the provider sets it
 *  (it read "0, no cap" through a minute of DeepSeek's thinking, 2026-10-17) */
export function budgetWords(budget: number | null, used: number, capped: number, backend: Backend): string {
  if (budget === 0) return 'off';
  if (backend === 'cloud') return `${exact(used)}, ${PROVIDER_DECIDES}`;
  return budget ? `${exact(capped)} of ${exact(budget)}, this call` : `${exact(used)}, no cap`;
}

/** the ribbon's cache line: the engine's tier, or what the provider said it cached (a cloud
 *  model's usage: DeepSeek's prompt_cache_hit_tokens) */
export function cacheWords(cache: ContextReport['cache']): { warm: string | null; cold: string | null; none: string | null } {
  if (cache.source === 'provider') {
    if (!cache.warm) return { warm: null, cold: null, none: 'nothing cached by the provider yet' };
    return { warm: `${exact(cache.warm)} cached by the provider`, cold: cache.cold ? `${exact(cache.cold)} uncached` : null, none: null };
  }
  if (!cache.warm) return { warm: null, cold: cache.cold ? `${exact(cache.cold)} cold to prefill` : null, none: 'nothing cached yet' };
  return { warm: `${exact(cache.warm)} warm from the ${cache.source === 'none' ? 'cache' : cache.source}`, cold: cache.cold ? `${exact(cache.cold)} cold to prefill` : null, none: null };
}

/** the slot row: the engine's lane tag while a request runs, else who holds the slot. It said
 *  "none held" under "KV for this chat: 32,890 tokens, in the engine's slot" (2026-10-16). */
export function slotWords(slot: string | null, mem: Mem): string {
  if (slot) return slot;
  if (mem.kv_where === 'slot') return 'held by this chat';
  if (mem.kv_where === 'park' || mem.kv_where === 'other') return 'held by another chat';
  return 'none held';
}

/** where the engine keeps this chat's rows */
export function kvWords(mem: Mem, backend: Backend): string {
  if (backend === 'cloud') return 'none on this box: the provider keeps it';
  if (backend && backend !== 'engine') return NOT_TRACKED;
  if (mem.kv_tokens != null && mem.kv_where === 'slot') return `${exact(mem.kv_tokens)} tokens, in the engine's slot`;
  if (mem.kv_tokens != null && mem.kv_where === 'park') return `${exact(mem.kv_tokens)} tokens, parked in RAM`;
  switch (mem.kv_where) {
    case 'nvme_spill':
      return 'on the NVMe, read back next turn';
    case 'disk_tier':
      return 'in the disk tier, read back next turn';
    case 'ram_snapshot':
      return 'a snapshot in RAM';
    case 'other':
      return 'another chat holds the slot';
    case 'none':
      return 'none held';
    default:
      return 'the engine does not report its caches';
  }
}

/** the resident prefix's snapshots of this chat */
export function residentWords(mem: Mem, backend: Backend): string {
  if (backend === 'cloud') return 'none on this box';
  if (backend && backend !== 'engine') return NOT_TRACKED;
  if (mem.resident_owner === 'this') return bytes(mem.resident_bytes ?? 0, 1);
  if (mem.resident_owner === 'other') return 'held by another chat';
  if (mem.resident_owner === 'none') return 'none held';
  return mem.resident_bytes != null ? bytes(mem.resident_bytes, 1) : 'the engine does not report its caches';
}

/** the sandbox's state, with its memory in use while it runs */
export function sandboxWords(sb: SandboxStatus): string {
  if (sb.state !== 'running') return sb.state.replace('_', ' ');
  return sb.memory_bytes != null ? `running, ${bytes(sb.memory_bytes, 0)}` : 'running, memory not reported by the runtime';
}

/** the call card's line when the sandbox could not run the call (SRV-481, SRV-485) */
export function sandboxCallWords(d: SandboxCallData): string {
  if (d.reason === 'oom') return `Out of memory (${d.limit_gib} GiB sandbox limit): the kernel killed a process of this call.`;
  const gave = d.reason === 'no_memory' && d.engine_released_gib != null ? `, the engine gave back ${d.engine_released_gib} GiB` : '';
  return `The sandbox did not start: ${d.why ?? 'no room'} (waited ${d.waited_s ?? 0} s${gave}). The command did not run.`;
}

/** an attachment chip's figures, and for a file too long to include, what happens to it (SRV-487, VIS-169) */
export function attachmentWords(a: Attachment): { size: string; warn: string | null } {
  const size = [bytes(a.bytes, 0), a.tokens != null ? `${compact(a.tokens)} tok` : ''].filter(Boolean).join(' · ');
  if (a.inline === false) {
    return {
      size,
      warn: `${a.name} is too long to include (about ${exact(a.tokens)} tokens): the model gets one line with its name, size and path${a.path ? ` (${a.path})` : " in the chat's workspace"}.`,
    };
  }
  return { size, warn: null };
}

/** middle-truncate long filenames (such as sha256 paste/upload names) while keeping the extension */
export function shortFileName(name: string, max = 24): string {
  if (name.length <= max) return name;
  const dot = name.lastIndexOf('.');
  const ext = dot > 0 && name.length - dot <= 6 ? name.slice(dot) : '';
  const stem = ext ? name.slice(0, dot) : name;
  const keep = max - ext.length - 1;
  if (keep < 4) return name.slice(0, max - 1) + '…';
  const head = Math.ceil(keep * 0.6);
  const tail = keep - head;
  return stem.slice(0, head) + '…' + (tail > 0 ? stem.slice(-tail) : '') + ext;
}

/** preferred vision-capable model (local first, then fast cloud) */
export function pickVisionModel(models: ModelInfo[] | undefined, excludeId?: string): ModelInfo | null {
  const list = (models ?? []).filter((m) => m.capabilities?.vision && m.loaded !== false && m.id !== excludeId);
  if (!list.length) return null;
  const score = (m: ModelInfo) =>
    (m.backend !== 'cloud' ? 0 : 2) + (/flash|haiku|mini|nano/i.test(m.id) ? 0 : 1);
  return [...list].sort((a, b) => score(a) - score(b))[0];
}

/** active tool ids for a chat, inheriting inspect_image on pre-existing non-empty tool lists unless opted out */
export function effectiveChatTools(
  s: Pick<ChatSettings, 'tools' | 'tools_off'> | null | undefined,
  tools?: { id: string; enabled: boolean }[],
): string[] {
  const list = s?.tools ?? [];
  if (!list.length || list.includes('inspect_image') || s?.tools_off?.includes('inspect_image')) return list;
  const ti = tools?.find((t) => t.id === 'inspect_image');
  return !ti || ti.enabled ? [...list, 'inspect_image'] : list;
}

/** active vision helper model for a non-vision chat, or null when off / disabled / unnecessary */
export function effectiveVisionHelper(
  caps: Capabilities | null | undefined,
  s: ChatSettings | null | undefined,
  activeModel?: ModelInfo | null,
  tools?: { id: string; enabled: boolean; policy: string }[],
): ModelInfo | null {
  if (activeModel?.capabilities?.vision !== false) return null;
  if (activeModel?.capabilities?.tools === false) return null;
  const cTools = effectiveChatTools(s, tools);
  if (s && !cTools.length) return null;
  if (s?.policies?.inspect_image === 'never') return null;
  const ti = tools?.find((t) => t.id === 'inspect_image');
  if (ti && (!ti.enabled || (s?.policies?.[ti.id] ?? ti.policy) === 'never')) return null;
  if (s && !cTools.includes('inspect_image')) return null;
  const choice = s?.vision_helper ?? caps?.vision_helper?.default ?? 'auto';
  if (choice === 'off') return null;
  const list = (caps?.models ?? []).filter((m) => m.capabilities?.vision && m.loaded !== false && m.id !== activeModel?.id);
  if (!list.length) return null;
  if (!choice || choice === 'auto') {
    const autoId = caps?.vision_helper?.auto;
    return (autoId ? list.find((m) => m.id === autoId) : null) ?? pickVisionModel(list);
  }
  return list.find((m) => m.id === choice) ?? null;
}

/** a skill's size in the prompt */
export function skillTokens(tokens: number | null | undefined): string {
  return tokens != null ? `${exact(tokens)} tokens` : NEXT_TURN;
}

/** a part of the context bar: the engine counts the system prompt and the tool schemas in its
 *  usage frame, so before the first frame (or on a server without one) they have no count yet */
export function partWords(kind: string, tokens: number, split: ContextReport['split'], backend: Backend): string {
  // a cloud model's split is chatd's count of the characters, and the conversation the rest
  if (split?.estimated && (kind === 'system' || kind === 'tools' || kind === 'skills' || kind === 'messages')) return `${exact(tokens)} est.`;
  if ((kind === 'system' || kind === 'tools') && !split && !tokens) return backend && backend !== 'engine' ? 'not tracked' : 'next turn';
  return exact(tokens);
}

const MEMORY_OFF: Record<string, string> = { profile: 'off in this profile', unset: 'off in this profile', model_fit: 'off for this model', backend: 'off for this backend', header: 'off for this request' };

/** the memory notes in the last turn (SRV-471): how many the index named and what they cost, the
 *  notes sent in full with the message, or why the memory is off */
export function memoryWords(harness: ContextReport['harness'], backend: Backend): string {
  if (backend && backend !== 'engine') return NOT_TRACKED;
  if (!harness) return HARNESS_PENDING;
  const m: HarnessMemory | null | undefined = harness.memory;
  if (!m) return 'not reported by this engine';
  if (m.mode === 'off') return MEMORY_OFF[m.why ?? ''] ?? 'off';
  if (m.mode === 'shadow') return 'shadow: the model may write notes, none is read back';
  const idx = m.index_notes ? `${exact(m.index_notes)} note${m.index_notes === 1 ? '' : 's'} in the index, ${exact(m.index_tokens)} tokens` : 'on, no notes yet';
  return m.bodies ? `${idx}; ${exact(m.bodies)} in full for this message, ${exact(m.body_tokens)} tokens` : idx;
}
