import { describe, expect, it, vi } from 'vitest';
import { CallEchoCanceller } from '../src/chat/call-aec';
import { DuplexUnitFramer, duplexUpdate, type DuplexEvent } from '../src/chat/call-duplex';
import { decodeServerBinary, encodeTtsAudio } from '../src/chat/call-wire';
import { CallSessionController, type CallSnapshot, type CallSocket } from '../src/chat/call-session';
import type { ChatBackend } from '../src/chat/backend';

describe('playback-reference AEC', () => {
  it('cancels delayed 24 kHz playback and freezes through double-talk', () => {
    const aec = new CallEchoCanceller('on');
    let seed = 12, lp = 0;
    const noise = () => ((seed = Math.imul(1664525, seed) + 1013904223 >>> 0) / 2 ** 32 - 0.5);
    const playback = Float32Array.from({ length: 24000 * 5 }, () => lp = lp * 0.68 + noise() * 0.52);
    const source = (i: number) => i < 0 ? 0 : playback[Math.floor(i * 1.5)];
    const bleed = (i: number) => (source(i) + source(i - 1) + source(i + 1)) / 3;
    let input = 0, output = 0, voice = 0, distortion = 0;
    const delay = 1373;
    for (let frame = 0; frame < 50; frame++) {
      // Schedule one second at a time, ahead of capture, with a second reflection 4 ms later.
      if (!(frame % 10)) aec.feedPlayback(playback.subarray(frame * 2400, frame * 2400 + 24000), 24000, 2 + frame / 10);
      const talking = frame >= 30 && frame < 40;
      const near = Int16Array.from({ length: 1600 }, (_, i) => talking ? 10500 * Math.sin(i * 0.109) : 0);
      const mic = Int16Array.from(near, (v, i) => {
        const t = frame * 1600 + i - delay;
        return v + 32768 * (0.36 * bleed(t) + 0.082 * bleed(t - 64)) + noise() * 12;
      });
      const clean = aec.processMic(mic, 2 + (frame + 1) / 10);
      if (frame < 10) continue;
      expect(aec.metrics.doubleTalk).toBe(talking);
      for (let i = 0; i < clean.length; i++) {
        if (talking) {
          voice += near[i] ** 2;
          distortion += (near[i] - clean[i]) ** 2;
        } else {
          input += mic[i] ** 2;
          output += clean[i] ** 2;
        }
      }
    }
    const erle = 10 * Math.log10(input / output);
    console.log(`Synthetic ERLE ${erle.toFixed(2)} dB, near-end SNR ${(10 * Math.log10(voice / distortion)).toFixed(2)} dB`);
    expect(erle).toBeGreaterThanOrEqual(12);
    expect(voice / distortion).toBeGreaterThan(100);
    expect(Math.abs(aec.metrics.delayMs - delay / 16)).toBeLessThan(0.2);
  });

  it('bypasses disabled, inactive and headphone paths without copying', () => {
    const mic = new Int16Array([21, -32]);
    const aec = new CallEchoCanceller('off');
    for (const mode of ['off', 'auto'] as const) {
      aec.configure(mode, false);
      aec.feedPlayback(mic, 16000);
      expect(aec.processMic(mic)).toBe(mic);
      expect(aec.metrics.active).toBe(false);
    }
    aec.configure('auto', true);
    expect(aec.processMic(mic)).toBe(mic);
  });
});

