import type { CallSnapshot } from './call-session';
import { int16ToLeBytes, MAX_VIDEO_FRAME_BYTES, MIC_SAMPLE_RATE } from './call-wire';

export type CallMode = 'turn_based' | 'full_duplex';
export const callModes = [['turn_based', 'Turn-based'], ['full_duplex', 'Full-duplex (Realtime)']];
export const aecModes = [['auto', 'Auto'], ['on', 'Always on'], ['off', 'Off']];
export const turnPaces = [['fast', 'Snappy (0.8s)'], ['balanced', 'Balanced (1.25s)'], ['patient', 'Patient (1.8s)']];
export const duplexSensitivities = [['responsive', 'Responsive'], ['balanced', 'Balanced'], ['patient', 'Patient']];

export type DuplexEvent =
  | { type: 'duplex.state' | 'duplex.unit_done'; state?: 'listening' | 'speaking' | 'tool_call' | 'paused';
      gen_epoch?: number; p_speak?: number; unit_seq?: number; kv_pos?: number; kv_max?: number;
      prefill_ms?: number; first_pcm_ms?: number }
  | { type: 'duplex.text.delta' | 'duplex.thinking.delta'; gen_epoch?: number; delta?: string; text?: string }
  | { type: 'duplex.error' | 'duplex.context_limit'; message?: string };

/** Unit headers follow the native little-endian wire. Flags apply to one unit only. */
export class DuplexUnitFramer {
  private pcm = new Int16Array(MIC_SAMPLE_RATE);
  private used = 0;
  private seq = 0;
  private flags = 0;
  private jpeg?: Uint8Array;

  constructor(private send: (frame: Uint8Array) => void) {}

  setVideo(jpeg?: Uint8Array): void {
    this.jpeg = jpeg && jpeg.length <= MAX_VIDEO_FRAME_BYTES ? jpeg : undefined;
  }

  interrupt(): void { this.flags |= 1; }
  endUtterance(): void { this.flags |= 4; }
  clearAudio(): void { this.used = 0; this.flags &= 1; }

  push(samples: Int16Array): void {
    for (let offset = 0; offset < samples.length;) {
      const n = Math.min(samples.length - offset, this.pcm.length - this.used);
      this.pcm.set(samples.subarray(offset, offset + n), this.used);
      offset += n;
      this.used += n;
      if (this.used !== this.pcm.length) continue;
      const bytes = this.jpeg?.length ?? 0;
      const unit = new Uint8Array(17 + this.pcm.byteLength + bytes);
      const header = new DataView(unit.buffer);
      unit[0] = 0x11;
      header.setUint32(1, ++this.seq, true);
      header.setUint32(5, this.flags | (bytes ? 2 : 0), true);
      header.setUint32(9, this.pcm.byteLength, true);
      header.setUint32(13, bytes, true);
      unit.set(int16ToLeBytes(this.pcm), 17);
      if (this.jpeg) unit.set(this.jpeg, 17 + this.pcm.byteLength);
      this.used = this.flags = 0;
      this.send(unit);
    }
  }
}

/** Unit acknowledgements may contain timing only. Preserve the last decision in that case. */
export function duplexUpdate(event: DuplexEvent, s: CallSnapshot): Partial<CallSnapshot> {
  const epoch = ('gen_epoch' in event && event.gen_epoch != null) ? event.gen_epoch : s.epoch;
  const liveThinking = epoch === s.epoch ? s.liveThinking : '';
  switch (event.type) {
    case 'duplex.context_limit':
      return { mediaNotice: 'Realtime context was full. Starting a fresh context.' };
    case 'duplex.error':
      return { mediaNotice: event.message || 'Realtime audio unavailable.' };
    case 'duplex.thinking.delta': {
      const delta = event.delta ?? event.text;
      if (!delta) return {};
      return { epoch, liveThinking: liveThinking + delta, phase: s.phase === 'listening' ? 'thinking' : s.phase };
    }
    case 'duplex.text.delta': {
      const previous = s.duplexCaptionEpoch === epoch ? s.liveCaptions : '';
      const delta = event.delta ?? event.text ?? '';
      const gap = /[.!?]$/.test(previous) && /^[\p{L}\p{N}]/u.test(delta) ? ' ' : '';
      return { epoch, liveThinking, duplexCaptionEpoch: epoch, liveCaptions: (previous + gap + delta).slice(-2000) };
    }
    default: {
      const idle = event.state === 'listening' || event.state === 'paused';
      return {
        epoch,
        liveThinking: idle ? '' : liveThinking,
        // Keep completed captions visible until the next response. Its first delta
        // can arrive before the speaking decision, even within the same epoch.
        duplexCaptionEpoch: idle ? undefined : s.duplexCaptionEpoch,
        ...(epoch !== s.epoch || (event.state === 'speaking' && s.duplexCaptionEpoch !== epoch)
          ? { liveCaptions: '' } : {}),
        pSpeak: event.p_speak ?? s.pSpeak,
        phase: !event.state ? s.phase : event.state === 'tool_call' ? 'tool_running' :
          event.state === 'speaking' ? 'speaking' : 'listening',
        detail: event.state === 'paused' ? 'Paused' : null,
      };
    }
  }
}