describe('native realtime wire', () => {
  it('keeps thinking separate from speech and resets it between responses', () => {
    let s = { phase: 'listening', epoch: 1, liveCaptions: '', liveThinking: '' } as CallSnapshot;
    const update = (event: DuplexEvent) => { s = { ...s, ...duplexUpdate(event, s) }; };
    update({ type: 'duplex.thinking.delta', delta: 'Check', gen_epoch: 1 });
    update({ type: 'duplex.unit_done', unit_seq: 1 });
    update({ type: 'duplex.thinking.delta', text: ' forecast' });
    expect(s).toMatchObject({ phase: 'thinking', liveThinking: 'Check forecast', liveCaptions: '' });
    update({ type: 'duplex.state', state: 'speaking' });
    update({ type: 'duplex.text.delta', delta: 'Sunny.' });
    update({ type: 'duplex.thinking.delta', delta: ' again' });
    expect(s).toMatchObject({ phase: 'speaking', liveThinking: 'Check forecast again', liveCaptions: 'Sunny.' });
    update({ type: 'duplex.unit_done', state: 'listening' });
    update({ type: 'duplex.thinking.delta', delta: 'Next', gen_epoch: 1 });
    expect(s).toMatchObject({ phase: 'thinking', liveThinking: 'Next' });
    update({ type: 'duplex.thinking.delta', delta: 'Fresh', gen_epoch: 2 });
    expect(s.liveThinking).toBe('Fresh');
    update({ type: 'duplex.state', state: 'paused' });
    update({ type: 'duplex.state', state: 'speaking' });
    expect(s.liveThinking).toBe('');
  });

  it('separates clauses and resets captions once per response, including early deltas', () => {
    let s = { phase: 'listening', epoch: 1, liveCaptions: '' } as CallSnapshot;
    const update = (event: DuplexEvent) => { s = { ...s, ...duplexUpdate(event, s) }; };
    const delta = (delta: string, gen_epoch = 1) => update({ type: 'duplex.text.delta', delta, gen_epoch });
    update({ type: 'duplex.state', state: 'speaking' });
    delta('Near');
    update({ type: 'duplex.unit_done', unit_seq: 1 });
    delta('by.');
    update({ type: 'duplex.state', state: 'speaking' });
    delta("I'm ready!");
    delta('2 options?');
    delta(' Yes.');
    expect(s.liveCaptions).toBe("Nearby. I'm ready! 2 options? Yes.");
    update({ type: 'duplex.unit_done', state: 'listening' });
    expect(s.liveCaptions).toContain('Yes.');
    update({ type: 'duplex.state', state: 'speaking' });
    expect(s.liveCaptions).toBe('');
    delta('New');
    delta(' reply');
    expect(s.liveCaptions).toBe('New reply');
    update({ type: 'duplex.state', state: 'paused' });
    delta('Early');
    update({ type: 'duplex.state', state: 'speaking' });
    delta(' words');
    expect(s.liveCaptions).toBe('Early words');
    delta('Fresh', 2);
    expect(s.liveCaptions).toBe('Fresh');
    update({ type: 'duplex.state', state: 'speaking', gen_epoch: 3 });
    update({ type: 'duplex.text.delta', text: 'Again' });
    expect(s.liveCaptions).toBe('Again');
  });

  it('frames continuous arbitrary chunks with exact PCM boundaries, latest JPEG and one-shot flags', () => {
    const units: Uint8Array[] = [];
    const f = new DuplexUnitFramer(u => units.push(u));
    const pcm = Int16Array.from({ length: 48000 }, (_, i) => i - 25000);
    f.push(pcm.subarray(0, 15999));
    expect(units).toHaveLength(0);
    f.setVideo(new Uint8Array([0]));
    f.setVideo(new Uint8Array([255, 216, 255, 217]));
    f.interrupt();
    f.push(pcm.subarray(15999, 17411));
    f.setVideo();
    f.endUtterance();
    f.push(pcm.subarray(17411));
    expect(units).toHaveLength(3);
    for (const [i, unit] of units.entries()) {
      const header = new DataView(unit.buffer);
      expect(unit[0]).toBe(17);
      expect([1, 5, 9, 13].map(p => header.getUint32(p, true))).toEqual([i + 1, [3, 4, 0][i], 32000, i ? 0 : 4]);
      expect(unit.length).toBe(i ? 32017 : 32021);
      const expected = new Uint8Array(pcm.buffer, i * 32000, 32000);
      expect(unit.subarray(17, 32017).every((v, j) => v === expected[j])).toBe(true);
    }
    expect([...units[0].slice(-4)]).toEqual([255, 216, 255, 217]);
  });

  it('reads native little-endian PCM and legacy network-order PCM', () => {
    const native = new Uint8Array([3, 7, 0, 0, 0, 192, 93, 0, 0, 42, 0]);
    expect(decodeServerBinary(native)).toEqual(decodeServerBinary(encodeTtsAudio(7, 24000, new Int16Array([42]))));
  });

  it('keeps sending while speaking, interrupts locally, drops stale audio and returns to turns', async () => {
    vi.stubGlobal('navigator', { mediaDevices: {} });
    const send = vi.fn(), flush = vi.fn(), enqueuePcm = vi.fn();
    const socket = { readyState: 1, send, close: vi.fn() } as unknown as CallSocket;
    const view = { call_id: 'c', conversation_id: 'v', ws_path: '/', model: 'voice', audio_in: true,
      call_mode: 'full_duplex', video_enabled: false, state: 'listening', epoch: 0 };
    const backend = { startCall: async () => view, openCallSocket: () => socket, endCall: async () => view } as unknown as ChatBackend;
    const ctrl = new CallSessionController({ backend, pingIntervalMs: 0, createAudio: () => ({
      startMic: async () => {}, stopMic() {}, flush, enqueuePcm, setMicMuted() {}, setSpeakerMuted() {},
      setVolume() {}, isPlaying: () => false, dispose() {},
    }) });
    const event = (obj: object) => socket.onmessage?.({ data: JSON.stringify(obj) });
    try {
      await ctrl.start('v');
      socket.onopen?.();
      event({ type: 'session.ready', ...view });
      event({ type: 'duplex.thinking.delta', gen_epoch: 7, delta: 'Checking' });
      expect(ctrl.snapshot).toMatchObject({ phase: 'thinking', liveThinking: 'Checking', canListen: true });
      event({ type: 'duplex.state', state: 'speaking', gen_epoch: 7, p_speak: 0.81 });
      expect(ctrl.snapshot).toMatchObject({ phase: 'speaking', pSpeak: 0.81, canListen: true });
      const audio = new Uint8Array([3, 7, 0, 0, 0, 192, 93, 0, 0, 42, 0]);
      socket.onmessage?.({ data: audio.buffer });
      ctrl.handleMicChunk(new Int16Array(16000));
      expect(send.mock.calls[0][0].length).toBe(32017);
      flush.mockClear();
      ctrl.interrupt();
      event({ type: 'duplex.thinking.delta', gen_epoch: 7, delta: 'Stale' });
      expect(ctrl.snapshot).toMatchObject({ phase: 'listening', liveThinking: '' });
      expect(flush).toHaveBeenCalledOnce();
      expect(JSON.parse(send.mock.calls[1][0])).toEqual({ type: 'duplex.interrupt', reason: 'user_interrupt' });
      socket.onmessage?.({ data: audio.buffer });
      expect(enqueuePcm).toHaveBeenCalledOnce();
      ctrl.handleMicChunk(new Int16Array(16000));
      expect(send.mock.calls[2][0][5]).toBe(1);
      await ctrl.commitInput('hello');
      expect(JSON.parse(send.mock.calls[3][0]).type).toBe('duplex.text_inject');
      event({ type: 'duplex.state', state: 'speaking', gen_epoch: 8 });
      event({ type: 'duplex.text.delta', delta: 'live caption', gen_epoch: 8 });
      expect(ctrl.snapshot.liveCaptions).toBe('live caption');
      for (let i = 0; i < 10; i++) ctrl.handleMicChunk(new Int16Array(1600).fill(5000));
      expect(JSON.parse(send.mock.calls[4][0])).toEqual({ type: 'duplex.interrupt', reason: 'barge_in' });
      expect(send.mock.calls[5][0][5] & 1).toBe(1);
      event({ type: 'duplex.context_limit' });
      expect(JSON.parse(send.mock.calls[6][0]).type).toBe('duplex.reset');
      event({ type: 'duplex.thinking.delta', delta: 'Another response' });
      expect(ctrl.snapshot.liveThinking).toBe('Another response');
      event({ type: 'session.ready', ...view, call_mode: 'turn_based', mode_notice: 'Using turns' });
      event({ type: 'duplex.thinking.delta', delta: 'Late' });
      expect(ctrl.snapshot).toMatchObject({ callMode: 'turn_based', mediaNotice: 'Using turns', liveThinking: '' });
    } finally {
      await ctrl.end();
      vi.unstubAllGlobals();
    }
  });
});
