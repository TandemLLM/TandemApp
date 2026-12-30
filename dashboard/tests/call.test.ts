// Unit tests for Live Interactive Video + Voice Call modules:
// call-wire.ts codecs, call-audio.ts resampler/PCM, call-vad.ts speech/silence/barge-in,
// call-capture.ts helpers, and call-session.ts state machine + epoch-filtered barge-in.

import { readFileSync } from 'node:fs';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { QseChat } from '../src/chat/view';
import { QseChatComposer } from '../src/chat/composer';
import { CallAudioRuntime } from '../src/chat/call-audio-runtime';
import type { TemplateResult } from 'lit';
import {
  BIN_MIC_AUDIO,
  BIN_TTS_AUDIO,
  BIN_VIDEO_FRAME,
  CALL_PROTOCOL_VERSION,
  decodeClientBinary,
  decodeServerBinary,
  encodeMicAudio,
  encodeTtsAudio,
  encodeVideoFrame,
  MAX_AUDIO_FRAME_BYTES,
  MAX_VIDEO_FRAME_BYTES,
  MIC_SAMPLE_RATE,
  parseServerJson,
  TTS_SAMPLE_RATE,
  type CallServerMsg,
  type CallSessionView,
} from '../src/chat/call-wire';
import { CallAudioEngine, downsampleTo16kPcm16, pcm16BytesToFloat32, StreamingDownsampler, type CallAudioCallbacks, type CallAudioController } from '../src/chat/call-audio';
import { computeMeterBars, computeRms, VoiceActivityDetector, type VadOptions } from '../src/chat/call-vad';
import { CallMediaCapture, diagnoseMediaError, fitDimensions, type CallCaptureController, type CapturedFrame } from '../src/chat/call-capture';
import { CallSessionController, type CallSocket } from '../src/chat/call-session';
import type { ChatBackend } from '../src/chat/backend';
import { MockChatBackend } from '../src/chat/mock';
import { RemoteChatBackend } from '../src/chat/remote';
import { applyEvent } from '../src/chat/store';
import type { Conversation, TurnStats } from '../src/chat/types';

function sineInt16(samples: number, amp: number, freqHz = 440, sampleRate = MIC_SAMPLE_RATE): Int16Array {
  const out = new Int16Array(samples);
  for (let i = 0; i < samples; i++) {
    out[i] = Math.round(Math.sin((2 * Math.PI * freqHz * i) / sampleRate) * amp * 32767);
  }
  return out;
}

function silenceInt16(samples: number): Int16Array {
  return new Int16Array(samples);
}

// ---- 1. call-wire.ts --------------------------------------------------------------------------

describe('call-wire binary & JSON codecs', () => {
  it('round-trips 0x01 mic PCM16 frames with big-endian header and little-endian samples', () => {
    const samples = new Int16Array([0, 1234, -1234, 32767, -32768]);
    const wire = encodeMicAudio(0x01020304, samples);

    expect(wire[0]).toBe(BIN_MIC_AUDIO);
    // Network big-endian uint32 seq
    expect(wire[1]).toBe(0x01);
    expect(wire[2]).toBe(0x02);
    expect(wire[3]).toBe(0x03);
    expect(wire[4]).toBe(0x04);
    expect(wire.byteLength).toBe(5 + samples.length * 2);

    const decoded = decodeClientBinary(wire);
    expect(decoded.type).toBe(BIN_MIC_AUDIO);
    if (decoded.type === BIN_MIC_AUDIO) {
      expect(decoded.seq).toBe(0x01020304);
      const dv = new DataView(decoded.pcm.buffer, decoded.pcm.byteOffset, decoded.pcm.byteLength);
      expect(dv.getInt16(0, true)).toBe(0);
      expect(dv.getInt16(2, true)).toBe(1234);
      expect(dv.getInt16(4, true)).toBe(-1234);
      expect(dv.getInt16(6, true)).toBe(32767);
      expect(dv.getInt16(8, true)).toBe(-32768);
    }
  });

  it('round-trips 0x02 video JPEG keyframes with big-endian seq, width, height', () => {
    const fakeJpeg = new Uint8Array([0xff, 0xd8, 0xff, 0xe0, 0x11, 0x22, 0xff, 0xd9]);
    const wire = encodeVideoFrame(42, 768, 432, fakeJpeg);

    expect(wire[0]).toBe(BIN_VIDEO_FRAME);
    const dv = new DataView(wire.buffer, wire.byteOffset, wire.byteLength);
    expect(dv.getUint32(1, false)).toBe(42);
    expect(dv.getUint16(5, false)).toBe(768);
    expect(dv.getUint16(7, false)).toBe(432);

    const decoded = decodeClientBinary(wire);
    expect(decoded.type).toBe(BIN_VIDEO_FRAME);
    if (decoded.type === BIN_VIDEO_FRAME) {
      expect(decoded.seq).toBe(42);
      expect(decoded.width).toBe(768);
      expect(decoded.height).toBe(432);
      expect(Array.from(decoded.jpeg)).toEqual(Array.from(fakeJpeg));
    }
  });

  it('round-trips 0x03 server TTS PCM16 frames and aligns odd payloads cleanly', () => {
    const pcm = new Int16Array([500, -500, 1000]);
    const wire = encodeTtsAudio(7, TTS_SAMPLE_RATE, pcm);
    const decoded = decodeServerBinary(wire);
    expect(decoded.type).toBe(BIN_TTS_AUDIO);
    expect(decoded.epoch).toBe(7);
    expect(decoded.sampleRate).toBe(24000);
    expect(decoded.pcm.byteLength).toBe(6);

    // Odd trailing byte should be trimmed down to an even 2-byte PCM16 boundary
    const odd = new Uint8Array(wire.byteLength + 1);
    odd.set(wire);
    odd[odd.byteLength - 1] = 0xaa;
    expect(decodeServerBinary(odd).pcm.byteLength).toBe(6);
  });

  it('rejects oversized, empty, truncated, or unknown binary frames', () => {
    expect(() => encodeMicAudio(1, new Uint8Array(MAX_AUDIO_FRAME_BYTES + 2))).toThrow();
    expect(() => encodeVideoFrame(1, 640, 360, new Uint8Array(0))).toThrow();
    expect(() => encodeVideoFrame(1, 640, 360, new Uint8Array(MAX_VIDEO_FRAME_BYTES + 1))).toThrow();
    expect(() => decodeServerBinary(new Uint8Array(0))).toThrow();
    expect(() => decodeServerBinary(new Uint8Array([BIN_TTS_AUDIO, 0, 0, 1]))).toThrow();
    expect(() => decodeServerBinary(new Uint8Array([0x09, 0, 0, 0, 1, 0, 0, 0, 1]))).toThrow();
    expect(parseServerJson('not-json')).toBeNull();
    expect(parseServerJson('{"type":"pong","t":12}')).toEqual({ type: 'pong', t: 12 });
  });
});

// ---- 2. call-audio.ts helpers -----------------------------------------------------------------

describe('call-audio resampling and PCM16 helpers', () => {
  it('downsamples 48 kHz Float32 cleanly to 16 kHz PCM16', () => {
    const src = new Float32Array(4800); // 100 ms @ 48 kHz
    src.fill(0.5);
    const out = downsampleTo16kPcm16(src, 48000, 16000);
    expect(out.length).toBe(1600);
    expect(out[0]).toBeGreaterThan(16300);
    expect(out[0]).toBeLessThanOrEqual(16384);
  });

  it('decodes unaligned little-endian PCM16 Uint8Array subarrays to Float32', () => {
    const buf = new Uint8Array(7);
    const view = new DataView(buf.buffer);
    // Start at odd offset 1 to verify DataView handles non-2-byte-aligned views safely
    view.setInt16(1, 16384, true);
    view.setInt16(3, -32768, true);
    const sub = buf.subarray(1, 5);
    const f = pcm16BytesToFloat32(sub);
    expect(f.length).toBe(2);
    expect(f[0]).toBeCloseTo(0.5, 4);
    expect(f[1]).toBeCloseTo(-1.0, 4);
  });

  it('StreamingDownsampler preserves exact sample count across 128-sample AudioWorklet quanta', () => {
    const ds = new StreamingDownsampler(16000);
    // 375 quanta * 128 samples = 48,000 samples (1.0 s @ 48 kHz) -> must yield exactly 16,000 samples @ 16 kHz
    let total = 0;
    const block = new Float32Array(128).fill(0.25);
    for (let i = 0; i < 375; i++) {
      total += ds.push(block, 48000).length;
    }
    expect(total).toBe(16000);
  });
});

// ---- 3. call-vad.ts ---------------------------------------------------------------------------

describe('VoiceActivityDetector speech, silence, barge-in, and 12-bar meter', () => {
  it('learns the idle noise floor and recovers when the room goes quiet', () => {
    const vad = new VoiceActivityDetector();
    const hum = sineInt16(1600, 0.027, 500);
    const softVoice = sineInt16(1600, 0.06, 500);
    for (let i = 0; i < 50; i++) vad.process(hum);
    for (let i = 0; i < 5; i++) expect(vad.process(softVoice).speaking).toBe(false);
    for (let i = 0; i < 30; i++) vad.process(silenceInt16(1600));
    vad.process(softVoice);
    expect(vad.process(softVoice).speechStarted).toBe(true);
  });

  it('reports the pause at 250 ms and excludes trailing silence from duration', () => {
    const onSpeechEnd = vi.fn();
    const vad = new VoiceActivityDetector({ onSpeechEnd });
    vad.process(sineInt16(5120, 0.2));
    expect(vad.process(silenceInt16(3984)).finishing).toBe(false);
    expect(vad.process(silenceInt16(16)).finishing).toBe(true);
    expect(vad.process(silenceInt16(16000))).toMatchObject({ speechEnded: true, finishing: false });
    expect(onSpeechEnd).toHaveBeenCalledWith(320);
  });

  it('triggers speech start after sustained speech and speech end after hang-time silence', () => {
    const onStart = vi.fn();
    const onEnd = vi.fn();
    const vad = new VoiceActivityDetector({
      speechThreshold: 0.022,
      speechMinMs: 160,
      silenceEndMs: 700,
      onSpeechStart: onStart,
      onSpeechEnd: onEnd,
    });

    const frame100ms = 1600;
    // Brief 100 ms transient click should not trigger speech start
    vad.process(sineInt16(frame100ms, 0.2), MIC_SAMPLE_RATE);
    expect(onStart).not.toHaveBeenCalled();
    vad.process(silenceInt16(frame100ms), MIC_SAMPLE_RATE);
    expect(vad.speaking).toBe(false);

    // Sustained 300 ms speech -> fires onSpeechStart once
    for (let i = 0; i < 3; i++) vad.process(sineInt16(frame100ms, 0.2), MIC_SAMPLE_RATE);
    expect(onStart).toHaveBeenCalledTimes(1);
    expect(vad.speaking).toBe(true);

    // 500 ms silence -> still inside hang-time
    for (let i = 0; i < 5; i++) vad.process(silenceInt16(frame100ms), MIC_SAMPLE_RATE);
    expect(onEnd).not.toHaveBeenCalled();
    expect(vad.speaking).toBe(true);

    // 200 ms more silence (total 700 ms) -> fires onSpeechEnd
    for (let i = 0; i < 2; i++) vad.process(silenceInt16(frame100ms), MIC_SAMPLE_RATE);
    expect(onEnd).toHaveBeenCalledTimes(1);
    expect(vad.speaking).toBe(false);
  });

  it('requires higher sustained energy for barge-in while assistant is speaking', () => {
    const onBargeIn = vi.fn();
    const onEnd = vi.fn();
    const vad = new VoiceActivityDetector({
      speechThreshold: 0.02,
      bargeInThreshold: 0.05,
      bargeInMinMs: 200,
      silenceEndMs: 400,
      onBargeIn,
      onSpeechEnd: onEnd,
    });

    const frame100ms = 1600;
    // Low echo (~0.03 RMS) during assistant speech must NOT barge in
    for (let i = 0; i < 5; i++) {
      vad.process(sineInt16(frame100ms, 0.04), MIC_SAMPLE_RATE, { assistantSpeaking: true });
    }
    expect(onBargeIn).not.toHaveBeenCalled();

    // Loud sustained user voice (~0.21 RMS) for 200 ms -> fires barge-in once
    vad.process(sineInt16(frame100ms, 0.3), MIC_SAMPLE_RATE, { assistantSpeaking: true });
    expect(onBargeIn).not.toHaveBeenCalled();
    const r = vad.process(sineInt16(frame100ms, 0.3), MIC_SAMPLE_RATE, { assistantSpeaking: true });
    expect(r.bargedIn).toBe(true);
    expect(onBargeIn).toHaveBeenCalledTimes(1);
    expect(vad.speaking).toBe(true);

    // Now assistant stopped speaking; silence ends the interrupting utterance cleanly
    for (let i = 0; i < 4; i++) {
      vad.process(silenceInt16(frame100ms), MIC_SAMPLE_RATE, { assistantSpeaking: false });
    }
    expect(onEnd).toHaveBeenCalledTimes(1);
  });

  it('computes 12 normalized meter bars in [0, 1] with exact zeros on silence', () => {
    const quiet = computeMeterBars(silenceInt16(1600), MIC_SAMPLE_RATE, 12);
    expect(quiet).toHaveLength(12);
    expect(quiet.every((v) => v === 0)).toBe(true);
    expect(computeRms(silenceInt16(1600))).toBe(0);

    const voiced = computeMeterBars(sineInt16(1600, 0.25, 500), MIC_SAMPLE_RATE, 12);
    expect(voiced).toHaveLength(12);
    expect(voiced.every((v) => v >= 0 && v <= 1)).toBe(true);
    expect(Math.max(...voiced)).toBeGreaterThan(0.2);
  });
});

// ---- 4. call-capture.ts helpers ---------------------------------------------------------------

describe('call-capture pure helpers', () => {
  it('scales dimensions preserving aspect ratio and even pixel alignment', () => {
    expect(fitDimensions(1920, 1080, 640, 360)).toEqual({ width: 640, height: 360 });
    expect(fitDimensions(1280, 720, 768, 432)).toEqual({ width: 768, height: 432 });
    expect(fitDimensions(320, 240, 640, 360)).toEqual({ width: 320, height: 240 });
  });

  it('maps media DOMExceptions to clear user diagnostics', () => {
    expect(diagnoseMediaError({ name: 'NotAllowedError' }, 'microphone').kind).toBe('permission_denied');
    expect(diagnoseMediaError({ name: 'NotAllowedError' }, 'screen').kind).toBe('cancelled');
    expect(diagnoseMediaError({ name: 'NotFoundError' }, 'camera').kind).toBe('device_not_found');
  });
});

// ---- 5. call-session.ts state machine & barge-in epoch filtering ------------------------------

class FakeSocket implements CallSocket {
  readyState = 1;
  binaryType = 'arraybuffer';
  onopen: ((ev?: unknown) => void) | null = null;
  onmessage: ((ev: { data: string | ArrayBuffer | Blob }) => void) | null = null;
  onerror: ((ev?: unknown) => void) | null = null;
  onclose: ((ev?: unknown) => void) | null = null;
  sentText: unknown[] = [];
  sentBinary: Uint8Array[] = [];
  closed = false;

  send(data: string | ArrayBuffer | ArrayBufferView): void {
    if (typeof data === 'string') {
      this.sentText.push(JSON.parse(data));
    } else if (data instanceof ArrayBuffer) {
      this.sentBinary.push(new Uint8Array(data));
    } else {
      this.sentBinary.push(new Uint8Array(data.buffer, data.byteOffset, data.byteLength));
    }
  }
  close(): void {
    this.closed = true;
    this.readyState = 3;
    this.onclose?.();
  }
  emitServerJson(msg: CallServerMsg): void {
    this.onmessage?.({ data: JSON.stringify(msg) });
  }
  emitServerBinary(bytes: Uint8Array): void {
    const ab = bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) as ArrayBuffer;
    this.onmessage?.({ data: ab });
  }
}

function makeSessionRig(vadOptions?: VadOptions) {
  const socket = new FakeSocket();
  let audioCbs: CallAudioCallbacks = {};
  const audio: CallAudioController & {
    enqueued: { sampleRate: number; bytes: number }[];
    flushed: number;
    disposed: boolean;
  } = {
    enqueued: [],
    flushed: 0,
    disposed: false,
    startMic: vi.fn(async () => undefined),
    stopMic: vi.fn(),
    setMicMuted: vi.fn(),
    enqueuePcm: vi.fn((pcm: Uint8Array, sampleRate = TTS_SAMPLE_RATE) => {
      audio.enqueued.push({ sampleRate, bytes: pcm.byteLength });
      audioCbs.onPlaybackChange?.(true);
    }),
    flush: vi.fn(() => {
      audio.flushed += 1;
      audioCbs.onPlaybackChange?.(false);
    }),
    setSpeakerMuted: vi.fn(),
    setVolume: vi.fn(),
    isPlaying: () => false,
    dispose: vi.fn(() => {
      audio.disposed = true;
    }),
  };

  let frameCb: ((f: CapturedFrame) => void) | null = null;
  const capture: CallCaptureController & { disposed: boolean } = {
    cameraStream: null,
    screenStream: null,
    activeStream: null,
    pipStream: null,
    facingMode: 'user',
    cameraDeviceId: null,
    disposed: false,
    listDevices: vi.fn(async () => ({ cameras: [], mics: [] })),
    startCamera: vi.fn(async () => ({} as MediaStream)),
    stopCamera: vi.fn(),
    flipCamera: vi.fn(async () => null),
    startScreen: vi.fn(async () => ({} as MediaStream)),
    stopScreen: vi.fn(),
    startSampling: vi.fn((cb) => {
      frameCb = cb;
    }),
    stopSampling: vi.fn(() => {
      frameCb = null;
    }),
    captureNow: vi.fn(async () => null),
    dispose: vi.fn(() => {
      capture.disposed = true;
    }),
  };

  const sessionView: CallSessionView = {
    call_id: 'call_01',
    conversation_id: 'conv_01',
    ws_path: '/v1/chat-app/conversations/conv_01/calls/call_01/ws',
    model: 'qwen-omni',
    node: 'node-a',
    status: 'active',
    state: 'listening',
    epoch: 0,
    mode: 'video',
    voice: null,
    thinking: true,
    tools_enabled: true,
    video_enabled: true,
    speak_tool_cues: true,
    tts_available: true,
    audio_in: true,
    protocol_version: CALL_PROTOCOL_VERSION,
    started_at: new Date().toISOString(),
    ended_at: null,
    turns: [],
  };

  const backend = {
    kind: 'remote' as const,
    startCall: vi.fn(async (_cid: string, opts?: { mode?: 'video' | 'audio'; video_enabled?: boolean }) => ({
      ...sessionView,
      mode: opts?.mode ?? sessionView.mode,
      video_enabled: opts?.video_enabled ?? (opts?.mode ? opts.mode !== 'audio' : sessionView.video_enabled),
    })),
    getCall: vi.fn(async () => sessionView),
    cancelCall: vi.fn(async () => ({ call_id: 'call_01', epoch: 1, state: 'listening' })),
    endCall: vi.fn(async () => ({ ...sessionView, status: 'ended', state: 'ended' as const })),
    callWsUrl: vi.fn((p: string) => `wss://example.test${p}`),
  } as unknown as ChatBackend;

  const ctrl = new CallSessionController({
    backend,
    vadOptions,
    createSocket: () => socket,
    createAudio: (cbs) => {
      audioCbs = cbs;
      return audio;
    },
    createCapture: () => capture,
    pingIntervalMs: 0,
  });

  return { ctrl, socket, audio, capture, backend, finishPlayback: () => audioCbs.onPlaybackChange?.(false), triggerFrame: (f: CapturedFrame) => frameCb?.(f) };
}

function mockMediaSupport() {
  beforeEach(() => { vi.stubGlobal('navigator', { mediaDevices: {} }); });
  afterEach(() => { vi.unstubAllGlobals(); });
}

describe('CallSessionController state machine, tools, permissions, and barge-in', () => {
  mockMediaSupport();
  it('records duplex replies and tool-only turns once without disrupting current speech', async () => {
    const { ctrl, socket, audio, backend } = makeSessionRig();
    const view = await ctrl.start('conv_01');
    expect(vi.mocked(backend.startCall).mock.calls[0][1]?.thinking).toBeUndefined();
    socket.onopen?.();
    socket.emitServerJson({ ...view!, type: 'session.ready', call_mode: 'full_duplex' });
    expect(ctrl.snapshot.thinking).toBe(true);
    socket.emitServerJson({ type: 'duplex.state', state: 'speaking', gen_epoch: 1 });
    socket.emitServerJson({ type: 'duplex.text.delta', delta: 'First.', gen_epoch: 1 });
    const done: CallServerMsg = { type: 'turn.done', turn_id: 'one', epoch: 1, assistant_message_id: 'response',
      text: 'First.', reasoning: '', tool_calls: [], interrupted: false, ttfa_ms: null, tts_rtf: null };
    socket.emitServerJson(done);
    socket.emitServerJson(done);
    socket.emitServerJson({ type: 'duplex.state', state: 'listening', gen_epoch: 1 });
    socket.emitServerJson({ type: 'duplex.state', state: 'speaking', gen_epoch: 1 });
    socket.emitServerJson({ type: 'duplex.text.delta', delta: 'Next', gen_epoch: 1 });
    const flushes = audio.flushed;
    const tool = { call_id: 'task', name: 'delegate_task', status: 'done', summary: 'Started' };
    socket.emitServerJson({ ...done, turn_id: 'two', assistant_message_id: 'tools', text: '', tool_calls: [tool] });
    expect(ctrl.snapshot).toMatchObject({
      turnsCompleted: 2, phase: 'speaking', liveCaptions: 'Next', epoch: 1,
      transcript: [{ id: 'response', role: 'assistant', text: 'First.' }, { id: 'tools', toolCalls: [tool] }],
    });
    expect(audio.flushed).toBe(flushes);
    await ctrl.end();
  });

  it('keeps companion selection local through ready replies, live playback and duplex updates', async () => {
    const { ctrl, socket, backend, audio, capture } = makeSessionRig();
    const view = await backend.getCall('conv_01', 'call_01');
    const admission = { ...view, companion_id: 'fox', video_enabled: false, call_mode: 'full_duplex' } as const;
    vi.mocked(backend.startCall).mockResolvedValueOnce(admission);
    audio.setCompanionActive = vi.fn();
    await ctrl.start('conv_01');
    socket.onopen?.();
    expect(ctrl.snapshot.companionId).toBe('fox');
    socket.emitServerJson({ ...admission, type: 'session.ready' });
    ctrl.setCompanionActive(true);
    expect(audio.setCompanionActive).toHaveBeenLastCalledWith(true);
    socket.emitServerBinary(encodeTtsAudio(2, TTS_SAMPLE_RATE, sineInt16(480, 0.3)));
    const flushes = audio.flushed, sent = socket.sentText.length;
    ctrl.setCompanion('kitten');
    socket.emitServerJson({ ...admission, type: 'session.ready' });
    expect(ctrl.snapshot).toMatchObject({
      companionId: 'kitten', callMode: 'full_duplex', assistantAudioActive: true, interruptSerial: 0,
    });
    ctrl.setCompanion('off');
    expect(audio.setCompanionActive).toHaveBeenLastCalledWith(false);
    expect(ctrl.snapshot.companionId).toBe('off');
    expect(ctrl.playbackProbe).toBeNull();
    expect(audio.flushed).toBe(flushes);
    expect(socket.sentText).toHaveLength(sent);
    expect(audio.startMic).toHaveBeenCalledOnce();
    expect(capture.startCamera).not.toHaveBeenCalled();
    ctrl.interrupt();
    expect(ctrl.snapshot.interruptSerial).toBe(1);
    await ctrl.end();
  });

  it('counts genuine interrupts independently of normal epoch advances and uses the default companion', async () => {
    const { ctrl, socket } = makeSessionRig();
    ctrl.interrupt();
    await ctrl.start('conv_01', { mode: 'audio' });
    socket.onopen?.();
    expect(ctrl.snapshot).toMatchObject({ companionId: 'shiba', interruptSerial: 0 });
    socket.emitServerJson({ type: 'turn.start', epoch: 1, turn_id: 'unit', user_message_id: 'msg', has_audio: true, frames_attached: 0 });
    socket.emitServerJson({ type: 'tts.start', epoch: 2, sample_rate: TTS_SAMPLE_RATE });
    socket.emitServerBinary(encodeTtsAudio(2, TTS_SAMPLE_RATE, sineInt16(480, 0.3)));
    expect(ctrl.snapshot).toMatchObject({ epoch: 2, interruptSerial: 0, assistantAudioActive: true });
    const onRelease = vi.fn();
    const unsubscribe = ctrl.subscribe(s => {
      if (!s.assistantAudioActive) onRelease(s.interruptSerial);
    });
    ctrl.interrupt({ keepVadSpeech: true });
    expect(onRelease).toHaveBeenNthCalledWith(1, 1);
    unsubscribe();
    socket.emitServerJson({ type: 'state', epoch: 4, state: 'thinking' });
    expect(ctrl.snapshot).toMatchObject({ epoch: 4, interruptSerial: 1 });
    await ctrl.end();
    ctrl.interrupt();
    expect(ctrl.snapshot.interruptSerial).toBe(1);
  });

  it('handles full turn lifecycle: thinking -> tool -> permission -> result -> TTS -> transcript', async () => {
    const { ctrl, socket, audio, backend } = makeSessionRig();
    await ctrl.start('conv_01', { mode: 'audio', video_enabled: false });
    socket.onopen?.();
    socket.emitServerJson({
      type: 'session.ready',
      call_id: 'call_01',
      conversation_id: 'conv_01',
      model: 'qwen-omni',
      node: 'node-a',
      thinking: true,
      tools_enabled: true,
      video_enabled: false,
      speak_tool_cues: true,
      tts_available: true,
      protocol_version: CALL_PROTOCOL_VERSION,
    });
    expect(ctrl.snapshot.phase).toBe('listening');

    await ctrl.sendText('Check the build status');
    expect(socket.sentText).toContainEqual({
      type: 'input.commit',
      commit_id: expect.any(String),
      text: 'Check the build status',
      include_video: false,
      thinking: true,
      tools: true,
    });

    socket.emitServerJson({
      type: 'turn.start',
      turn_id: 't1',
      epoch: 1,
      user_message_id: 'm_u1',
      has_audio: false,
      frames_attached: 0,
    });
    socket.emitServerJson({ type: 'state', state: 'thinking', epoch: 1 });
    socket.emitServerJson({ type: 'thinking.delta', epoch: 1, text: 'Let me inspect the workspace.' });
    expect(ctrl.snapshot.phase).toBe('thinking');
    expect(ctrl.snapshot.liveThinking).toBe('Let me inspect the workspace.');

    socket.emitServerJson({
      type: 'tool.call',
      epoch: 1,
      call_id: 'tc_1',
      name: 'bash',
      label: 'Running pytest',
      arguments: '{"command":"pytest"}',
    });
    expect(ctrl.snapshot.phase).toBe('tool_running');
    expect(ctrl.snapshot.liveTools).toHaveLength(1);
    expect(ctrl.snapshot.liveTools[0].status).toBe('running');

    socket.emitServerJson({
      type: 'permission.request',
      epoch: 1,
      id: 'tc_1',
      name: 'bash',
      summary: 'Run pytest in sandbox',
      risk: 'exec',
    });
    expect(ctrl.snapshot.pendingPermission?.id).toBe('tc_1');
    expect(ctrl.snapshot.liveTools[0].status).toBe('asking');

    ctrl.replyPermission('tc_1', 'allow');
    expect(socket.sentText).toContainEqual({ type: 'permission.reply', id: 'tc_1', decision: 'allow' });
    expect(ctrl.snapshot.pendingPermission).toBeNull();

    socket.emitServerJson({
      type: 'tool.result',
      epoch: 1,
      call_id: 'tc_1',
      name: 'bash',
      status: 'done',
      summary: '12 passed',
    });
    expect(ctrl.snapshot.liveTools[0].status).toBe('done');
    expect(ctrl.snapshot.liveTools[0].summary).toBe('12 passed');

    socket.emitServerJson({ type: 'tts.start', epoch: 1, sample_rate: TTS_SAMPLE_RATE });
    socket.emitServerJson({ type: 'assistant.delta', epoch: 1, text: 'All 12 tests passed.' });
    socket.emitServerBinary(encodeTtsAudio(1, TTS_SAMPLE_RATE, sineInt16(480, 0.2, 440, TTS_SAMPLE_RATE)));
    expect(ctrl.snapshot.phase).toBe('speaking');
    expect(ctrl.snapshot.liveCaptions).toBe('All 12 tests passed.');
    expect(audio.enqueued).toHaveLength(1);
    expect(audio.enqueued[0].sampleRate).toBe(TTS_SAMPLE_RATE);

    socket.emitServerJson({ type: 'tts.end', epoch: 1, ttfa_ms: 320, rtf: 0.31 });
    socket.emitServerJson({
      type: 'turn.done',
      turn_id: 't1',
      epoch: 1,
      assistant_message_id: 'm_a1',
      text: 'All 12 tests passed.',
      reasoning: 'Let me inspect the workspace.',
      tool_calls: [{ call_id: 'tc_1', name: 'bash', status: 'done', summary: '12 passed' }],
      interrupted: false,
      ttfa_ms: 320,
      tts_rtf: 0.31,
    });
    socket.emitServerJson({ type: 'state', state: 'listening', epoch: 1 });

    expect(ctrl.snapshot.phase).toBe('speaking');
    expect(ctrl.snapshot.ttfaMs).toBe(320);
    expect(ctrl.snapshot.ttsRtf).toBe(0.31);
    expect(ctrl.snapshot.transcript).toHaveLength(2);
    expect(ctrl.snapshot.transcript[0].text).toBe('Check the build status');
    expect(ctrl.snapshot.transcript[1].text).toBe('All 12 tests passed.');

    await ctrl.end();
    expect(audio.disposed).toBe(true);
    expect(socket.closed).toBe(true);
    expect(backend.endCall).toHaveBeenCalledWith('conv_01', 'call_01');
  });

  it('immediately flushes audio and drops stale epoch frames on barge-in interrupt', async () => {
    const { ctrl, socket, audio } = makeSessionRig();
    await ctrl.start('conv_01', { mode: 'audio', video_enabled: false });
    socket.onopen?.();

    socket.emitServerJson({
      type: 'turn.start',
      turn_id: 't1',
      epoch: 1,
      user_message_id: 'm_u1',
      has_audio: true,
      frames_attached: 0,
    });
    socket.emitServerJson({ type: 'tts.start', epoch: 1, sample_rate: TTS_SAMPLE_RATE });
    socket.emitServerJson({ type: 'assistant.delta', epoch: 1, text: 'First sentence.' });
    socket.emitServerBinary(encodeTtsAudio(1, TTS_SAMPLE_RATE, sineInt16(480, 0.2, 440, TTS_SAMPLE_RATE)));
    expect(audio.enqueued).toHaveLength(1);

    // User triggers instant barge-in interrupt
    const flushedBefore = audio.flushed;
    ctrl.interrupt();
    expect(audio.flushed).toBe(flushedBefore + 1);
    expect(ctrl.snapshot.phase).toBe('cooldown');
    expect(ctrl.snapshot.epoch).toBe(2);
    expect(socket.sentText).toContainEqual({ type: 'turn.cancel' });

    // Stale epoch 1 binary audio & text deltas arriving in-flight MUST be dropped immediately
    socket.emitServerBinary(encodeTtsAudio(1, TTS_SAMPLE_RATE, sineInt16(480, 0.2, 440, TTS_SAMPLE_RATE)));
    socket.emitServerJson({ type: 'assistant.delta', epoch: 1, text: ' Stale trailing words.' });
    socket.emitServerJson({ type: 'thinking.delta', epoch: 1, text: 'Stale thought.' });
    expect(audio.enqueued).toHaveLength(1);
    expect(ctrl.snapshot.liveCaptions).toBe('First sentence.');
    expect(ctrl.snapshot.liveThinking).toBe('');

    // New epoch 2 audio and deltas ARE accepted
    socket.emitServerJson({
      type: 'turn.start',
      turn_id: 't2',
      epoch: 2,
      user_message_id: 'm_u2',
      has_audio: true,
      frames_attached: 0,
    });
    socket.emitServerJson({ type: 'assistant.delta', epoch: 2, text: 'New reply.' });
    socket.emitServerBinary(encodeTtsAudio(2, TTS_SAMPLE_RATE, sineInt16(480, 0.2, 440, TTS_SAMPLE_RATE)));
    expect(audio.enqueued).toHaveLength(2);
    expect(ctrl.snapshot.liveCaptions).toBe('New reply.');

    await ctrl.end();
  });

  it('streams 0x01 PCM with pre-roll and auto-commits on VAD speech end, and respects PTT mode', async () => {
    const { ctrl, socket } = makeSessionRig({ minUtteranceMs: 0, silenceEndMs: 700 });
    await ctrl.start('conv_01', { mode: 'audio', video_enabled: false });
    socket.onopen?.();

    const frame100ms = 1600;
    // VAD mode: 300 ms speech -> 700 ms silence -> streams binary 0x01 + sends input.commit
    for (let i = 0; i < 3; i++) ctrl.handleMicChunk(sineInt16(frame100ms, 0.2));
    for (let i = 0; i < 7; i++) ctrl.handleMicChunk(silenceInt16(frame100ms));

    expect(socket.sentBinary.length).toBeGreaterThanOrEqual(3);
    expect(decodeClientBinary(socket.sentBinary[0]).type).toBe(BIN_MIC_AUDIO);
    expect(socket.sentText.some((m) => (m as { type: string }).type === 'input.commit')).toBe(true);

    // Switch to PTT mode: sends media.clear(audio) and talking without holding PTT must NOT send audio or commit
    const binBefore = socket.sentBinary.length;
    const textBefore = socket.sentText.length;
    ctrl.setInputMode('ptt');
    for (let i = 0; i < 4; i++) ctrl.handleMicChunk(sineInt16(frame100ms, 0.2));
    for (let i = 0; i < 8; i++) ctrl.handleMicChunk(silenceInt16(frame100ms));
    expect(socket.sentBinary.length).toBe(binBefore);
    expect(socket.sentText.slice(textBefore)).toEqual([{ type: 'media.clear', audio: true }]);

    // Hold PTT -> send chunks -> release -> commits cleanly
    ctrl.beginPtt();
    ctrl.handleMicChunk(sineInt16(frame100ms, 0.2));
    ctrl.handleMicChunk(sineInt16(frame100ms, 0.2));
    ctrl.endPtt();
    expect(socket.sentBinary.length).toBe(binBefore + 2);
    expect(socket.sentText.slice(textBefore)).toContainEqual({
      type: 'input.commit',
      commit_id: expect.any(String),
      include_video: false,
      thinking: true,
      tools: true,
    });

    // Live settings toggle sends call.settings over WS
    ctrl.updateSettings({ thinking: false, tools: false, model: 'other-omni' });
    expect(socket.sentText).toContainEqual({
      type: 'call.settings',
      thinking: false,
      tools: false,
      model: 'other-omni',
    });

    await ctrl.end();
  });

  it('MockChatBackend exposes calls capabilities and completes a simulated live call turn', async () => {
    const mock = new MockChatBackend();
    const caps = await mock.capabilities();
    expect(caps.calls?.enabled).toBe(true);
    expect(caps.calls?.protocol_version).toBe(CALL_PROTOCOL_VERSION);

    const conv = await mock.createConversation();
    const ctrl = new CallSessionController({
      backend: mock,
      createAudio: () => ({
        startMic: async () => undefined,
        stopMic: () => undefined,
        setMicMuted: () => undefined,
        enqueuePcm: () => undefined,
        flush: () => undefined,
        setSpeakerMuted: () => undefined,
        setVolume: () => undefined,
        isPlaying: () => false,
        dispose: () => undefined,
      }),
      createCapture: () => ({
        cameraStream: null,
        screenStream: null,
        activeStream: null,
        pipStream: null,
        facingMode: 'user',
        cameraDeviceId: null,
        listDevices: async () => ({ cameras: [], mics: [] }),
        startCamera: async () => ({} as MediaStream),
        stopCamera: () => undefined,
        flipCamera: async () => null,
        startScreen: async () => ({} as MediaStream),
        stopScreen: () => undefined,
        startSampling: () => undefined,
        stopSampling: () => undefined,
        captureNow: async () => null,
        dispose: () => undefined,
      }),
      pingIntervalMs: 0,
    });

    await ctrl.start(conv.id, { mode: 'audio', video_enabled: false });
    await new Promise((r) => setTimeout(r, 30));
    expect(ctrl.snapshot.phase).toBe('listening');

    await ctrl.sendText('Hello mock call');
    await new Promise((r) => setTimeout(r, 600));
    expect(ctrl.snapshot.turnsCompleted).toBe(1);
    expect(ctrl.snapshot.transcript.some((t) => t.role === 'assistant' && t.text.includes('Hello mock call'))).toBe(true);

    await ctrl.end();
    expect(ctrl.snapshot.phase).toBe('ended');
  });

  it('RemoteChatBackend.callWsUrl resolves relative ws_path against location', () => {
    const prev = globalThis.location;
    Object.defineProperty(globalThis, 'location', {
      value: { protocol: 'https:', host: 'tandem.example', origin: 'https://tandem.example' },
      configurable: true,
    });
    try {
      const remote = new RemoteChatBackend();
      expect(remote.callWsUrl('/v1/chat-app/conversations/c1/calls/k1/ws')).toBe(
        'wss://tandem.example/v1/chat-app/conversations/c1/calls/k1/ws',
      );
      expect(remote.callWsUrl('wss://already.example/ws')).toBe('wss://already.example/ws');
    } finally {
      Object.defineProperty(globalThis, 'location', { value: prev, configurable: true });
    }
  });
});

// ---- 6. Astra 6.3 regression tests: media leak, stale media clear, remote epoch advance ------

function makeFakeTrack(kind: 'audio' | 'video') {
  return {
    kind,
    enabled: true,
    onended: null as (() => void) | null,
    stop: vi.fn(),
    getSettings: () => ({ deviceId: `${kind}-dev-1` }),
  };
}

function makeFakeStream(kind: 'audio' | 'video') {
  const track = makeFakeTrack(kind);
  const stream = {
    getTracks: () => [track],
    getAudioTracks: () => (kind === 'audio' ? [track] : []),
    getVideoTracks: () => (kind === 'video' ? [track] : []),
  } as unknown as MediaStream;
  return { stream, track };
}

describe('Astra 6.3 regressions: teardown, async media races, media.clear, and remote epoch flush', () => {
  it('stops mic and camera tracks when server sends ended BEFORE ws.onclose (and on ws.onerror)', async () => {
    const { ctrl, socket, audio, capture } = makeSessionRig();
    await ctrl.start('conv_01', { mode: 'video', video_enabled: true });
    socket.onopen?.();
    expect(audio.disposed).toBe(false);
    expect(capture.disposed).toBe(false);

    // Server sends authoritative `ended` BEFORE ws.onclose fires
    socket.emitServerJson({ type: 'state', state: 'ended', epoch: 1, detail: 'remote_ended' });
    expect(ctrl.snapshot.phase).toBe('ended');
    expect(audio.disposed).toBe(true);
    expect(capture.disposed).toBe(true);
    expect(socket.closed).toBe(true);

    // Triggering ws.onclose afterwards must remain safe and idempotent
    socket.onclose?.();
    expect(ctrl.snapshot.cameraOn).toBe(false);
    expect(ctrl.snapshot.micReady).toBe(false);

    // Also verify ws.onerror disposes media & socket immediately
    const rig2 = makeSessionRig();
    await rig2.ctrl.start('conv_01', { mode: 'video', video_enabled: true });
    rig2.socket.onopen?.();
    rig2.socket.onerror?.();
    expect(rig2.ctrl.snapshot.phase).toBe('error');
    expect(rig2.audio.disposed).toBe(true);
    expect(rig2.capture.disposed).toBe(true);
    expect(rig2.socket.closed).toBe(true);
  });

  it('stops tracks immediately when pending getUserMedia / getDisplayMedia resolves AFTER end()', async () => {
    let resolveMic!: (s: MediaStream) => void;
    let resolveCam!: (s: MediaStream) => void;
    let resolveScreen!: (s: MediaStream) => void;

    const micDeferred = new Promise<MediaStream>((r) => {
      resolveMic = r;
    });
    const camDeferred = new Promise<MediaStream>((r) => {
      resolveCam = r;
    });
    const screenDeferred = new Promise<MediaStream>((r) => {
      resolveScreen = r;
    });

    const prevNav = globalThis.navigator;
    const prevWin = globalThis.window;
    const closeCtxSpy = vi.fn(async () => undefined);
    class FakeAudioContext {
      state = 'running';
      sampleRate = 48000;
      destination = {};
      audioWorklet: { addModule: () => Promise<void> } = { addModule: vi.fn(async () => undefined) };
      createMediaStreamSource = vi.fn(() => ({ connect: vi.fn(), disconnect: vi.fn() }));
      createGain = vi.fn(() => ({ gain: { value: 0 }, connect: vi.fn(), disconnect: vi.fn() }));
      createScriptProcessor = vi.fn(() => ({ onaudioprocess: null, connect: vi.fn(), disconnect: vi.fn() }));
      resume = vi.fn(async () => undefined);
      close = closeCtxSpy;
    }

    Object.defineProperty(globalThis, 'window', {
      value: { isSecureContext: true, AudioContext: FakeAudioContext, addEventListener: vi.fn(), removeEventListener: vi.fn() },
      configurable: true,
    });
    Object.defineProperty(globalThis, 'navigator', {
      value: {
        mediaDevices: {
          getUserMedia: vi.fn((c: { audio?: unknown; video?: unknown }) => (c.video ? camDeferred : micDeferred)),
          getDisplayMedia: vi.fn(() => screenDeferred),
          enumerateDevices: vi.fn(async () => []),
        },
      },
      configurable: true,
    });

    try {
      const audioEngine = new CallAudioEngine();
      const captureCtrl = new CallMediaCapture();
      const socket = new FakeSocket();
      const sessionView: CallSessionView = {
        call_id: 'call_race',
        conversation_id: 'conv_01',
        ws_path: '/v1/chat-app/conversations/conv_01/calls/call_race/ws',
        model: 'qwen-omni',
        node: 'node-a',
        status: 'active',
        state: 'listening',
        epoch: 0,
        mode: 'video',
        voice: null,
        thinking: true,
        tools_enabled: true,
        video_enabled: true,
        speak_tool_cues: true,
        tts_available: true,
        audio_in: true,
        protocol_version: CALL_PROTOCOL_VERSION,
        started_at: new Date().toISOString(),
        ended_at: null,
        turns: [],
      };
      const backend = {
        kind: 'remote' as const,
        startCall: vi.fn(async () => sessionView),
        getCall: vi.fn(async () => sessionView),
        cancelCall: vi.fn(async () => ({ call_id: 'call_race', epoch: 1, state: 'listening' })),
        endCall: vi.fn(async () => ({ ...sessionView, status: 'ended', state: 'ended' as const })),
        callWsUrl: vi.fn((p: string) => `wss://example.test${p}`),
      } as unknown as ChatBackend;

      const ctrl = new CallSessionController({
        backend,
        createSocket: () => socket,
        createAudio: () => audioEngine,
        createCapture: () => captureCtrl,
        pingIntervalMs: 0,
      });

      // Kick off start() (which awaits getUserMedia for mic) AND also pending camera & screen acquisitions
      const startPromise = ctrl.start('conv_01', { mode: 'video', video_enabled: true });
      const camPromise = captureCtrl.startCamera();
      const screenPromise = captureCtrl.startScreen();

      // Wait one microtask so startCall resolves and getUserMedia/getDisplayMedia are in flight
      await Promise.resolve();
      await Promise.resolve();

      // Hang up BEFORE any media promise resolves!
      await ctrl.end();

      // Now all three pending media promises resolve late
      const fakeMic = makeFakeStream('audio');
      const fakeCam = makeFakeStream('video');
      const fakeScreen = makeFakeStream('video');
      resolveMic(fakeMic.stream);
      resolveCam(fakeCam.stream);
      resolveScreen(fakeScreen.stream);

      await Promise.all([startPromise, camPromise, screenPromise]);

      // Every single resolved track MUST have been stopped immediately!
      expect(fakeMic.track.stop).toHaveBeenCalledTimes(1);
      expect(fakeCam.track.stop).toHaveBeenCalledTimes(1);
      expect(fakeScreen.track.stop).toHaveBeenCalledTimes(1);
      expect(captureCtrl.cameraStream).toBeNull();
      expect(captureCtrl.screenStream).toBeNull();

      // Also verify pending audioWorklet.addModule resolving AFTER dispose() stops tracks & closes AudioContext
      let resolveAddModule!: () => void;
      const addModuleDeferred = new Promise<void>((r) => {
        resolveAddModule = r;
      });
      const workletMic = makeFakeStream('audio');
      const workletCloseSpy = vi.fn(async () => undefined);
      class WorkletAudioContext extends FakeAudioContext {
        audioWorklet = { addModule: vi.fn(() => addModuleDeferred) };
        close = workletCloseSpy;
      }
      const prevWorkletNode = (globalThis as unknown as { AudioWorkletNode?: unknown }).AudioWorkletNode;
      Object.defineProperty(globalThis, 'AudioWorkletNode', { value: vi.fn(), configurable: true });
      Object.defineProperty(globalThis, 'window', {
        value: { isSecureContext: true, AudioContext: WorkletAudioContext, addEventListener: vi.fn(), removeEventListener: vi.fn() },
        configurable: true,
      });
      Object.defineProperty(globalThis, 'navigator', {
        value: {
          mediaDevices: {
            getUserMedia: vi.fn(async () => workletMic.stream),
            enumerateDevices: vi.fn(async () => []),
          },
        },
        configurable: true,
      });
      try {
        const audio2 = new CallAudioEngine();
        const micStart = audio2.startMic();
        await Promise.resolve();
        await Promise.resolve();
        audio2.dispose();
        resolveAddModule();
        await micStart;
        expect(workletMic.track.stop).toHaveBeenCalled();
        expect(workletCloseSpy).toHaveBeenCalled();
      } finally {
        Object.defineProperty(globalThis, 'AudioWorkletNode', { value: prevWorkletNode, configurable: true });
      }
    } finally {
      Object.defineProperty(globalThis, 'navigator', { value: prevNav, configurable: true });
      Object.defineProperty(globalThis, 'window', { value: prevWin, configurable: true });
    }
  });

  it('clears server video/audio buffers when screen share stops (UI or track.onended), camera turns off, or mic mutes', async () => {
    const prevNav = globalThis.navigator;
    const prevWin = globalThis.window;
    const fakeScreen = makeFakeStream('video');
    const fakeCam = makeFakeStream('video');
    Object.defineProperty(globalThis, 'window', {
      value: { isSecureContext: true, addEventListener: vi.fn(), removeEventListener: vi.fn() },
      configurable: true,
    });
    Object.defineProperty(globalThis, 'navigator', {
      value: {
        mediaDevices: {
          getUserMedia: vi.fn(async () => fakeCam.stream),
          getDisplayMedia: vi.fn(async () => fakeScreen.stream),
          enumerateDevices: vi.fn(async () => []),
        },
      },
      configurable: true,
    });

    try {
      const socket = new FakeSocket();
      let captureRef!: CallMediaCapture;
      const sessionView: CallSessionView = {
        call_id: 'call_media',
        conversation_id: 'conv_01',
        ws_path: '/v1/chat-app/conversations/conv_01/calls/call_media/ws',
        model: 'qwen-omni',
        node: 'node-a',
        status: 'active',
        state: 'listening',
        epoch: 0,
        mode: 'audio',
        voice: null,
        thinking: true,
        tools_enabled: true,
        video_enabled: false,
        speak_tool_cues: true,
        tts_available: true,
        audio_in: true,
        protocol_version: CALL_PROTOCOL_VERSION,
        started_at: new Date().toISOString(),
        ended_at: null,
        turns: [],
      };
      const backend = {
        kind: 'remote' as const,
        startCall: vi.fn(async () => sessionView),
        getCall: vi.fn(async () => sessionView),
        cancelCall: vi.fn(async () => ({ call_id: 'call_media', epoch: 1, state: 'listening' })),
        endCall: vi.fn(async () => ({ ...sessionView, status: 'ended', state: 'ended' as const })),
        callWsUrl: vi.fn((p: string) => `wss://example.test${p}`),
      } as unknown as ChatBackend;

      const ctrl = new CallSessionController({
        backend,
        createSocket: () => socket,
        createAudio: () => ({
          startMic: async () => undefined,
          stopMic: () => undefined,
          setMicMuted: () => undefined,
          enqueuePcm: () => undefined,
          flush: () => undefined,
          setSpeakerMuted: () => undefined,
          setVolume: () => undefined,
          isPlaying: () => false,
          dispose: () => undefined,
        }),
        createCapture: (opts) => {
          captureRef = new CallMediaCapture(opts);
          return captureRef;
        },
        pingIntervalMs: 0,
      });

      await ctrl.start('conv_01', { mode: 'audio', video_enabled: false });
      socket.onopen?.();

      // 1. Start screen share, then stop via browser native track.onended
      await ctrl.toggleScreen(true);
      expect(ctrl.snapshot.screenOn).toBe(true);
      expect(ctrl.snapshot.videoEnabled).toBe(true);
      const sentBeforeEnded = socket.sentText.length;
      fakeScreen.track.onended?.();
      expect(ctrl.snapshot.screenOn).toBe(false);
      expect(ctrl.snapshot.videoEnabled).toBe(false);
      expect(socket.sentText.slice(sentBeforeEnded)).toContainEqual({
        type: 'call.settings',
        video_enabled: false,
        clear_video: true,
      });
      expect(socket.sentText.slice(sentBeforeEnded)).toContainEqual({
        type: 'media.clear',
        video: true,
      });

      // 2. Start camera, then turn off via toggleCamera(false)
      await ctrl.toggleCamera(true);
      expect(ctrl.snapshot.cameraOn).toBe(true);
      expect(ctrl.snapshot.videoEnabled).toBe(true);
      const sentBeforeCamOff = socket.sentText.length;
      await ctrl.toggleCamera(false);
      expect(ctrl.snapshot.cameraOn).toBe(false);
      expect(ctrl.snapshot.videoEnabled).toBe(false);
      expect(socket.sentText.slice(sentBeforeCamOff)).toContainEqual({
        type: 'call.settings',
        video_enabled: false,
        clear_video: true,
      });
      expect(socket.sentText.slice(sentBeforeCamOff)).toContainEqual({
        type: 'media.clear',
        video: true,
      });

      // 3. Mute mic -> flushes local pre-roll and sends media.clear(audio: true)
      const sentBeforeMute = socket.sentText.length;
      ctrl.setMicMuted(true);
      expect(socket.sentText.slice(sentBeforeMute)).toContainEqual({
        type: 'media.clear',
        audio: true,
      });

      await ctrl.end();
    } finally {
      Object.defineProperty(globalThis, 'navigator', { value: prevNav, configurable: true });
      Object.defineProperty(globalThis, 'window', { value: prevWin, configurable: true });
    }
  });

  it('flushes playback and drops late epoch-1 0x03 audio frames when server remotely advances epoch 1 -> 2', async () => {
    const { ctrl, socket, audio } = makeSessionRig();
    await ctrl.start('conv_01', { mode: 'audio', video_enabled: false });
    socket.onopen?.();

    // Turn 1 begins and plays epoch 1 audio
    socket.emitServerJson({
      type: 'turn.start',
      turn_id: 't1',
      epoch: 1,
      user_message_id: 'm_u1',
      has_audio: true,
      frames_attached: 0,
    });
    socket.emitServerJson({ type: 'tts.start', epoch: 1, sample_rate: TTS_SAMPLE_RATE });
    socket.emitServerBinary(encodeTtsAudio(1, TTS_SAMPLE_RATE, sineInt16(480, 0.2, 440, TTS_SAMPLE_RATE)));
    expect(audio.enqueued).toHaveLength(1);

    // Server remotely interrupts (e.g. REST cancel or another client) -> advances epoch 1 -> 2 via `state`
    const flushesBefore = audio.flushed;
    socket.emitServerJson({ type: 'state', state: 'listening', epoch: 2 });
    expect(audio.flushed).toBe(flushesBefore + 1);
    expect(ctrl.snapshot.epoch).toBe(2);

    // Late epoch-1 binary 0x03 audio frames MUST be dropped!
    socket.emitServerBinary(encodeTtsAudio(1, TTS_SAMPLE_RATE, sineInt16(480, 0.2, 440, TTS_SAMPLE_RATE)));
    socket.emitServerBinary(encodeTtsAudio(1, TTS_SAMPLE_RATE, sineInt16(480, 0.2, 440, TTS_SAMPLE_RATE)));
    expect(audio.enqueued).toHaveLength(1);

    // Epoch-2 binary 0x03 audio frame IS accepted
    socket.emitServerBinary(encodeTtsAudio(2, TTS_SAMPLE_RATE, sineInt16(480, 0.2, 440, TTS_SAMPLE_RATE)));
    expect(audio.enqueued).toHaveLength(2);

    // Remote advance via tts.start epoch 3 ALSO flushes and drops epoch-2 audio
    const flushesBefore3 = audio.flushed;
    socket.emitServerJson({ type: 'tts.start', epoch: 3, sample_rate: TTS_SAMPLE_RATE });
    expect(audio.flushed).toBe(flushesBefore3 + 1);
    socket.emitServerBinary(encodeTtsAudio(2, TTS_SAMPLE_RATE, sineInt16(480, 0.2, 440, TTS_SAMPLE_RATE)));
    expect(audio.enqueued).toHaveLength(2);

    await ctrl.end();
  });

  // Round-2 P0 #2: mic track stopped immediately while suspended AudioContext.resume() never settles
  it('stops mic track and closes AudioContext immediately when dispose()/end() runs during hanging AudioContext.resume()', async () => {
    const prevNav = globalThis.navigator;
    const prevWin = globalThis.window;

    const resumeCalled = vi.fn(() => new Promise<void>(() => {})); // never resolves!
    const closeSpy = vi.fn(async () => undefined);
    const fakeMic = makeFakeStream('audio');

    class SuspendedAudioContext {
      state = 'suspended';
      sampleRate = 48000;
      destination = {};
      audioWorklet = { addModule: vi.fn(async () => undefined) };
      createMediaStreamSource = vi.fn(() => ({ connect: vi.fn(), disconnect: vi.fn() }));
      createGain = vi.fn(() => ({ gain: { value: 0 }, connect: vi.fn(), disconnect: vi.fn() }));
      createScriptProcessor = vi.fn(() => ({ onaudioprocess: null, connect: vi.fn(), disconnect: vi.fn() }));
      resume = resumeCalled;
      close = closeSpy;
    }

    Object.defineProperty(globalThis, 'window', {
      value: { isSecureContext: true, AudioContext: SuspendedAudioContext, addEventListener: vi.fn(), removeEventListener: vi.fn() },
      configurable: true,
    });
    Object.defineProperty(globalThis, 'navigator', {
      value: {
        mediaDevices: {
          getUserMedia: vi.fn(async () => fakeMic.stream),
          enumerateDevices: vi.fn(async () => []),
        },
      },
      configurable: true,
    });

    try {
      // 1. Direct CallAudioEngine.dispose() during hanging ctx.resume()
      const audio = new CallAudioEngine();
      void audio.startMic();
      await Promise.resolve();
      await Promise.resolve();
      expect(resumeCalled).toHaveBeenCalledTimes(1);

      audio.dispose();
      expect(fakeMic.track.stop).toHaveBeenCalledTimes(1);
      expect(closeSpy).toHaveBeenCalledTimes(1);

      // 2. CallSessionController.end() while start() is suspended in ctx.resume()
      const fakeMic2 = makeFakeStream('audio');
      const closeSpy2 = vi.fn(async () => undefined);
      const resumeCalled2 = vi.fn(() => new Promise<void>(() => {}));
      class SuspendedAudioContext2 extends SuspendedAudioContext {
        resume = resumeCalled2;
        close = closeSpy2;
      }
      Object.defineProperty(globalThis, 'window', {
        value: { isSecureContext: true, AudioContext: SuspendedAudioContext2, addEventListener: vi.fn(), removeEventListener: vi.fn() },
        configurable: true,
      });
      Object.defineProperty(globalThis, 'navigator', {
        value: {
          mediaDevices: {
            getUserMedia: vi.fn(async () => fakeMic2.stream),
            enumerateDevices: vi.fn(async () => []),
          },
        },
        configurable: true,
      });

      const socket = new FakeSocket();
      const sessionView: CallSessionView = {
        call_id: 'call_suspend',
        conversation_id: 'conv_01',
        ws_path: '/v1/chat-app/conversations/conv_01/calls/call_suspend/ws',
        model: 'qwen-omni',
        node: 'node-a',
        status: 'active',
        state: 'listening',
        epoch: 0,
        mode: 'audio',
        voice: null,
        thinking: true,
        tools_enabled: true,
        video_enabled: false,
        speak_tool_cues: true,
        tts_available: true,
        audio_in: true,
        protocol_version: CALL_PROTOCOL_VERSION,
        started_at: new Date().toISOString(),
        ended_at: null,
        turns: [],
      };
      const backend = {
        kind: 'remote' as const,
        startCall: vi.fn(async () => sessionView),
        getCall: vi.fn(async () => sessionView),
        cancelCall: vi.fn(async () => ({ call_id: 'call_suspend', epoch: 1, state: 'listening' })),
        endCall: vi.fn(async () => ({ ...sessionView, status: 'ended', state: 'ended' as const })),
        callWsUrl: vi.fn((p: string) => `wss://example.test${p}`),
      } as unknown as ChatBackend;

      const ctrl = new CallSessionController({
        backend,
        createSocket: () => socket,
        createAudio: (cbs) => new CallAudioEngine(cbs),
        pingIntervalMs: 0,
      });
      void ctrl.start('conv_01', { mode: 'audio', video_enabled: false });
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
      expect(resumeCalled2.mock.calls.length).toBeGreaterThanOrEqual(1);

      await ctrl.end();
      expect(fakeMic2.track.stop).toHaveBeenCalledTimes(1);
      // Every created AudioContext (both playback and mic) must be closed on teardown
      expect(closeSpy2.mock.calls.length).toBeGreaterThanOrEqual(1);
      expect(closeSpy2.mock.calls.length).toBe(resumeCalled2.mock.calls.length);
    } finally {
      Object.defineProperty(globalThis, 'navigator', { value: prevNav, configurable: true });
      Object.defineProperty(globalThis, 'window', { value: prevWin, configurable: true });
    }
  });

  // Round-2 P0 #3: native screen share track.onended during in-flight toBlob drops stale JPEG
  it('drops stale in-flight JPEG frame when native screen share track.onended fires during canvas.toBlob()', async () => {
    const prevNav = globalThis.navigator;
    const prevWin = globalThis.window;
    const prevDoc = globalThis.document;

    const fakeScreen = makeFakeStream('video');
    let pendingToBlobCb: ((blob: Blob | null) => void) | null = null;

    const fakeVideo = {
      muted: false,
      playsInline: false,
      autoplay: false,
      srcObject: null as MediaStream | null,
      readyState: 4,
      videoWidth: 1280,
      videoHeight: 720,
      play: vi.fn(async () => undefined),
    };
    const fakeCanvas = {
      width: 0,
      height: 0,
      getContext: vi.fn(() => ({ drawImage: vi.fn() })),
      toBlob: vi.fn((cb: (blob: Blob | null) => void) => {
        pendingToBlobCb = cb;
      }),
    };

    Object.defineProperty(globalThis, 'document', {
      value: {
        createElement: vi.fn((tag: string) => (tag === 'video' ? fakeVideo : fakeCanvas)),
      },
      configurable: true,
    });
    Object.defineProperty(globalThis, 'window', {
      value: { isSecureContext: true, addEventListener: vi.fn(), removeEventListener: vi.fn() },
      configurable: true,
    });
    Object.defineProperty(globalThis, 'navigator', {
      value: {
        mediaDevices: {
          getDisplayMedia: vi.fn(async () => fakeScreen.stream),
          enumerateDevices: vi.fn(async () => []),
        },
      },
      configurable: true,
    });

    try {
      const socket = new FakeSocket();
      let captureRef!: CallMediaCapture;
      const sessionView: CallSessionView = {
        call_id: 'call_blob_race',
        conversation_id: 'conv_01',
        ws_path: '/v1/chat-app/conversations/conv_01/calls/call_blob_race/ws',
        model: 'qwen-omni',
        node: 'node-a',
        status: 'active',
        state: 'listening',
        epoch: 0,
        mode: 'audio',
        voice: null,
        thinking: true,
        tools_enabled: true,
        video_enabled: false,
        speak_tool_cues: true,
        tts_available: true,
        audio_in: true,
        protocol_version: CALL_PROTOCOL_VERSION,
        started_at: new Date().toISOString(),
        ended_at: null,
        turns: [],
      };
      const backend = {
        kind: 'remote' as const,
        startCall: vi.fn(async () => sessionView),
        getCall: vi.fn(async () => sessionView),
        cancelCall: vi.fn(async () => ({ call_id: 'call_blob_race', epoch: 1, state: 'listening' })),
        endCall: vi.fn(async () => ({ ...sessionView, status: 'ended', state: 'ended' as const })),
        callWsUrl: vi.fn((p: string) => `wss://example.test${p}`),
      } as unknown as ChatBackend;

      const ctrl = new CallSessionController({
        backend,
        createSocket: () => socket,
        createAudio: () => ({
          startMic: async () => undefined,
          stopMic: () => undefined,
          setMicMuted: () => undefined,
          enqueuePcm: () => undefined,
          flush: () => undefined,
          setSpeakerMuted: () => undefined,
          setVolume: () => undefined,
          isPlaying: () => false,
          dispose: () => undefined,
        }),
        createCapture: (opts) => {
          captureRef = new CallMediaCapture(opts);
          return captureRef;
        },
        pingIntervalMs: 0,
      });

      await ctrl.start('conv_01', { mode: 'audio', video_enabled: false });
      socket.onopen?.();
      await ctrl.toggleScreen(true);
      expect(ctrl.snapshot.screenOn).toBe(true);

      // Start a captureNow() (via commitInput) so canvas.toBlob is in flight
      const commitPromise = ctrl.commitInput('Describe my screen');
      expect(pendingToBlobCb).not.toBeNull();

      // Native browser "Stop sharing" fires track.onended WHILE toBlob is still in flight!
      fakeScreen.track.onended?.();
      expect(ctrl.snapshot.screenOn).toBe(false);
      expect(ctrl.snapshot.videoEnabled).toBe(false);

      // Now toBlob finishes with stale screen JPEG bytes
      const staleBytes = new Uint8Array([0xff, 0xd8, 0xaa, 0xbb, 0xff, 0xd9]);
      const fakeBlob = {
        arrayBuffer: vi.fn(async () => staleBytes.buffer),
      } as unknown as Blob;
      pendingToBlobCb!(fakeBlob);

      await commitPromise;

      // Stale JPEG MUST have been dropped completely (never encoded/sent as 0x02 binary frame!)
      expect(socket.sentBinary).toHaveLength(0);
      expect(ctrl.snapshot.framesSent).toBe(0);
      expect(fakeBlob.arrayBuffer).not.toHaveBeenCalled();

      await ctrl.end();
    } finally {
      Object.defineProperty(globalThis, 'document', { value: prevDoc, configurable: true });
      Object.defineProperty(globalThis, 'navigator', { value: prevNav, configurable: true });
      Object.defineProperty(globalThis, 'window', { value: prevWin, configurable: true });
    }
  });

  // Round-2 P1 #4: camera switch and screen-stop-with-camera-active keep server video_enabled: true
  it('sends media.clear and call.settings(video_enabled: true) on camera switch and when screen stops while camera remains active', async () => {
    const prevNav = globalThis.navigator;
    const prevWin = globalThis.window;

    function makeCamStream(devId: string) {
      const track = {
        kind: 'video' as const,
        enabled: true,
        onended: null as (() => void) | null,
        stop: vi.fn(),
        getSettings: () => ({ deviceId: devId }),
      };
      const stream = {
        getTracks: () => [track],
        getAudioTracks: () => [],
        getVideoTracks: () => [track],
      } as unknown as MediaStream;
      return { stream, track };
    }

    const cam1 = makeCamStream('cam-1');
    const cam2 = makeCamStream('cam-2');
    const screen = makeFakeStream('video');
    let camCalls = 0;

    Object.defineProperty(globalThis, 'window', {
      value: { isSecureContext: true, addEventListener: vi.fn(), removeEventListener: vi.fn() },
      configurable: true,
    });
    Object.defineProperty(globalThis, 'navigator', {
      value: {
        mediaDevices: {
          getUserMedia: vi.fn(async (c: { video?: { deviceId?: { exact?: string } } }) => {
            camCalls += 1;
            if (c.video?.deviceId?.exact === 'cam-2' || camCalls > 1) return cam2.stream;
            return cam1.stream;
          }),
          getDisplayMedia: vi.fn(async () => screen.stream),
          enumerateDevices: vi.fn(async () => [
            { kind: 'videoinput', deviceId: 'cam-1', label: 'Front Camera' },
            { kind: 'videoinput', deviceId: 'cam-2', label: 'Rear Camera' },
          ]),
        },
      },
      configurable: true,
    });

    try {
      const socket = new FakeSocket();
      const sessionView: CallSessionView = {
        call_id: 'call_cam_switch',
        conversation_id: 'conv_01',
        ws_path: '/v1/chat-app/conversations/conv_01/calls/call_cam_switch/ws',
        model: 'qwen-omni',
        node: 'node-a',
        status: 'active',
        state: 'listening',
        epoch: 0,
        mode: 'video',
        voice: null,
        thinking: true,
        tools_enabled: true,
        video_enabled: true,
        speak_tool_cues: true,
        tts_available: true,
        audio_in: true,
        protocol_version: CALL_PROTOCOL_VERSION,
        started_at: new Date().toISOString(),
        ended_at: null,
        turns: [],
      };
      const backend = {
        kind: 'remote' as const,
        startCall: vi.fn(async () => sessionView),
        getCall: vi.fn(async () => sessionView),
        cancelCall: vi.fn(async () => ({ call_id: 'call_cam_switch', epoch: 1, state: 'listening' })),
        endCall: vi.fn(async () => ({ ...sessionView, status: 'ended', state: 'ended' as const })),
        callWsUrl: vi.fn((p: string) => `wss://example.test${p}`),
      } as unknown as ChatBackend;

      const ctrl = new CallSessionController({
        backend,
        createSocket: () => socket,
        createAudio: () => ({
          startMic: async () => undefined,
          stopMic: () => undefined,
          setMicMuted: () => undefined,
          enqueuePcm: () => undefined,
          flush: () => undefined,
          setSpeakerMuted: () => undefined,
          setVolume: () => undefined,
          isPlaying: () => false,
          dispose: () => undefined,
        }),
        createCapture: (opts) => new CallMediaCapture(opts),
        pingIntervalMs: 0,
      });

      await ctrl.start('conv_01', { mode: 'video', video_enabled: true });
      socket.onopen?.();
      expect(ctrl.snapshot.cameraOn).toBe(true);
      expect(ctrl.snapshot.selectedCameraId).toBe('cam-1');

      // 1. Switch camera from cam-1 -> cam-2
      const beforeSwitch = socket.sentText.length;
      await ctrl.switchCamera('cam-2');
      const switchMsgs = socket.sentText.slice(beforeSwitch) as Array<{ type: string; video?: boolean; video_enabled?: boolean }>;

      expect(cam1.track.stop).toHaveBeenCalledTimes(1);
      expect(ctrl.snapshot.cameraOn).toBe(true);
      expect(ctrl.snapshot.videoEnabled).toBe(true);
      expect(ctrl.snapshot.selectedCameraId).toBe('cam-2');
      expect(switchMsgs).toContainEqual({ type: 'media.clear', video: true });
      // Must NEVER leave server video_enabled=false; last video_enabled setting MUST be true!
      const videoSettings = switchMsgs.filter((m) => m.type === 'call.settings' && m.video_enabled !== undefined);
      expect(videoSettings.length).toBeGreaterThanOrEqual(1);
      expect(videoSettings[videoSettings.length - 1].video_enabled).toBe(true);

      // 2. Start screen share alongside cam-2, then stop screen share natively -> camera stays active & server stays enabled!
      await ctrl.toggleScreen(true);
      expect(ctrl.snapshot.screenOn).toBe(true);
      expect(ctrl.snapshot.cameraOn).toBe(true);

      const beforeScreenStop = socket.sentText.length;
      screen.track.onended?.();
      const stopScreenMsgs = socket.sentText.slice(beforeScreenStop) as Array<{ type: string; video?: boolean; video_enabled?: boolean }>;

      expect(ctrl.snapshot.screenOn).toBe(false);
      expect(ctrl.snapshot.cameraOn).toBe(true);
      expect(ctrl.snapshot.videoEnabled).toBe(true);
      expect(stopScreenMsgs).toContainEqual({ type: 'media.clear', video: true });
      expect(stopScreenMsgs).toContainEqual({ type: 'call.settings', video_enabled: true });

      await ctrl.end();
    } finally {
      Object.defineProperty(globalThis, 'navigator', { value: prevNav, configurable: true });
      Object.defineProperty(globalThis, 'window', { value: prevWin, configurable: true });
    }
  });

  // Round-2 P1 #5: store.ts merges finalized message.created / message.updated into streaming placeholder
  it('applyEvent updates an existing streaming placeholder in place when finalized message.created arrives', () => {
    const baseConv: Conversation = {
      id: 'c_live',
      title: 'Live call',
      created_at: '2026-10-11T10:00:00Z',
      updated_at: '2026-10-11T10:00:01Z',
      pinned: false,
      archived: false,
      folder_id: null,
      status: 'idle',
      preview: 'Hey there',
      model: 'minicpm-o-4.5',
      profile: null,
      turns: 0,
      version: 1,
      unread: false,
      head_id: 'a_call_1',
      ui: { panes: [], active: null, split: 0.6 },
      seq: '1',
      messages: [
        {
          id: 'u_call_1',
          role: 'user',
          created_at: '2026-10-11T10:00:00Z',
          parent_id: null,
          run_id: null,
          parts: [{ type: 'text', text: 'Hey there' }],
          status: 'done',
        },
        {
          id: 'a_call_1',
          role: 'assistant',
          created_at: '2026-10-11T10:00:01Z',
          parent_id: 'u_call_1',
          run_id: null,
          parts: [],
          status: 'streaming',
        },
      ],
      settings: {
        model: 'minicpm-o-4.5',
        profile: null,
        effort: 'auto',
        thinking: true,
        tools: [],
        packages: [],
        packages_blocked: [],
        packages_mode: 'auto',
        mcp: [],
        prompt_id: null,
        policies: {},
        auto_accept_edits: false,
        max_steps: 20,
        sandbox_network: 'off',
      },
      run: null,
      context: {
        window: 65536,
        used: 0,
        parts: [],
        compact_at: 50000,
        cache: { warm: 0, cold: 0, cold_eta_ms: null, source: 'none', slot: null },
        harness: null,
        memory: { kv_bytes: null, resident_bytes: null, sandbox_disk_bytes: null },
        model: { name: 'minicpm-o-4.5', profile: null, weights: 'FP16', drafter: null, max_len: 65536, effort: 'auto', thinking: true },
      },
      sandbox: { state: 'stopped', image: '', cwd: '/', cpus: 1, memory_bytes: 0, memory_limit_bytes: 1, disk_bytes: 0, disk_limit_bytes: 1, network: 'off', allowlist: [], uptime_s: 0, error: null },
      compactions: [],
      usage: { turns: 0, prompt_tokens: 0, completion_tokens: 0, reasoning_tokens: 0, cached_tokens: 0, tool_calls: 0, wall_s: 0 },
      queue: [],
    };

    const stats: TurnStats = {
      finish: 'stop',
      ttft_ms: 150,
      decode_tps: 42,
      prompt_tokens: 20,
      completion_tokens: 10,
      reasoning_tokens: 0,
      cached_tokens: 0,
      tokens_per_round: null,
      acceptance: null,
      total_ms: 350,
    };

    // Finalized message.created for the same streaming placeholder ID updates it in place
    const updated = applyEvent(baseConv, {
      type: 'message.created',
      message: {
        id: 'a_call_1',
        role: 'assistant',
        created_at: '2026-10-11T10:00:02Z',
        parent_id: 'u_call_1',
        run_id: null,
        parts: [{ type: 'text', text: 'Final finalized voice reply.' }],
        status: 'done',
        stats,
      },
    });

    expect(updated.messages).toHaveLength(2);
    expect(updated.messages[1].id).toBe('a_call_1');
    expect(updated.messages[1].status).toBe('done');
    expect(updated.messages[1].parts).toEqual([{ type: 'text', text: 'Final finalized voice reply.' }]);
    expect(updated.messages[1].stats).toEqual(stats);
    expect(updated.turns).toBe(1);

    // Replaying a stale empty streaming message.created must NOT regress status or wipe parts
    const afterStaleReplay = applyEvent(updated, {
      type: 'message.created',
      message: {
        id: 'a_call_1',
        role: 'assistant',
        created_at: '2026-10-11T10:00:01Z',
        parent_id: 'u_call_1',
        run_id: null,
        parts: [],
        status: 'streaming',
      },
    });
    expect(afterStaleReplay.messages[1].status).toBe('done');
    expect(afterStaleReplay.messages[1].parts).toEqual([{ type: 'text', text: 'Final finalized voice reply.' }]);

    // message.updated also updates in place cleanly
    const afterMsgUpdated = applyEvent(baseConv, {
      type: 'message.updated',
      message: {
        id: 'a_call_1',
        role: 'assistant',
        created_at: '2026-10-11T10:00:03Z',
        parent_id: 'u_call_1',
        run_id: null,
        parts: [{ type: 'text', text: 'Updated via message.updated.' }],
        status: 'stopped',
      },
    });
    expect(afterMsgUpdated.messages).toHaveLength(2);
    expect(afterMsgUpdated.messages[1].status).toBe('stopped');
    expect(afterMsgUpdated.messages[1].parts).toEqual([{ type: 'text', text: 'Updated via message.updated.' }]);
  });
});

describe('Speaker-safe echo guard, post-playback echo-tail cooldown, and iOS Safari audio unlock', () => {
  mockMediaSupport();
  it('prevents speaker echo from self-interrupting TTS or committing phantom turns in default speaker-safe mode', async () => {
    let fakeNow = 10_000;
    const socket = new FakeSocket();
    let audioCbs: {
      onMicChunk?: (pcm: Int16Array) => void;
      onOutputLevel?: (rms: number, bars: number[]) => void;
      onPlaybackChange?: (playing: boolean) => void;
    } = {};
    const unlockPlayback = vi.fn();
    const audio: CallAudioController & { flushed: number } = {
      flushed: 0,
      unlockPlayback,
      startMic: vi.fn(async () => undefined),
      stopMic: vi.fn(),
      setMicMuted: vi.fn(),
      enqueuePcm: vi.fn(() => {
        audioCbs.onOutputLevel?.(0.18, new Array<number>(12).fill(0.5));
        audioCbs.onPlaybackChange?.(true);
      }),
      flush: vi.fn(() => {
        audio.flushed += 1;
        audioCbs.onPlaybackChange?.(false);
      }),
      setSpeakerMuted: vi.fn(),
      setVolume: vi.fn(),
      isPlaying: () => false,
      dispose: vi.fn(),
    };
    const capture: CallCaptureController = {
      cameraStream: null,
      screenStream: null,
      activeStream: null,
      pipStream: null,
      facingMode: 'user',
      cameraDeviceId: null,
      listDevices: vi.fn(async () => ({ cameras: [], mics: [] })),
      startCamera: vi.fn(async () => ({} as MediaStream)),
      stopCamera: vi.fn(),
      flipCamera: vi.fn(async () => null),
      startScreen: vi.fn(async () => ({} as MediaStream)),
      stopScreen: vi.fn(),
      startSampling: vi.fn(),
      stopSampling: vi.fn(),
      captureNow: vi.fn(async () => null),
      dispose: vi.fn(),
    };
    const sessionView: CallSessionView = {
      call_id: 'call_ios_01',
      conversation_id: 'conv_ios_01',
      ws_path: '/v1/chat-app/conversations/conv_ios_01/calls/call_ios_01/ws',
      model: 'minicpm-o-5_5',
      node: 'omni',
      status: 'active',
      state: 'listening',
      epoch: 0,
      mode: 'video',
      voice: null,
      thinking: true,
      tools_enabled: true,
      video_enabled: true,
      speak_tool_cues: true,
      tts_available: true,
      audio_in: true,
      protocol_version: CALL_PROTOCOL_VERSION,
      started_at: new Date().toISOString(),
      ended_at: null,
      turns: [],
    };
    const backend = {
      kind: 'remote' as const,
      startCall: vi.fn(async () => sessionView),
      getCall: vi.fn(async () => sessionView),
      cancelCall: vi.fn(async () => ({ call_id: 'call_ios_01', epoch: 1, state: 'listening' })),
      endCall: vi.fn(async () => ({ ...sessionView, status: 'ended', state: 'ended' as const })),
      callWsUrl: vi.fn((p: string) => `wss://example.test${p}`),
    } as unknown as ChatBackend;

    const ctrl = new CallSessionController({
      backend,
      createSocket: () => socket,
      createAudio: (cbs) => {
        audioCbs = cbs;
        return audio;
      },
      createCapture: () => capture,
      pingIntervalMs: 0,
      echoTailMs: 650,
      now: () => fakeNow,
    });

    await ctrl.start('conv_ios_01', { mode: 'audio', video_enabled: false });
    // Synchronous iOS Safari user-gesture audio unlock ran during start()
    expect(unlockPlayback).toHaveBeenCalled();
    expect(ctrl.snapshot.autoBargeIn).toBe(false);

    socket.onopen?.();
    // Server starts speaking turn on epoch 1 and streams 24 kHz TTS audio
    socket.emitServerJson({ type: 'turn.start', turn_id: 't1', epoch: 1, user_message_id: 'u1', has_audio: true, frames_attached: 0 });
    socket.emitServerJson({ type: 'state', state: 'speaking', epoch: 1 });
    socket.emitServerBinary(encodeTtsAudio(1, TTS_SAMPLE_RATE, sineInt16(960, 0.2, 440, TTS_SAMPLE_RATE)));
    expect(ctrl.snapshot.assistantAudioActive).toBe(true);
    const flushesBeforeEcho = audio.flushed;

    // Simulate loud speaker echo hitting iPhone mic for 800 ms (8 x 100ms frames at ~0.25 RMS)
    const loudEcho = sineInt16(1600, 0.35);
    for (let i = 0; i < 8; i++) {
      fakeNow += 100;
      ctrl.handleMicChunk(loudEcho);
    }

    // Must NOT self-interrupt (no turn.cancel, no flush, no mic audio uploaded)
    expect((socket.sentText as { type?: string }[]).some((m) => m.type === 'turn.cancel')).toBe(false);
    expect(audio.flushed).toBe(flushesBeforeEcho);
    expect(socket.sentBinary).toHaveLength(0);

    // Server finishes turn cleanly, then final TTS audio buffer ends on iPhone
    socket.emitServerJson({
      type: 'turn.done',
      turn_id: 't1',
      epoch: 1,
      assistant_message_id: 'a1',
      text: 'Full sentence completed.',
      reasoning: '',
      tool_calls: [],
      interrupted: false,
      ttfa_ms: 400,
      tts_rtf: 0.49,
    });
    socket.emitServerJson({ type: 'state', state: 'listening', epoch: 1 });
    audioCbs.onPlaybackChange?.(false);

    // Trailing room reverb / iOS hardware buffer echo during 650 ms cooldown must NOT start a phantom turn
    for (let i = 0; i < 5; i++) {
      fakeNow += 100;
      ctrl.handleMicChunk(loudEcho);
    }
    for (let i = 0; i < 8; i++) {
      fakeNow += 100;
      ctrl.handleMicChunk(silenceInt16(1600));
    }
    expect((socket.sentText as { type?: string }[]).some((m) => m.type === 'input.commit')).toBe(false);
    expect(socket.sentBinary).toHaveLength(0);

    // After echo-tail cooldown passes, real user speech commits cleanly!
    fakeNow += 200;
    for (let i = 0; i < 4; i++) {
      fakeNow += 100;
      ctrl.handleMicChunk(sineInt16(1600, 0.2));
    }
    for (let i = 0; i < 13; i++) {
      fakeNow += 100;
      ctrl.handleMicChunk(silenceInt16(1600));
    }
    await Promise.resolve();
    expect(socket.sentBinary.length).toBeGreaterThan(0);
    expect((socket.sentText as { type?: string }[]).some((m) => m.type === 'input.commit')).toBe(true);

    // Now test headphone autoBargeIn mode with relative outputRms echo rejection
    ctrl.setAutoBargeIn(true);
    socket.sentText.length = 0;
    socket.emitServerJson({ type: 'turn.start', turn_id: 't2', epoch: 2, user_message_id: 'u2', has_audio: true, frames_attached: 0 });
    socket.emitServerJson({ type: 'state', state: 'speaking', epoch: 2 });
    socket.emitServerBinary(encodeTtsAudio(2, TTS_SAMPLE_RATE, sineInt16(960, 0.2, 440, TTS_SAMPLE_RATE))); // outputRms = 0.18 -> threshold = 0.252

    // Echo below 1.4 * outputRms (~0.14 RMS) must NOT barge in even with autoBargeIn enabled
    for (let i = 0; i < 6; i++) {
      fakeNow += 100;
      ctrl.handleMicChunk(sineInt16(1600, 0.2));
    }
    expect((socket.sentText as { type?: string }[]).some((m) => m.type === 'turn.cancel')).toBe(false);

    // Strong close-mic human speech (~0.42 RMS > 0.252) sustained >= 320 ms barges in cleanly
    for (let i = 0; i < 4; i++) {
      fakeNow += 100;
      ctrl.handleMicChunk(sineInt16(1600, 0.6));
    }
    expect((socket.sentText as { type?: string }[]).some((m) => m.type === 'turn.cancel')).toBe(true);
    expect(ctrl.snapshot.micSpeaking).toBe(true);

    await ctrl.end();
  });
});

// Read the active Lit template branches without requiring browser APIs in this Node suite.
function markup(value: unknown): string {
  if (Array.isArray(value)) return value.map(markup).join('');
  if (!value || typeof value !== 'object' || !('strings' in value)) return typeof value === 'string' ? value : '';
  const t = value as { strings: string[]; values: unknown[] };
  return t.strings.map((part, i) => part + markup(t.values[i])).join('');
}

describe('Call readiness and terminal outcomes', () => {
  function waiting(state: 'standby' | 'waking' | 'loading' | 'busy' | 'unavailable' | 'failed') {
    return {
      status: 'waiting' as const, model: 'qwen-omni',
      availability: { state, ready: false, node_id: 'node-a', reason: state, retry_after_s: 4, can_wake: state === 'standby' },
    };
  }

  it('waits from second 120 to 164 without capture or inference, then connects to the selected model', async () => {
    vi.useFakeTimers();
    vi.stubGlobal('navigator', { mediaDevices: {} });
    const { ctrl, socket, backend, audio, capture } = makeSessionRig();
    try {
      const start = vi.mocked(backend.startCall);
      for (let i = 0; i < 11; i++) start.mockResolvedValueOnce(waiting('loading'));
      await ctrl.start('conv_01', { model: 'qwen-omni' });
      await vi.advanceTimersByTimeAsync(43_999);
      expect(ctrl.snapshot.phase).toBe('waiting');
      expect(ctrl.snapshot.model).toBe('qwen-omni');
      expect(ctrl.snapshot.callId).toBeNull();
      expect(start).toHaveBeenCalledTimes(11);
      await ctrl.toggleCamera();
      await ctrl.toggleScreen();
      await ctrl.sendText('discard');
      for (let i = 0; i < 8; i++) ctrl.handleMicChunk(sineInt16(1600, 0.3));
      expect(audio.startMic).not.toHaveBeenCalled();
      expect(capture.startCamera).not.toHaveBeenCalled();
      expect(capture.startScreen).not.toHaveBeenCalled();
      expect(capture.startSampling).not.toHaveBeenCalled();
      expect(backend.callWsUrl).not.toHaveBeenCalled();
      expect(socket.sentBinary).toEqual([]);
      expect(socket.sentText).toEqual([]);
      expect(ctrl.snapshot.turnsFailed).toBe(0);
      await vi.advanceTimersByTimeAsync(1);
      expect(start).toHaveBeenCalledTimes(12);
      expect(start.mock.calls.every(([, options]) => options?.model === 'qwen-omni')).toBe(true);
      socket.onopen?.();
      expect(ctrl.snapshot.phase).toBe('listening');
      expect(audio.startMic).toHaveBeenCalledOnce();
      expect(capture.startCamera).toHaveBeenCalledOnce();
      expect(socket.sentText).toEqual([]);
    } finally {
      await ctrl.end();
      vi.unstubAllGlobals();
      vi.useRealTimers();
    }
  });

  it('only wakes on request, polls through waking and busy, and cancels polling on teardown', async () => {
    vi.useFakeTimers();
    const { ctrl, backend, audio } = makeSessionRig();
    try {
      backend.wakeCallNode = vi.fn(async () => undefined);
      const start = vi.mocked(backend.startCall);
      start.mockResolvedValueOnce(waiting('standby')).mockResolvedValueOnce(waiting('waking')).mockResolvedValueOnce(waiting('busy'));
      await ctrl.start('conv_01');
      await vi.advanceTimersByTimeAsync(30_000);
      expect(start).toHaveBeenCalledOnce();
      expect(backend.wakeCallNode).not.toHaveBeenCalled();
      await ctrl.wake();
      expect(backend.wakeCallNode).toHaveBeenCalledWith('node-a');
      expect(ctrl.snapshot.availability?.state).toBe('waking');
      await vi.advanceTimersByTimeAsync(7000);
      expect(ctrl.snapshot.availability?.state).toBe('busy');
      await ctrl.end();
      await vi.advanceTimersByTimeAsync(30_000);
      expect(start).toHaveBeenCalledTimes(3);
      expect(backend.endCall).not.toHaveBeenCalled();
      expect(audio.startMic).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it.each(['failed', 'unavailable'] as const)('does not open a socket for %s', async state => {
    const { ctrl, backend, audio, capture } = makeSessionRig();
    vi.mocked(backend.startCall).mockResolvedValueOnce(waiting(state));
    await ctrl.start('conv_01');
    expect(ctrl.snapshot.phase).toBe('error');
    expect(ctrl.snapshot.error).toMatch(/retry/i);
    expect(backend.callWsUrl).not.toHaveBeenCalled();
    expect(audio.startMic).not.toHaveBeenCalled();
    expect(capture.startCamera).not.toHaveBeenCalled();
    await ctrl.end();
  });

  it('counts outcomes once, including empty errors, and disables VAD and uploads in error', async () => {
    const { ctrl, socket } = makeSessionRig();
    await ctrl.start('conv_01');
    socket.onopen?.();
    const done = (epoch: number, status: 'error' | 'partial' | 'completed' | 'interrupted') => socket.emitServerJson({
      type: 'turn.done', status, epoch, turn_id: String(epoch), text: '', reasoning: '',
      assistant_message_id: null, tool_calls: [], interrupted: status === 'interrupted', ttfa_ms: null, tts_rtf: null,
    });
    for (const epoch of [1, 2]) {
      socket.emitServerJson({ type: 'turn.error', epoch, code: 'connect_error', message: '[Errno 111] 203.0.113.1:8000' });
      done(epoch, 'error');
      socket.emitServerJson({ type: 'state', epoch, state: 'error' });
    }
    done(2, 'error');
    expect(ctrl.snapshot).toMatchObject({ turnsFailed: 2, turnsCompleted: 0, phase: 'error' });
    expect(ctrl.snapshot.error).not.toMatch(/Errno|203\.0|8000/);
    for (let i = 0; i < 5; i++) ctrl.handleMicChunk(sineInt16(1600, 0.3));
    await ctrl.sendText('ignored');
    expect(ctrl.snapshot.micSpeaking).toBe(false);
    expect(socket.sentBinary).toEqual([]);
    expect(socket.sentText).toEqual([]);
    done(3, 'partial');
    done(4, 'completed');
    done(0, 'interrupted');
    expect(ctrl.snapshot).toMatchObject({ turnsFailed: 2, turnsCompleted: 1, turnsPartial: 1, turnsInterrupted: 1 });
    await ctrl.end();
  });

  it('renders Screen only with getDisplayMedia, and keeps notices and camera controls in one stack', async () => {
    const { TandemCallStage } = await import('../src/chat/call-stage');
    const { ctrl } = makeSessionRig();
    const stage = new TandemCallStage();
    Object.assign(stage, { controller: ctrl, snap: { ...ctrl.snapshot, phase: 'listening', cameraOn: true, error: 'Test', mediaNotice: 'Warning' } });
    try {
      for (const navigator of [undefined, { mediaDevices: {} }]) {
        vi.stubGlobal('navigator', navigator);
        expect(markup(stage.render())).not.toContain('>Screen<');
      }
      vi.stubGlobal('navigator', { mediaDevices: { getDisplayMedia: vi.fn() } });
      const html = markup(stage.render());
      expect(html).toContain('>Screen<');
      expect(html).toMatch(/cs-stage-overlays[\s\S]*cs-notice-err[\s\S]*cs-notice-warn[\s\S]*cs-cam-tools[\s\S]*cs-captions-bar/);
      Object.assign(stage, { snap: { ...ctrl.snapshot, phase: 'error' } });
      expect(markup(stage.render())).toContain('Retry');
      expect(markup(stage.render())).not.toContain('Speak naturally');
      Object.assign(stage, { snap: { ...ctrl.snapshot, phase: 'waiting', availability: waiting('loading').availability } });
      expect(markup(stage.render())).toContain('Loading the voice and vision model');
      expect(markup(stage.render())).toContain('Cancel');
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

describe('Turn ownership, acknowledgement, and local playback', () => {
  mockMediaSupport();
  beforeEach(() => { vi.useFakeTimers(); });
  afterEach(() => { vi.useRealTimers(); });

  const frame = { width: 2, height: 2, jpeg: new Uint8Array([0xff, 0xd8, 0xff, 0xd9]) };

  async function connected(video = false) {
    const rig = makeSessionRig();
    if (video) Object.assign(rig.capture, { activeStream: makeFakeStream('video').stream });
    await rig.ctrl.start('conv_01', { video_enabled: video });
    rig.socket.onopen?.();
    expect(rig.ctrl.snapshot.canListen).toBe(true);
    return rig;
  }

  function commits(socket: FakeSocket) {
    return (socket.sentText as { type: string; commit_id: string }[]).filter(m => m.type === 'input.commit');
  }

  function utterance(ctrl: CallSessionController) {
    for (let i = 0; i < 4; i++) ctrl.handleMicChunk(sineInt16(1600, 0.3));
    for (let i = 0; i < 13; i++) ctrl.handleMicChunk(silenceInt16(1600));
  }

  it('survives an 800 ms pause, shows Finishing and commits once after 1300 ms', async () => {
    const { TandemCallStage } = await import('../src/chat/call-stage');
    const { ctrl, socket } = await connected();
    expect(ctrl.snapshot).toMatchObject({ turnPace: 'balanced', duplexSensitivity: 'balanced' });
    const voice = sineInt16(1600, 0.2);
    const quiet = silenceInt16(1600);
    for (let i = 0; i < 4; i++) ctrl.handleMicChunk(voice);
    for (let i = 0; i < 8; i++) ctrl.handleMicChunk(quiet);
    expect(ctrl.snapshot).toMatchObject({ phase: 'listening', vadFinishing: true });
    const stage = new TandemCallStage();
    Object.assign(stage, { controller: ctrl, snap: ctrl.snapshot });
    expect(markup(stage.render())).toContain('Finishing…');
    ctrl.handleMicChunk(voice);
    expect(ctrl.snapshot.vadFinishing).toBe(false);
    for (let i = 0; i < 12; i++) ctrl.handleMicChunk(quiet);
    expect(commits(socket)).toHaveLength(0);
    ctrl.handleMicChunk(quiet);
    expect(commits(socket)).toHaveLength(1);
    expect(ctrl.snapshot).toMatchObject({ phase: 'thinking', vadFinishing: false });
    await ctrl.end();
  });

  it('rejects repeated loud clicks and rumble, then clears a 300 ms burst without committing it', async () => {
    const { ctrl, socket } = await connected();
    const commit = vi.spyOn(ctrl, 'commitInput');
    const click = silenceInt16(1600);
    click[800] = 32767;
    for (const noise of [click, sineInt16(1600, 0.3, 50)]) {
      expect(computeRms(noise)).toBeGreaterThan(0.0224);
      for (let i = 0; i < 6; i++) ctrl.handleMicChunk(noise);
    }
    expect(socket.sentBinary).toHaveLength(0);
    for (let i = 0; i < 3; i++) ctrl.handleMicChunk(sineInt16(1600, 0.2));
    expect(socket.sentBinary.length).toBeGreaterThan(0);
    for (let i = 0; i < 13; i++) ctrl.handleMicChunk(silenceInt16(1600));
    expect(socket.sentText).toEqual([{ type: 'media.clear', audio: true }]);
    expect(commit).not.toHaveBeenCalled();
    expect(ctrl.snapshot).toMatchObject({ vadFinishing: false, micSpeaking: false, canListen: true });
    utterance(ctrl);
    expect(commit).toHaveBeenCalledOnce();
    await ctrl.end();
  });

  it('releases ignored commits without timing out or releasing another turn', async () => {
    const { ctrl, socket } = await connected();
    const ignored = { type: 'turn.ignored', reason: 'silence' } as const;
    utterance(ctrl);
    const id = commits(socket)[0].commit_id;
    socket.emitServerJson({ ...ignored, commit_id: 'other' });
    expect(ctrl.snapshot.turnBusy).toBe(true);
    socket.emitServerJson({ ...ignored, commit_id: id, epoch: 1 });
    vi.advanceTimersByTime(30000);
    expect(ctrl.snapshot).toMatchObject({ phase: 'listening', detail: null, error: null, turnBusy: false, canListen: true });
    utterance(ctrl);
    socket.emitServerJson({ ...ignored, epoch: 0 });
    socket.emitServerJson({ ...ignored, commit_id: id });
    expect(ctrl.snapshot.turnBusy).toBe(true);
    socket.emitServerJson(ignored);
    expect(ctrl.snapshot.turnBusy).toBe(false);
    utterance(ctrl);
    const commit_id = commits(socket)[2].commit_id;
    start(socket, 'active', 2, commit_id);
    socket.emitServerJson({ ...ignored, commit_id });
    expect(ctrl.snapshot).toMatchObject({ phase: 'listening', activeTurnId: null, canListen: true, turnsFailed: 0 });
    await ctrl.end();
  });

  function start(socket: FakeSocket, turn_id: string, epoch: number, commit_id?: string) {
    socket.emitServerJson({ type: 'turn.start', turn_id, commit_id, epoch,
      user_message_id: turn_id + '-user', has_audio: true, frames_attached: 0 });
  }

  function done(socket: FakeSocket, turn_id: string, epoch: number, interrupted = false, commit_id?: string) {
    socket.emitServerJson({ type: 'turn.done', turn_id, commit_id, epoch, interrupted,
      assistant_message_id: null, text: '', reasoning: '', tool_calls: [], ttfa_ms: 87, tts_rtf: null });
  }

  it('keeps voice input gated on a working, unmuted microphone independently of text readiness', async () => {
    const { ctrl, socket, audio } = makeSessionRig();
    vi.mocked(audio.startMic).mockRejectedValueOnce(new Error('mic unavailable'));
    await ctrl.start('conv_01', { video_enabled: false });
    socket.onopen?.();
    expect(ctrl.snapshot).toMatchObject({ micReady: false, canListen: false });
    utterance(ctrl);
    expect(socket.sentBinary).toEqual([]);
    expect(await ctrl.sendText('text only')).toBe(true);
    await ctrl.end();
    expect(vi.getTimerCount()).toBe(0);

    const ready = await connected();
    ready.ctrl.setMicMuted(true);
    utterance(ready.ctrl);
    expect(ready.socket.sentBinary).toEqual([]);
    expect(ready.ctrl.snapshot.canListen).toBe(false);
    ready.ctrl.setMicMuted(false);
    expect(ready.ctrl.snapshot.canListen).toBe(true);
    await ready.ctrl.end();
  });

  it('blocks ordinary speech through five seconds of prefill and beyond the acknowledgement deadline', async () => {
    const { ctrl, socket } = await connected();
    utterance(ctrl);
    const sent = socket.sentBinary.length;
    expect(sent).toBeGreaterThan(0);
    start(socket, 'active', 1, commits(socket)[0].commit_id);
    expect(ctrl.snapshot).toMatchObject({ phase: 'thinking', activeTurnId: 'active', canListen: false });
    socket.emitServerJson({ type: 'state', state: 'listening', epoch: 1 });
    for (let second = 0; second < 5; second++) {
      utterance(ctrl);
      vi.advanceTimersByTime(1000);
    }
    expect(ctrl.snapshot.phase).toBe('thinking');
    vi.advanceTimersByTime(6000);
    utterance(ctrl);
    expect(socket.sentBinary).toHaveLength(sent);
    expect(socket.sentText).toHaveLength(1);
    expect(ctrl.snapshot.turnBusy).toBe(true);
    done(socket, 'active', 1);
    expect(ctrl.snapshot).toMatchObject({ canListen: true, activeTurnId: null, phase: 'listening' });
    await ctrl.end();
  });

  it.each(['interrupt', 'disconnect', 'end', 'model'])('invalidates a pending JPEG on %s', async (action) => {
    const { ctrl, capture, socket } = await connected(true);
    let resolve!: (f: CapturedFrame) => void;
    vi.mocked(capture.captureNow).mockReturnValue(new Promise(r => { resolve = r; }));
    const result = ctrl.sendText('cancel this');
    expect(capture.captureNow).toHaveBeenCalledOnce();
    expect(ctrl.snapshot.turnBusy).toBe(true);
    if (action === 'interrupt') ctrl.interrupt();
    if (action === 'disconnect') socket.close();
    if (action === 'end') await ctrl.end();
    if (action === 'model') {
      ctrl.updateSettings({ model: 'next-omni' });
      socket.emitServerJson({ type: 'state', state: 'listening', epoch: 1 });
      expect(ctrl.snapshot.canListen).toBe(false);
      const ready = { type: 'session.ready' as const, model: 'qwen-omni', call_id: 'call_01', conversation_id: 'conv_01',
        thinking: true, tools_enabled: true, video_enabled: true, speak_tool_cues: true, tts_available: true, protocol_version: 2 };
      socket.emitServerJson(ready);
      expect(ctrl.snapshot.canListen).toBe(false);
      socket.emitServerJson({ ...ready, model: 'next-omni' });
    }
    expect(await result).toBe(false);
    expect(vi.getTimerCount()).toBe(0);
    resolve(frame);
    await vi.advanceTimersByTimeAsync(12_000);
    expect(commits(socket)).toEqual([]);
    expect(socket.sentBinary).toEqual([]);
    expect(ctrl.snapshot.turnBusy).toBe(false);
    expect(ctrl.snapshot.canListen).toBe(action === 'interrupt' || action === 'model');
    await ctrl.end();
  });

  it('does not send a video-only commit after a barge-in toggle clears voice during encoding', async () => {
    const { ctrl, capture, socket } = await connected(true);
    vi.mocked(capture.captureNow).mockReturnValue(new Promise(() => {}));
    utterance(ctrl);
    expect(ctrl.snapshot.turnBusy).toBe(true);
    ctrl.setAutoBargeIn(true);
    await vi.advanceTimersByTimeAsync(500);
    expect(socket.sentText).toEqual([{ type: 'media.clear', audio: true }]);
    expect(ctrl.snapshot.canListen).toBe(true);
    await ctrl.end();
  });

  it('keeps speech end separate from commit and merges the interrupted turn after local release', async () => {
    const { ctrl, capture, socket } = await connected(true);
    vi.mocked(capture.captureNow).mockImplementation(() => new Promise(resolve => setTimeout(() => resolve(frame), 80)));
    const at = Date.now();
    utterance(ctrl);
    await vi.advanceTimersByTimeAsync(80);
    const { commit_id } = commits(socket)[0];
    start(socket, 'voice', 1, commit_id);
    ctrl.interrupt({ keepVadSpeech: true });
    expect(socket.sentText).toContainEqual({ type: 'turn.cancel', origin: 'barge_in' });
    socket.emitServerJson({ type: 'turn.done', epoch: 1, turn_id: 'voice', commit_id, assistant_message_id: null,
      text: '', reasoning: '', tool_calls: [], interrupted: true, ttfa_ms: null, tts_rtf: null,
      telemetry: { cancel_origin: 'barge_in' } });
    expect(ctrl.snapshot.telemetry).toMatchObject({
      speechEndMs: at, commitSentMs: at + 80, server: { cancel_origin: 'barge_in' }, outputUnderruns: 0,
    });
    await ctrl.end();
  });

  it('uses the already uploaded sample when JPEG capture stalls and ignores a late JPEG', async () => {
    const { ctrl, capture, socket, triggerFrame } = await connected(true);
    triggerFrame(frame);
    let resolve!: (f: CapturedFrame) => void;
    vi.mocked(capture.captureNow).mockReturnValue(new Promise(r => { resolve = r; }));
    const sent = ctrl.sendText('describe');
    await vi.advanceTimersByTimeAsync(250);
    expect(commits(socket)).toEqual([expect.objectContaining({ include_video: true, text: 'describe' })]);
    expect(await sent).toBe(true);
    resolve(frame);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(socket.sentBinary).toHaveLength(1);
    expect(decodeClientBinary(socket.sentBinary[0])).toMatchObject({ type: BIN_VIDEO_FRAME, ...frame });
    expect(ctrl.snapshot.canListen).toBe(true);
    await ctrl.end();
  });

  it('releases an unacknowledged commit without replay and accepts only a matching start or rejection', async () => {
    const { ctrl, socket } = await connected();
    utterance(ctrl);
    const old = commits(socket)[0].commit_id;
    vi.advanceTimersByTime(9999);
    expect(ctrl.snapshot.canListen).toBe(false);
    vi.advanceTimersByTime(1);
    expect(ctrl.snapshot.canListen).toBe(true);
    expect(commits(socket)).toHaveLength(1);
    utterance(ctrl);
    const current = commits(socket)[1].commit_id;
    expect(current).not.toBe(old);
    start(socket, 'old', 1, old);
    socket.emitServerJson({ type: 'turn.error', code: 'empty_input', commit_id: old, epoch: 1, message: 'old' });
    done(socket, 'old', 1, true, old);
    expect(ctrl.snapshot).toMatchObject({ canListen: false, turnBusy: true, activeTurnId: null });
    socket.emitServerJson({ type: 'turn.error', code: 'turn_busy', commit_id: current, epoch: 1, message: 'busy' });
    expect(ctrl.snapshot).toMatchObject({ canListen: true, error: null, phase: 'listening' });
    await ctrl.end();
    expect(vi.getTimerCount()).toBe(0);
  });

  it('clears a stale speech notice when the next turn starts', async () => {
    const { ctrl, socket } = await connected();
    start(socket, 'first', 1);
    socket.emitServerJson({ type: 'turn.error', turn_id: 'first', epoch: 1, code: 'tts_error', message: 'failed' });
    expect(ctrl.snapshot.mediaNotice).toContain('Speech');
    done(socket, 'first', 1, false);
    start(socket, 'second', 2);
    expect(ctrl.snapshot.mediaNotice).toBeNull();
    await ctrl.end();
  });

  it('keeps new ownership and live UI when an interrupted turn finishes at the same or higher epoch', async () => {
    const { ctrl, socket } = await connected();
    start(socket, 'old', 1);
    await ctrl.sendText('replacement');
    const id = commits(socket)[0].commit_id;
    done(socket, 'earlier', 2, true);
    expect(ctrl.snapshot.turnBusy).toBe(true);
    start(socket, 'new', 3, id);
    socket.emitServerJson({ type: 'thinking.delta', epoch: 3, text: 'working' });
    socket.emitServerJson({ type: 'permission.request', epoch: 3, id: 'perm', name: 'tool', summary: 'test' });
    done(socket, 'old', 3, true);
    done(socket, 'stale', 4, true);
    socket.emitServerJson({ type: 'turn.error', turn_id: 'old', epoch: 4, code: 'engine_error', message: 'ignored' });
    expect(ctrl.snapshot).toMatchObject({ phase: 'thinking', epoch: 3, activeTurnId: 'new', canListen: false,
      liveThinking: 'working', pendingPermission: { id: 'perm' }, ttfaMs: null, turnsInterrupted: 3 });
    expect(ctrl.snapshot.transcript.at(-1)?.text).toBe('replacement');
    socket.emitServerJson({ type: 'turn.error', turn_id: 'new', commit_id: id, epoch: 4, code: 'tts_error', message: 'speech failed' });
    expect(ctrl.snapshot.activeTurnId).toBe('new');
    socket.emitServerJson({ type: 'turn.error', turn_id: 'new', commit_id: id, epoch: 4, code: 'engine_error', message: 'failed' });
    expect(ctrl.snapshot).toMatchObject({ phase: 'error', activeTurnId: null, canListen: false });
    await ctrl.end();
  });

  it('withholds full and minimized listening hints during local drain and the entire echo tail', async () => {
    const { TandemCallStage } = await import('../src/chat/call-stage');
    const stage = new TandemCallStage();
    const { ctrl, socket, finishPlayback } = await connected();
    function checkBusy(phase: string) {
      expect(ctrl.snapshot).toMatchObject({ phase, outputBusy: true, canListen: false, activeTurnId: null });
      for (const minimized of [true, false]) {
        Object.assign(stage, { controller: ctrl, snap: ctrl.snapshot, minimized });
        expect(markup(stage.render())).not.toMatch(/Listening|Speak naturally|Hands-free voice detection active/);
      }
      utterance(ctrl);
      expect(socket.sentBinary).toHaveLength(0);
    }
    start(socket, 'audio', 1);
    socket.emitServerBinary(encodeTtsAudio(1, TTS_SAMPLE_RATE, sineInt16(480, 0.2)));
    done(socket, 'audio', 1);
    socket.emitServerJson({ type: 'state', state: 'listening', epoch: 1 });
    checkBusy('speaking');
    finishPlayback();
    vi.advanceTimersByTime(649);
    checkBusy('cooldown');
    vi.advanceTimersByTime(1);
    expect(ctrl.snapshot.canListen).toBe(true);
    Object.assign(stage, { snap: ctrl.snapshot });
    expect(markup(stage.render())).toContain('Speak naturally');
    await ctrl.end();
  });

  it('clears uploaded partial speech on toggle and retains all four 100 ms barge-in chunks', async () => {
    const { ctrl, socket } = await connected();
    for (let i = 0; i < 3; i++) ctrl.handleMicChunk(sineInt16(1600, 0.2));
    expect(socket.sentBinary.length).toBeGreaterThan(0);
    ctrl.setAutoBargeIn(true);
    expect(socket.sentText).toEqual([{ type: 'media.clear', audio: true }]);
    expect(ctrl.snapshot.micSpeaking).toBe(false);
    for (let i = 0; i < 8; i++) ctrl.handleMicChunk(silenceInt16(1600));
    expect(commits(socket)).toEqual([]);
    start(socket, 'speaking', 1);
    socket.sentBinary.length = 0;
    const chunks = [0.3, 0.4, 0.5, 0.6].map(amp => sineInt16(1600, amp));
    for (const chunk of chunks) ctrl.handleMicChunk(chunk);
    expect(socket.sentText).toContainEqual({ type: 'turn.cancel' });
    expect(socket.sentBinary).toHaveLength(4);
    expect(decodeClientBinary(socket.sentBinary[0])).toMatchObject({ pcm: new Uint8Array(chunks[0].buffer) });
    ctrl.setAutoBargeIn(false);
    expect(socket.sentText.at(-1)).toEqual({ type: 'media.clear', audio: true });
    await ctrl.end();
  });

  it('keeps a failed draft and any newer edit, clearing only a successfully transmitted draft', async () => {
    const { TandemCallStage } = await import('../src/chat/call-stage');
    const { ctrl, socket } = await connected();
    const stage = Object.assign(new TandemCallStage(), { controller: ctrl, nudgeText: 'draft' }) as unknown as {
      sendNudge(event: Event): Promise<void>; nudgeText: string;
    };
    vi.spyOn(socket, 'send').mockImplementationOnce(() => { throw new Error('send failed'); });
    await stage.sendNudge(new Event('submit'));
    expect(stage.nudgeText).toBe('draft');
    expect(ctrl.snapshot.canListen).toBe(true);
    const sent = stage.sendNudge(new Event('submit'));
    expect(stage.nudgeText).toBe('draft');
    stage.nudgeText = 'edited';
    await sent;
    expect(stage.nudgeText).toBe('edited');
    await stage.sendNudge(new Event('submit'));
    expect(stage.nudgeText).toBe('');
    await ctrl.end();
  });
});

// Exercise the real audio engine, including its synchronous Web Audio calls.
function audioBrowser(initialState = 'running') {
  const events: string[] = [];
  const contexts: Context[] = [];
  const tracks: ReturnType<typeof makeFakeTrack>[] = [];
  const session = { type: 'ambient' };
  const page = Object.assign(new EventTarget(), { hidden: false });
  const graphNode = () => ({ connect: vi.fn(), disconnect: vi.fn() });
  const bufferSource = () => ({
    ...graphNode(), buffer: null, onended: null as (() => void) | null,
    start: vi.fn((_when: number) => {}), stop: vi.fn(),
  });
  class Context {
    state = initialState;
    currentTime = 0;
    getOutputTimestamp = vi.fn((): AudioTimestamp => ({}));
    createAnalyser = vi.fn(() => ({
      ...graphNode(), fftSize: 0, smoothingTimeConstant: 0, minDecibels: 0, maxDecibels: 0,
      getFloatTimeDomainData: vi.fn((samples: Float32Array) => samples.fill(0.125)),
      getFloatFrequencyData: vi.fn((bins: Float32Array) => bins.fill(-42)),
    }));
    sampleRate = 48000;
    destination = {};
    onstatechange: (() => void) | null = null;
    nodes: ReturnType<typeof bufferSource>[] = [];
    throwStart = false;
    constructor(...args: unknown[]) {
      expect(args).toEqual([]);
      events.push('create');
      contexts.push(this);
    }
    change(state: string) {
      this.state = state;
      this.onstatechange?.();
    }
    close = vi.fn(async () => { this.state = 'closed'; });
    resume = vi.fn(async () => { events.push('resume'); });
    createBuffer = vi.fn((_channels: number, length: number, rate: number) => ({
      duration: length / rate, getChannelData: () => new Float32Array(length),
    }));
    createBufferSource() {
      const node = bufferSource();
      if (this.throwStart) node.start.mockImplementation(() => { throw new Error('start failed'); });
      this.nodes.push(node);
      return node;
    }
    createGain = vi.fn(() => ({ ...graphNode(), gain: { value: 1 } }));
    createMediaStreamSource = vi.fn(graphNode);
    createScriptProcessor = vi.fn(() => ({ ...graphNode(), onaudioprocess: null }));
  }
  const getUserMedia = vi.fn(async () => {
    const { track, stream } = makeFakeStream('audio');
    tracks.push(track);
    return stream;
  });
  vi.stubGlobal('navigator', { audioSession: session, mediaDevices: { getUserMedia } });
  vi.stubGlobal('window', Object.assign(new EventTarget(), { AudioContext: Context, isSecureContext: true }));
  vi.stubGlobal('document', page);
  return { events, contexts, session, page, tracks, getUserMedia };
}

function binding(template: TemplateResult, name: string) {
  const index = template.strings.findIndex(part => part.endsWith(name + '='));
  expect(index).toBeGreaterThanOrEqual(0);
  return template.values[index];
}

function callView(backend: ChatBackend, existing = true) {
  const conv = { id: 'conv_01', messages: [], settings: {} };
  const view = new QseChat() as unknown as {
    conv: typeof conv | null;
    callOpen: boolean;
    callAudio: CallAudioRuntime | null;
    newChat(): Promise<typeof conv | undefined>;
    loadCallStage(): Promise<unknown>;
    startLiveCall(): Promise<void>;
    closeCall(): void;
    renderCallStage(): TemplateResult;
    renderComposer(c: typeof conv | null): TemplateResult;
  };
  Object.assign(view, { backend, caps: { calls: { enabled: true }, defaults: {} }, conv: existing ? conv : null, say: vi.fn() });
  return { view, conv };
}

describe('Call audio activation and handoff', () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it.each([true, false])('activates on the composer click before chat creation and lazy loading, existing=%s', async existing => {
    const { backend, socket } = makeSessionRig();
    const { view, conv } = callView(backend, existing);
    const { events, contexts, session } = audioBrowser('suspended');
    vi.stubGlobal('localStorage', { getItem: () => null });
    const composer = new QseChatComposer();
    const listener = binding(view.renderComposer(view.conv), '@ch-start-call') as () => void;
    Object.assign(composer, {
      caps: { calls: { enabled: true }, models: [] },
      dispatchEvent: (ev: Event) => { if (ev.type === 'ch-start-call') listener(); },
    });
    const button = composer.render().values.find(v => markup(v).includes('ch-call-btn')) as TemplateResult;
    const pending = vi.spyOn(view, 'startLiveCall');
    view.newChat = async () => {
      events.push('new');
      await Promise.resolve();
      view.conv = conv;
      return conv;
    };
    const load = view.loadCallStage.bind(view);
    view.loadCallStage = () => { events.push('import'); return load(); };
    (binding(button, '@click') as () => void)();
    expect(events).toEqual(['create', 'resume', existing ? 'import' : 'new']);
    const ctx = contexts[0];
    expect(ctx.nodes[0].start).toHaveBeenCalledWith(0);
    ctx.change('running');
    await pending.mock.results[0].value;
    expect(events.at(-1)).toBe('import');
    expect(view.callOpen).toBe(true);
    const template = view.renderCallStage();
    const runtime = binding(template, '.audioRuntime') as CallAudioRuntime;
    expect(runtime.context).toBe(ctx);

    const { TandemCallStage } = await import('../src/chat/call-stage');
    const stage = new TandemCallStage();
    Object.assign(backend, { openCallSocket: () => socket });
    vi.spyOn(CallMediaCapture.prototype, 'startCamera').mockResolvedValueOnce(makeFakeStream('video').stream);
    Object.assign(stage, { backend, conversationId: conv.id, audioRuntime: runtime });
    const mounted = stage as unknown as { ensureSession(): void; controller: CallSessionController; teardownSession(): void };
    mounted.ensureSession();
    await vi.waitFor(() => expect(mounted.controller.snapshot.micReady).toBe(true));
    socket.onopen?.();
    socket.emitServerBinary(encodeTtsAudio(0, TTS_SAMPLE_RATE, sineInt16(480, 0.3)));
    expect(mounted.controller.snapshot).toMatchObject({ audioState: 'running', assistantAudioActive: true });
    expect(ctx.createMediaStreamSource).toHaveBeenCalledOnce();
    expect(ctx.nodes.at(-1)?.start).toHaveBeenCalledWith(0.045);
    expect(contexts).toHaveLength(1);
    mounted.teardownSession();
    view.closeCall();
    expect(ctx.close).toHaveBeenCalledOnce();
    expect(session.type).toBe('ambient');
  });

  it('cancels a pending new chat on disconnect without allowing a late response to mount the stage', async () => {
    const { contexts, session } = audioBrowser('suspended');
    const { backend } = makeSessionRig();
    const { view, conv } = callView(backend, false);
    let finish!: () => void;
    Object.assign(backend, { createConversation: () => new Promise(resolve => { finish = () => resolve(conv); }) });
    const load = vi.spyOn(view, 'loadCallStage');
    const start = view.startLiveCall();
    await view.startLiveCall();
    expect(contexts).toHaveLength(1);
    (view as unknown as QseChat).disconnectedCallback();
    expect(contexts[0].close).toHaveBeenCalledOnce();
    expect(session.type).toBe('ambient');
    finish();
    await start;
    expect(view.conv).toBeNull();
    expect(load).not.toHaveBeenCalled();
    expect(view.callOpen).toBe(false);
  });

  it.each(['new', 'empty', 'import', 'abandon', 'navigation'])('disposes the activated runtime on %s before mounting', async reason => {
    const { contexts, session } = audioBrowser();
    const { view } = callView(makeSessionRig().backend, !['new', 'empty'].includes(reason));
    view.newChat = async () => {
      if (reason === 'new') throw new Error('failed');
      return undefined;
    };
    view.loadCallStage = async () => { if (reason === 'import') throw new Error('failed'); };
    const start = view.startLiveCall();
    expect(session.type).toBe('play-and-record');
    if (reason === 'abandon') {
      view.closeCall();
      expect(contexts[0].close).toHaveBeenCalledOnce();
    }
    if (reason === 'navigation') view.conv = null;
    await start;
    expect(view.callOpen).toBe(false);
    expect(view.callAudio).toBeNull();
    expect(contexts[0].close).toHaveBeenCalledOnce();
    expect(session.type).toBe('ambient');
  });

  it('releases the handed-off context immediately if call admission fails and starts fresh on retry', async () => {
    const { contexts, session } = audioBrowser();
    const { backend, socket, capture } = makeSessionRig();
    const runtime = new CallAudioRuntime();
    runtime.activateFromGesture();
    const ctrl = new CallSessionController({ backend, audioRuntime: runtime, createCapture: () => capture, createSocket: () => socket });
    vi.mocked(backend.startCall).mockRejectedValueOnce(new Error('offline'));
    await ctrl.start('conv_01');
    expect(ctrl.snapshot).toMatchObject({ phase: 'error', audioState: 'disposed' });
    expect(contexts[0].close).toHaveBeenCalledOnce();
    expect(session.type).toBe('ambient');
    const retry = ctrl.start('conv_01');
    expect(contexts).toHaveLength(2);
    await retry;
    await ctrl.end();
    expect(contexts[1].close).toHaveBeenCalledOnce();
    expect(session.type).toBe('ambient');
  });

  it('restores the page audio session only after a replacement stage also tears down', () => {
    const { contexts, session } = audioBrowser();
    const first = new CallAudioRuntime();
    const replacement = new CallAudioRuntime();
    first.activateFromGesture();
    replacement.activateFromGesture();
    first.dispose();
    expect(session.type).toBe('play-and-record');
    replacement.dispose();
    expect(session.type).toBe('ambient');
    for (const ctx of contexts) expect(ctx.close).toHaveBeenCalledOnce();
  });
});

describe('Shared native-rate capture, playback and recovery', () => {
  beforeEach(() => { vi.useFakeTimers(); });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });
  const pcm = new Uint8Array(sineInt16(480, 0.3).buffer);
  const tts = encodeTtsAudio(0, TTS_SAMPLE_RATE, sineInt16(480, 0.3));

  function realSession(state = 'running') {
    const browser = audioBrowser(state);
    const { backend, socket, capture } = makeSessionRig();
    const runtime = new CallAudioRuntime();
    const ctrl = new CallSessionController({
      backend, createSocket: () => socket, createCapture: () => capture, audioRuntime: runtime, pingIntervalMs: 0,
    });
    const start = ctrl.start('conv_01');
    return { ...browser, ctrl, socket, capture, start, ctx: browser.contexts[0] };
  }

  it('keeps the original 45 ms lead without a tap and detaches only the parallel tap on disable', () => {
    const { contexts } = audioBrowser();
    const audio = new CallAudioEngine();
    audio.enqueuePcm(pcm);
    const ctx = contexts[0];
    const gain = ctx.createGain.mock.results[0].value;
    expect(ctx.nodes[0].start).toHaveBeenCalledWith(0.045);
    expect(ctx.createAnalyser).not.toHaveBeenCalled();
    expect(audio.readPlaybackProbe()).toBeNull();
    audio.setCompanionActive(true);
    audio.setCompanionActive(true);
    const tap = ctx.createAnalyser.mock.results[0].value;
    expect(ctx.createAnalyser).toHaveBeenCalledOnce();
    expect(tap).toMatchObject({ fftSize: 1024, smoothingTimeConstant: 0.15, minDecibels: -90, maxDecibels: -15 });
    expect(gain.connect).toHaveBeenCalledWith(ctx.destination);
    expect(gain.connect).toHaveBeenCalledWith(tap);
    expect(tap.connect).not.toHaveBeenCalled();
    expect(audio.readPlaybackProbe()?.inhaling).toBe(false);
    ctx.currentTime = 0.05;
    expect(audio.readPlaybackProbe()?.audible).toBe(true);
    audio.setCompanionActive(false);
    expect(gain.disconnect).toHaveBeenCalledExactlyOnceWith(tap);
    expect(tap.disconnect).toHaveBeenCalledOnce();
    expect(audio.readPlaybackProbe()).toBeNull();
    expect(audio.isPlaying()).toBe(true);
    audio.dispose();
  });

  it('aligns the 120 ms onset, contiguous audio and 45 ms underrun recovery with AEC and the device clock', () => {
    const { contexts } = audioBrowser();
    const onPlaybackStart = vi.fn(), onOutputLevel = vi.fn();
    const audio = new CallAudioEngine({ onPlaybackStart, onOutputLevel });
    const feed = vi.spyOn(audio.aec, 'feedPlayback');
    audio.setCompanionActive(true);
    expect(contexts).toHaveLength(0);
    audio.enqueuePcm(pcm);
    audio.enqueuePcm(pcm);
    const ctx = contexts[0];
    const tap = ctx.createAnalyser.mock.results[0].value;
    const p = audio.readPlaybackProbe()!;
    const { waveform, spectrum } = p;
    expect(p).toMatchObject({ sampleRate: 48000, startAt: 0.12, audible: false, inhaling: true, inhaleProgress: 0 });
    expect(p.endAt).toBeCloseTo(0.16);
    expect(ctx.nodes[0].start).toHaveBeenCalledWith(0.12);
    expect(ctx.nodes[1].start.mock.calls[0][0]).toBeCloseTo(0.14, 9);
    expect(onOutputLevel).toHaveBeenCalledTimes(2);
    expect(onOutputLevel.mock.calls[0][0]).toBeGreaterThan(0);
    expect(onOutputLevel.mock.calls[0][1]).toHaveLength(12);
    ctx.currentTime = 0.13;
    vi.advanceTimersByTime(180);
    expect(onPlaybackStart).toHaveBeenCalledOnce();
    ctx.getOutputTimestamp.mockReturnValueOnce({ contextTime: 0.06, performanceTime: 10 });
    expect(audio.readPlaybackProbe()).toMatchObject({ now: 0.06, startAt: 0.12, inhaling: true, inhaleProgress: 0.5 });
    expect(tap.getFloatFrequencyData).toHaveBeenCalledOnce(); // Rendered ahead of device output.
    ctx.getOutputTimestamp.mockImplementationOnce(() => { throw new Error('device unavailable'); });
    expect(audio.readPlaybackProbe()).toBe(p);
    expect(p).toMatchObject({ now: 0.13, audible: true, inhaling: false });
    expect(waveform).toHaveLength(1024);
    expect(spectrum).toHaveLength(512);
    expect(waveform[1]).toBe(0.125);
    expect(spectrum[4]).toBe(-42);
    audio.setSpeakerMuted(true);
    expect(audio.readPlaybackProbe()?.audible).toBe(false);
    audio.setSpeakerMuted(false);
    audio.setVolume(0);
    expect(audio.readPlaybackProbe()?.audible).toBe(false);
    audio.setVolume(1);
    expect(audio.readPlaybackProbe()?.waveform).toBe(waveform);
    expect(audio.readPlaybackProbe()?.spectrum).toBe(spectrum);
    ctx.currentTime = 0.17; // The browser has not yet fired onended.
    expect(audio.readPlaybackProbe()?.audible).toBe(false);
    audio.enqueuePcm(pcm);
    expect(ctx.nodes[2].start.mock.calls[0][0]).toBeCloseTo(0.215, 9);
    expect(audio.readPlaybackProbe()?.inhaling).toBe(false);
    expect(feed).toHaveBeenCalledTimes(3);
    for (let i = 0; i < 3; i++) {
      expect(feed.mock.calls[i][1]).toBe(TTS_SAMPLE_RATE);
      expect(feed.mock.calls[i][2]).toBe(ctx.nodes[i].start.mock.calls[0][0]);
    }
    audio.dispose();
    expect(tap.disconnect).toHaveBeenCalledOnce();
    expect(audio.readPlaybackProbe()).toBeNull();
  });

  it('returns the rendered window nearest to the output timestamp on a delayed device', () => {
    const { contexts } = audioBrowser();
    const audio = new CallAudioEngine();
    audio.setCompanionActive(true);
    audio.enqueuePcm(new Uint8Array(sineInt16(12000, 0.3).buffer));
    const ctx = contexts[0];
    const tap = ctx.createAnalyser.mock.results[0].value;
    ctx.getOutputTimestamp.mockImplementation(() => ({ contextTime: ctx.currentTime - 0.07 }));
    ctx.currentTime = 0.14;
    const p = audio.readPlaybackProbe()!;
    expect(p.audible).toBe(false);
    const { waveform, spectrum } = p;
    tap.getFloatTimeDomainData.mockImplementation((samples: Float32Array) => samples.fill(0.5));
    tap.getFloatFrequencyData.mockImplementation((bins: Float32Array) => bins.fill(-25));
    ctx.currentTime = 0.2;
    expect(audio.readPlaybackProbe()?.audible).toBe(true);
    expect(waveform[1]).toBe(0.125);
    expect(spectrum[4]).toBe(-42);
    ctx.currentTime = 0.26;
    expect(audio.readPlaybackProbe()?.waveform).toBe(waveform);
    expect(waveform[1]).toBe(0.5);
    expect(spectrum[4]).toBe(-25);
    audio.dispose();
  });

  it('invalidates the reusable probe immediately on flush, suspension, interruption and disposal', () => {
    const { contexts } = audioBrowser();
    const audio = new CallAudioEngine();
    audio.setCompanionActive(true);
    audio.enqueuePcm(pcm);
    const ctx = contexts[0];
    ctx.currentTime = 0.125;
    const probe = audio.readPlaybackProbe()!;
    const before = probe.generation;
    expect(probe.audible).toBe(true);
    audio.flush();
    expect(probe).toMatchObject({ generation: before + 1, audible: false, startAt: 0, endAt: 0, inhaling: false });
    expect(audio.readPlaybackProbe()).toBe(probe);
    ctx.change('suspended');
    expect(probe.generation).toBe(before + 2);
    ctx.change('running');
    audio.enqueuePcm(pcm);
    expect(audio.readPlaybackProbe()?.inhaling).toBe(true);
    ctx.change('interrupted');
    expect(probe.generation).toBe(before + 3);
    expect(probe.inhaling).toBe(false);
    audio.dispose();
    expect(probe.generation).toBe(before + 4);
  });

  it('arms inhale once per TTS utterance even when the playback queue drains between chunks', async () => {
    const { ctrl, socket, start, ctx } = realSession();
    await start;
    socket.onopen?.();
    ctrl.setCompanionActive(true);
    const offset = ctx.nodes.length;
    socket.emitServerJson({ type: 'tts.start', epoch: 0, sample_rate: TTS_SAMPLE_RATE });
    socket.emitServerBinary(tts);
    expect(ctrl.playbackProbe?.inhaling).toBe(true);
    ctx.currentTime = 0.15;
    ctx.nodes[offset].onended?.();
    socket.emitServerBinary(tts);
    expect(ctrl.playbackProbe?.inhaling).toBe(false);
    expect(ctx.nodes[offset + 1].start.mock.calls[0][0]).toBeCloseTo(0.195, 9);
    socket.emitServerJson({ type: 'tts.end', epoch: 0, ttfa_ms: null, rtf: null });
    ctx.currentTime = 0.3;
    ctx.nodes[offset + 1].onended?.();
    socket.emitServerJson({ type: 'tts.start', epoch: 0, sample_rate: TTS_SAMPLE_RATE });
    socket.emitServerBinary(tts);
    expect(ctrl.playbackProbe?.startAt).toBeCloseTo(0.42, 9);
    const generation = ctrl.playbackProbe!.generation;
    ctrl.interrupt();
    expect(ctrl.playbackProbe?.generation).toBe(generation + 1);
    expect(ctrl.playbackProbe?.inhaling).toBe(false);
    await ctrl.end();
  });

  it('distinguishes a duplex gap from a new speaking decision without TTS markers', async () => {
    const { ctrl, socket, start, ctx } = realSession();
    const view = await start;
    socket.onopen?.();
    socket.emitServerJson({ ...view!, type: 'session.ready', call_mode: 'full_duplex' });
    ctrl.setCompanionActive(true);
    socket.emitServerJson({ type: 'duplex.state', state: 'speaking', gen_epoch: 0 });
    socket.emitServerBinary(tts);
    expect(ctrl.playbackProbe?.inhaling).toBe(true);
    ctx.currentTime = 0.2;
    ctx.nodes.at(-1)?.onended?.();
    socket.emitServerJson({ type: 'duplex.unit_done', unit_seq: 1 });
    socket.emitServerBinary(tts);
    expect(ctrl.playbackProbe?.startAt).toBeCloseTo(0.245, 9);
    ctx.currentTime = 0.4;
    ctx.nodes.at(-1)?.onended?.();
    socket.emitServerJson({ type: 'duplex.state', state: 'listening', gen_epoch: 0 });
    socket.emitServerJson({ type: 'duplex.state', state: 'speaking', gen_epoch: 0 });
    socket.emitServerBinary(tts);
    expect(ctrl.playbackProbe?.startAt).toBeCloseTo(0.52, 9);
    expect(ctrl.snapshot.interruptSerial).toBe(0);
    await ctrl.end();
  });

  it('merges turn measurements, tracks the audio clock through drain and counts only resumed gaps', async () => {
    const { ctrl, socket, start, ctx } = realSession();
    await start;
    socket.onopen?.();
    const at = Date.now();
    expect(await ctrl.commitInput()).toBe(true);
    const commit_id = ctrl.snapshot.telemetry?.commitId;
    const identity = { epoch: 1, turn_id: 'measured', commit_id };
    socket.emitServerJson({ type: 'turn.start', ...identity, user_message_id: 'input', has_audio: true, frames_attached: 0 });
    socket.emitServerJson({ type: 'tts.start', epoch: 1, sample_rate: TTS_SAMPLE_RATE });
    const frame = encodeTtsAudio(1, TTS_SAMPLE_RATE, sineInt16(480, 0.3));
    vi.advanceTimersByTime(200);
    const offset = ctx.nodes.length; // Exclude the silent unlock frame.
    socket.emitServerBinary(frame);
    socket.emitServerBinary(frame);
    expect(ctrl.snapshot.telemetry).toMatchObject({
      speechEndMs: at, commitSentMs: at, firstPcmScheduledMs: at + 200, outputUnderruns: 0,
    });
    expect(ctrl.snapshot.telemetry?.audibleTtfaMs).toBeUndefined();
    // Two contiguous 20 ms frames start 45 ms into the running context.
    ctx.currentTime = 0.09;
    vi.advanceTimersByTime(90);
    ctx.nodes[offset].onended?.();
    ctx.nodes[offset + 1].onended?.();
    expect(ctrl.snapshot.telemetry).toMatchObject({
      audibleTtfaMs: 245, playbackStartedMs: at + 245, playbackDrainedMs: at + 285, outputUnderruns: 0,
    });
    ctx.currentTime = 0.1;
    vi.advanceTimersByTime(10);
    socket.emitServerBinary(frame);
    expect(ctrl.snapshot.telemetry?.outputUnderruns).toBe(1);
    expect(ctrl.snapshot.telemetry?.playbackDrainedMs).toBeUndefined();
    // Scheduling also detects starvation when the old node's onended callback is late.
    ctx.currentTime = 0.17;
    vi.advanceTimersByTime(70);
    socket.emitServerBinary(frame);
    ctx.nodes[offset + 2].onended?.();
    socket.emitServerJson({ type: 'tts.end', epoch: 1, ttfa_ms: 160, rtf: 0.8 });
    const server = { first_pcm_sent_ms: 180, cached_tokens: 42, turn_total_ms: 350 };
    const done = { ...identity, assistant_message_id: null, text: '', reasoning: '', tool_calls: [],
      interrupted: false, ttfa_ms: 160, tts_rtf: 0.8, telemetry: server };
    socket.emitServerJson({ type: 'turn.done', ...done });
    expect(ctrl.snapshot.telemetry?.playbackDrainedMs).toBeUndefined();
    ctx.currentTime = 0.24;
    vi.advanceTimersByTime(70);
    ctx.nodes[offset + 3].onended?.();
    expect(ctrl.snapshot.telemetry).toMatchObject({
      server, audibleTtfaMs: 245, playbackDrainedMs: at + 435, outputUnderruns: 2,
    });
    await ctrl.sendText('another');
    expect(ctrl.snapshot.telemetry?.speechEndMs).toBeUndefined();
    expect(ctrl.snapshot.telemetry?.outputUnderruns).toBe(0);
    expect(ctrl.snapshot.telemetry?.server).toBeUndefined();
    expect(ctrl.snapshot.telemetry?.audibleTtfaMs).toBeUndefined();
    await ctrl.end();
  });

  it('does not report a scheduled buffer flushed before playback, or merge a stale cancellation', async () => {
    const { ctrl, socket, start, ctx } = realSession();
    await start;
    socket.onopen?.();
    await ctrl.sendText('one');
    const identity = { turn_id: 'old', epoch: 1, commit_id: ctrl.snapshot.telemetry?.commitId };
    socket.emitServerJson({ type: 'turn.start', ...identity, user_message_id: 'one', has_audio: false, frames_attached: 0 });
    socket.emitServerJson({ type: 'tts.start', epoch: 1, sample_rate: TTS_SAMPLE_RATE });
    socket.emitServerBinary(encodeTtsAudio(1, TTS_SAMPLE_RATE, sineInt16(480, 0.3)));
    ctx.currentTime = 0.01;
    ctrl.interrupt();
    expect(ctrl.snapshot.telemetry?.playbackStartedMs).toBeUndefined();
    expect(ctrl.snapshot.telemetry?.playbackDrainedMs).toBeUndefined();
    await ctrl.sendText('two');
    socket.emitServerJson({ type: 'turn.done', ...identity, assistant_message_id: null,
      text: '', reasoning: '', tool_calls: [], interrupted: true, ttfa_ms: 123, tts_rtf: null,
      telemetry: { cancel_origin: 'user_interrupt' } });
    expect(ctrl.snapshot.telemetry?.server).toBeUndefined();
    expect(ctrl.snapshot.telemetry?.firstPcmScheduledMs).toBeUndefined();
    await ctrl.end();
  });

  async function recoveryButton(ctrl: CallSessionController, text: string) {
    const { TandemCallStage } = await import('../src/chat/call-stage');
    const stage = new TandemCallStage();
    Object.assign(stage, { controller: ctrl, snap: ctrl.snapshot });
    expect(markup(stage.render())).toContain(text);
    stage.minimized = true;
    const template = stage.render() as TemplateResult;
    const banner = template.values.find(v => markup(v).includes(text)) as TemplateResult;
    return binding(banner, '@click') as () => void;
  }

  it('isolates the silent mic sink, keeps TTS through stop/switch, and restores browser session exactly once', async () => {
    const { contexts, session, tracks, getUserMedia } = audioBrowser();
    const audio = new CallAudioEngine();
    expect(audio.audioState).toBe('inactive');
    await audio.startMic();
    const ctx = contexts[0];
    expect(session.type).toBe('play-and-record');
    const sink = ctx.createGain.mock.results[0].value;
    expect(sink.gain.value).toBe(0);
    expect(sink.connect).toHaveBeenCalledWith(ctx.destination);
    expect(ctx.createScriptProcessor.mock.results[0].value.connect).toHaveBeenCalledWith(sink);
    audio.enqueuePcm(pcm);
    const output = ctx.createGain.mock.results[1].value;
    expect(output.connect).toHaveBeenCalledWith(ctx.destination);
    expect(output.gain.value).toBe(1);
    expect(ctx.nodes[0].connect).toHaveBeenCalledWith(output);
    expect(ctx.createBuffer).toHaveBeenCalledWith(1, 480, TTS_SAMPLE_RATE);
    audio.stopMic();
    expect(sink.disconnect).toHaveBeenCalledOnce();
    expect(tracks[0].stop).toHaveBeenCalledOnce();
    await audio.startMic('second');
    await audio.startMic('third');
    expect(getUserMedia).toHaveBeenLastCalledWith(expect.objectContaining({ audio: expect.objectContaining({ deviceId: { exact: 'third' } }) }));
    expect(contexts).toHaveLength(1);
    expect(ctx.close).not.toHaveBeenCalled();
    expect(output.disconnect).not.toHaveBeenCalled();
    expect(audio.isPlaying()).toBe(true);
    audio.enqueuePcm(pcm);
    expect(ctx.nodes[1].connect).toHaveBeenCalledWith(output);
    audio.dispose();
    audio.dispose();
    await audio.startMic();
    audio.unlockPlayback();
    expect(audio.audioState).toBe('disposed');
    expect(contexts).toHaveLength(1);
    expect(tracks).toHaveLength(3);
    for (const track of tracks) expect(track.stop).toHaveBeenCalledOnce();
    expect(output.disconnect).toHaveBeenCalledOnce();
    expect(ctx.close).toHaveBeenCalledOnce();
    expect(session.type).toBe('ambient');
    expect(vi.getTimerCount()).toBe(0);
  });

  it('keeps buffers contiguous with only 2 ms left, then cushions a new burst after drain', () => {
    const { contexts } = audioBrowser();
    const audio = new CallAudioEngine();
    audio.enqueuePcm(pcm);
    const ctx = contexts[0];
    expect(ctx.nodes[0].start).toHaveBeenCalledWith(0.045);
    ctx.currentTime = 0.063;
    audio.enqueuePcm(pcm);
    expect(ctx.nodes[1].start.mock.calls[0][0]).toBeCloseTo(0.065, 9);
    ctx.nodes[0].onended?.();
    expect(audio.isPlaying()).toBe(true);
    ctx.nodes[1].onended?.();
    expect(audio.isPlaying()).toBe(false);
    ctx.currentTime = 1;
    audio.enqueuePcm(pcm);
    expect(ctx.nodes[2].start).toHaveBeenCalledWith(1.045);
    audio.dispose();
  });

  it('registers the worklet once across mic changes, even when the first install is still pending', async () => {
    const { contexts, tracks } = audioBrowser();
    const audio = new CallAudioEngine();
    audio.unlockPlayback();
    const ctx = contexts[0];
    let finish!: () => void;
    const addModule = vi.fn(() => new Promise<void>(resolve => { finish = resolve; }));
    Object.assign(ctx, { audioWorklet: { addModule } });
    const worklets: { connect: ReturnType<typeof vi.fn> }[] = [];
    vi.stubGlobal('AudioWorkletNode', class {
      port = { onmessage: null };
      connect = vi.fn();
      disconnect = vi.fn();
      constructor() { worklets.push(this); }
    });
    const first = audio.startMic();
    await vi.advanceTimersByTimeAsync(0);
    expect(addModule).toHaveBeenCalledOnce();
    const second = audio.startMic('replacement');
    await vi.advanceTimersByTimeAsync(0);
    expect(addModule).toHaveBeenCalledOnce();
    finish();
    await Promise.all([first, second]);
    expect(worklets).toHaveLength(1);
    expect(worklets[0].connect).toHaveBeenCalledWith(ctx.createGain.mock.results[1].value);
    expect(ctx.createScriptProcessor).not.toHaveBeenCalled();
    expect(tracks[0].stop).toHaveBeenCalledOnce();
    expect(tracks[1].stop).not.toHaveBeenCalled();
    expect(ctx.close).not.toHaveBeenCalled();
    audio.dispose();
    expect(ctx.close).toHaveBeenCalledOnce();
  });

  it.each(['suspended', 'interrupted'])('never claims playback when %s and synchronously retries from the stage button', async state => {
    const { ctrl, ctx, start, socket } = realSession();
    await start;
    socket.onopen?.();
    ctx.change(state);
    ctx.resume.mockRejectedValueOnce(new Error('blocked'));
    const before = ctx.nodes.length;
    const snapshots: boolean[] = [];
    ctrl.subscribe(s => snapshots.push(s.assistantAudioActive));
    socket.emitServerBinary(tts);
    expect(ctx.resume).toHaveBeenCalledOnce();
    await Promise.resolve();
    expect(ctx.nodes).toHaveLength(before);
    expect(snapshots).not.toContain(true);
    expect(ctrl.snapshot).toMatchObject({
      audioState: state === 'suspended' ? 'blocked' : 'interrupted',
      assistantAudioActive: false, outputBusy: false, micReady: false,
    });
    const tap = await recoveryButton(ctrl, 'Tap to enable audio');
    ctx.resume.mockImplementationOnce(async () => { ctx.state = 'running'; });
    tap();
    expect(ctx.resume).toHaveBeenCalledTimes(2);
    await Promise.resolve();
    expect(ctrl.snapshot).toMatchObject({ audioState: 'running', canListen: true });
    expect(ctx.nodes).toHaveLength(before + 1); // Only the silent primer, never a stale turn.
    socket.emitServerBinary(tts);
    expect(ctrl.snapshot.assistantAudioActive).toBe(true);
    ctx.nodes.at(-1)?.onended?.();
    vi.advanceTimersByTime(650);
    expect(ctrl.snapshot.canListen).toBe(true);
    await ctrl.end();
  });

  it('does not lose the first chunk on successful async resume or play an interrupted queue later', async () => {
    const { contexts } = audioBrowser('suspended');
    const onPlaybackChange = vi.fn();
    const audio = new CallAudioEngine({ onPlaybackChange });
    audio.enqueuePcm(pcm);
    audio.enqueuePcm(pcm);
    const ctx = contexts[0];
    expect(ctx.resume).toHaveBeenCalledOnce();
    expect(audio.isPlaying()).toBe(false);
    ctx.change('running');
    expect(ctx.nodes).toHaveLength(2);
    expect(onPlaybackChange).toHaveBeenCalledExactlyOnceWith(true);
    ctx.change('interrupted');
    for (const node of ctx.nodes) expect(node.stop).toHaveBeenCalledOnce();
    expect(onPlaybackChange).toHaveBeenLastCalledWith(false);
    audio.enqueuePcm(pcm);
    audio.flush();
    ctx.change('running');
    await Promise.resolve();
    expect(ctx.nodes).toHaveLength(2);
    expect(audio.isPlaying()).toBe(false);
    audio.dispose();
  });

  it('clears every source and emits false if start throws, including midway through a burst', () => {
    const { contexts } = audioBrowser();
    const onPlaybackChange = vi.fn();
    const audio = new CallAudioEngine({ onPlaybackChange });
    audio.unlockPlayback();
    const ctx = contexts[0];
    ctx.throwStart = true;
    audio.enqueuePcm(pcm);
    expect(onPlaybackChange).toHaveBeenCalledExactlyOnceWith(false);
    expect(audio.isPlaying()).toBe(false);
    expect(audio.audioState).toBe('failed');
    ctx.throwStart = false;
    audio.unlockPlayback();
    audio.enqueuePcm(pcm);
    expect(audio.isPlaying()).toBe(true);
    ctx.throwStart = true;
    audio.enqueuePcm(pcm);
    expect(audio.isPlaying()).toBe(false);
    expect(onPlaybackChange).toHaveBeenLastCalledWith(false);
    for (const i of [1, 3, 4]) {
      expect(ctx.nodes[i].disconnect).toHaveBeenCalledOnce();
      expect(ctx.nodes[i].onended).toBeNull();
    }
    expect(vi.getTimerCount()).toBe(0);
    audio.dispose();
  });

  it('keeps VAD available on playback failure and plays again after a tap', async () => {
    const { ctrl, ctx, socket, start } = realSession();
    await start;
    socket.onopen?.();
    ctx.throwStart = true;
    socket.emitServerBinary(tts);
    expect(ctrl.snapshot).toMatchObject({ audioState: 'failed', assistantAudioActive: false, outputBusy: false, canListen: true });
    const tap = await recoveryButton(ctrl, 'Tap to enable audio');
    ctx.throwStart = false;
    tap();
    expect(ctrl.snapshot.audioState).toBe('running');
    socket.emitServerBinary(tts);
    expect(ctrl.snapshot.assistantAudioActive).toBe(true);
    await ctrl.end();
  });

  it('starts the camera while resume hangs, bounds activation and ignores late completion after end', async () => {
    const { ctrl, ctx, socket, start, capture, tracks, session } = realSession();
    let finish!: () => void;
    ctx.state = 'suspended';
    ctx.resume.mockImplementation(() => new Promise(resolve => { finish = resolve; }));
    await start;
    expect(capture.startCamera).toHaveBeenCalledOnce();
    socket.onopen?.();
    expect(ctx.resume).toHaveBeenCalledOnce();
    expect(ctrl.snapshot).toMatchObject({ audioState: 'activating', micReady: false });
    socket.emitServerBinary(tts);
    vi.advanceTimersByTime(2000);
    expect(ctrl.snapshot).toMatchObject({ audioState: 'blocked', outputBusy: false });
    await ctrl.end();
    finish();
    await Promise.resolve();
    expect(ctrl.snapshot.audioState).toBe('disposed');
    expect(ctx.close).toHaveBeenCalledOnce();
    expect(tracks[0].stop).toHaveBeenCalledOnce();
    expect(capture.dispose).toHaveBeenCalledOnce();
    expect(session.type).toBe('ambient');
    expect(vi.getTimerCount()).toBe(0);
  });

  it('releases playback on interruption, retries on foreground, and detaches listeners on end', async () => {
    const { ctrl, ctx, start, socket, page } = realSession();
    await start;
    socket.onopen?.();
    socket.emitServerBinary(tts);
    page.hidden = true;
    ctx.change('interrupted');
    page.dispatchEvent(new Event('visibilitychange'));
    expect(ctx.resume).not.toHaveBeenCalled();
    expect(ctrl.snapshot).toMatchObject({ audioState: 'interrupted', assistantAudioActive: false, micReady: false });
    expect(ctx.nodes.at(-1)?.stop).toHaveBeenCalledOnce();
    page.hidden = false;
    ctx.resume.mockImplementationOnce(async () => { ctx.state = 'running'; });
    page.dispatchEvent(new Event('visibilitychange'));
    await Promise.resolve();
    vi.advanceTimersByTime(650);
    expect(ctrl.snapshot).toMatchObject({ audioState: 'running', canListen: true });
    await ctrl.end();
    expect(ctx.onstatechange).toBeNull();
    page.dispatchEvent(new Event('visibilitychange'));
    expect(ctx.resume).toHaveBeenCalledOnce();
    expect(vi.getTimerCount()).toBe(0);
  });

  it('handles hardware mute, unmute, disconnect and explicit mic reacquisition without rebuilding playback', async () => {
    const { ctrl, ctx, tracks, contexts, socket, start } = realSession();
    await start;
    socket.onopen?.();
    const track = tracks[0] as unknown as MediaStreamTrack;
    const event = new Event('mute');
    track.onmute?.(event);
    expect(ctrl.snapshot).toMatchObject({ micReady: false, canListen: false, micNotice: expect.stringMatching(/interrupted/) });
    expect(socket.sentText).toContainEqual({ type: 'media.clear', audio: true });
    track.onunmute?.(event);
    expect(ctrl.snapshot).toMatchObject({ micReady: true, canListen: true, micNotice: null });
    socket.emitServerBinary(tts);
    track.onended?.(event);
    expect(ctrl.snapshot).toMatchObject({ micReady: false, assistantAudioActive: true, micNotice: expect.stringMatching(/disconnected/) });
    expect(track.onmute).toBeNull();
    const tap = await recoveryButton(ctrl, 'Retry microphone');
    tap();
    await vi.advanceTimersByTimeAsync(0);
    expect(tracks).toHaveLength(2);
    expect(ctrl.snapshot).toMatchObject({ micReady: true, micNotice: null, assistantAudioActive: true });
    expect(contexts).toHaveLength(1);
    expect(ctx.close).not.toHaveBeenCalled();
    await ctrl.end();
    expect(tracks[1].onended).toBeNull();
  });
});

describe('Safari Continuity Camera acquisition and refresh', () => {
  const invalid = new DOMException('Invalid constraint', 'OverconstrainedError');
  const resolution = { width: { ideal: 1280 }, height: { ideal: 720 } };
  const processing = { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: { ideal: 1 } };

  beforeEach(() => { vi.useFakeTimers(); });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it.each(['default', 'device', 'flip'])('relaxes %s camera constraints all the way to bare video', async mode => {
    const camera = makeFakeStream('video');
    const getUserMedia = vi.fn(async ({ video }: MediaStreamConstraints) => {
      if (video !== true) throw invalid;
      return camera.stream;
    });
    vi.stubGlobal('navigator', { mediaDevices: { getUserMedia } });
    const capture = new CallMediaCapture();
    if (mode === 'flip') await capture.flipCamera();
    else await capture.startCamera(mode === 'device' ? { deviceId: 'stale' } : undefined);
    const facingMode = { ideal: mode === 'flip' ? 'environment' : 'user' };
    const deviceId = { exact: 'stale' };
    const preferred: MediaTrackConstraints[] = mode === 'device'
      ? [{ ...resolution, deviceId }, { deviceId }, { ...resolution, deviceId: { ideal: 'stale' } }]
      : [{ ...resolution, facingMode }, { facingMode }];
    if (mode === 'flip') preferred.unshift({ ...resolution, facingMode: { exact: 'environment' } });
    expect(getUserMedia.mock.calls.map(([c]) => c)).toEqual([...preferred, resolution, true].map(video => ({ video })));
    expect(capture.cameraStream).toBe(camera.stream);
    expect(capture.cameraDeviceId).toBe('video-dev-1');
    capture.dispose();
  });

  it.each([undefined, 'stale'])('relaxes microphone preferences for device %s down to bare audio', async id => {
    const { getUserMedia, contexts } = audioBrowser();
    const preferred = id ? [{ ...processing, deviceId: { exact: id } }, { ...processing, deviceId: { ideal: id } }] : [];
    const expected = [...preferred, processing, { echoCancellation: true }, true];
    for (let i = 1; i < expected.length; i++) getUserMedia.mockRejectedValueOnce(invalid);
    const audio = new CallAudioEngine();
    await audio.startMic(id);
    expect(getUserMedia.mock.calls).toEqual(expected.map(audio => [{ audio }]));
    expect(contexts[0].createMediaStreamSource).toHaveBeenCalledOnce();
    audio.dispose();
  });

  it('retries bare audio once after 250 ms and stops a late stream after disposal', async () => {
    const { getUserMedia } = audioBrowser();
    const mic = makeFakeStream('audio');
    let finish!: (stream: MediaStream) => void;
    getUserMedia.mockRejectedValueOnce(new TypeError()).mockRejectedValueOnce(new Error('INVALID CONSTRAINT'))
      .mockRejectedValueOnce(new DOMException('Busy', 'NotReadableError'))
      .mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    const audio = new CallAudioEngine();
    const start = audio.startMic();
    await vi.advanceTimersByTimeAsync(249);
    expect(getUserMedia).toHaveBeenCalledTimes(3);
    await vi.advanceTimersByTimeAsync(1);
    expect(getUserMedia.mock.calls.slice(2)).toEqual([[{ audio: true }], [{ audio: true }]]);
    audio.dispose();
    finish(mic.stream);
    await start;
    expect(mic.track.stop).toHaveBeenCalledOnce();
  });

  it('cancels the delayed bare retry when the mic or camera is stopped', async () => {
    const getUserMedia = vi.fn().mockRejectedValue(invalid);
    vi.stubGlobal('navigator', { mediaDevices: { getUserMedia } });
    const audio = new CallAudioEngine();
    const capture = new CallMediaCapture();
    const mic = audio.startMic();
    const camera = expect(capture.startCamera()).rejects.toBe(invalid);
    await vi.advanceTimersByTimeAsync(200);
    audio.stopMic();
    capture.stopCamera();
    await vi.advanceTimersByTimeAsync(500);
    await Promise.all([mic, camera]);
    expect(getUserMedia).toHaveBeenCalledTimes(7);
    audio.dispose();
    capture.dispose();
  });

  it('does not retry permission denials', async () => {
    const denied = new DOMException('Denied', 'NotAllowedError');
    const getUserMedia = vi.fn().mockRejectedValue(denied);
    vi.stubGlobal('navigator', { mediaDevices: { getUserMedia } });
    const { backend, socket, audio } = makeSessionRig();
    const ctrl = new CallSessionController({ backend, createAudio: () => audio, createSocket: () => socket, pingIntervalMs: 0 });
    await ctrl.start('conv_01');
    socket.onopen?.();
    expect(ctrl.snapshot).toMatchObject({ canRetryCamera: false, mediaNotice: expect.stringMatching(/permission was denied/) });
    expect(getUserMedia).toHaveBeenCalledOnce();
    await ctrl.end();
  });

  it('waits for the mic before opening video and releases both tracks once on pagehide', async () => {
    const { getUserMedia } = audioBrowser();
    vi.stubGlobal('document', undefined);
    const removeCall = vi.fn(async () => ({}));
    vi.stubGlobal('fetch', removeCall);
    const mic = makeFakeStream('audio');
    const camera = makeFakeStream('video');
    let finish!: (stream: MediaStream) => void;
    getUserMedia.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }))
      .mockResolvedValueOnce(camera.stream);
    const { backend, socket } = makeSessionRig();
    const ctrl = new CallSessionController({ backend, createSocket: () => socket, pingIntervalMs: 0 });
    const start = ctrl.start('conv_01');
    await vi.advanceTimersByTimeAsync(0);
    expect(getUserMedia.mock.calls).toEqual([[{ audio: processing }]]);
    finish(mic.stream);
    await start;
    expect(getUserMedia).toHaveBeenNthCalledWith(2, { video: { ...resolution, facingMode: { ideal: 'user' } } });
    expect(ctrl.snapshot).toMatchObject({ cameraOn: true, micReady: true });
    window.dispatchEvent(new Event('pagehide'));
    expect(socket.closed).toBe(true);
    window.dispatchEvent(new Event('beforeunload'));
    expect(removeCall).toHaveBeenCalledOnce();
    expect(mic.track.stop).toHaveBeenCalledOnce();
    expect(camera.track.stop).toHaveBeenCalledOnce();
  });

  it('skips the camera when pagehide interrupts microphone setup', async () => {
    const { getUserMedia } = audioBrowser();
    vi.stubGlobal('fetch', vi.fn());
    const { backend, socket } = makeSessionRig();
    const ctrl = new CallSessionController({ backend, createSocket: () => socket, pingIntervalMs: 0 });
    const mic = makeFakeStream('audio');
    let finish!: (stream: MediaStream) => void;
    getUserMedia.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    const start = ctrl.start('conv_01');
    await vi.advanceTimersByTimeAsync(0);
    window.dispatchEvent(new Event('pagehide'));
    finish(mic.stream);
    await start;
    expect(mic.track.stop).toHaveBeenCalledOnce();
    expect(getUserMedia).toHaveBeenCalledOnce();
  });

  it('continues to video after exhausting a saved mic and recovers from a transient camera abort', async () => {
    const { getUserMedia } = audioBrowser();
    vi.stubGlobal('document', undefined);
    const { backend, socket } = makeSessionRig();
    const view = await backend.getCall('conv_01', 'call_01');
    vi.mocked(backend.startCall).mockResolvedValueOnce({ ...view, preferred_mic_id: 'stale' });
    const ctrl = new CallSessionController({ backend, createSocket: () => socket, pingIntervalMs: 0 });
    for (let i = 0; i < 6; i++) getUserMedia.mockRejectedValueOnce(invalid);
    for (let i = 0; i < 3; i++) getUserMedia.mockRejectedValueOnce(new DOMException('Missing', 'NotFoundError'));
    getUserMedia.mockRejectedValueOnce(new DOMException('Busy', 'AbortError')).mockResolvedValueOnce(makeFakeStream('video').stream);
    const start = ctrl.start('conv_01');
    await vi.advanceTimersByTimeAsync(550);
    await start;
    expect(getUserMedia).toHaveBeenCalledTimes(11);
    expect(getUserMedia).toHaveBeenLastCalledWith({ video: true });
    expect(ctrl.snapshot).toMatchObject({
      micReady: false, micNotice: expect.stringMatching(/selected microphone settings/), cameraOn: true, mediaNotice: null,
    });
    await ctrl.end();
  });

  it.each(['OverconstrainedError', 'NotFoundError'])('diagnoses zero inputs on %s and recovers mic then camera on devicechange', async name => {
    const { getUserMedia } = audioBrowser();
    vi.stubGlobal('document', undefined);
    const devices: { kind: string; deviceId: string }[] = [];
    const enumerateDevices = vi.fn(async () => devices);
    const media = Object.assign(new EventTarget(), { getUserMedia, enumerateDevices });
    vi.stubGlobal('navigator', { mediaDevices: media });
    getUserMedia.mockRejectedValue(new DOMException('Unavailable', name));
    const { backend, socket } = makeSessionRig();
    const ctrl = new CallSessionController({ backend, createSocket: () => socket, pingIntervalMs: 0 });
    const start = ctrl.start('conv_01');
    await vi.advanceTimersByTimeAsync(600);
    await start;
    socket.onopen?.();
    const hint = 'If using iPhone Continuity Camera, keep your iPhone locked nearby or connected by USB, then tap Retry.';
    expect(ctrl.snapshot).toMatchObject({
      micNotice: `No microphone detected. ${hint}`, mediaNotice: `No camera detected. ${hint}`,
      micReady: false, cameraOn: false, canRetryCamera: true,
    });

    devices.push({ kind: 'audioinput', deviceId: 'mic' }, { kind: 'videoinput', deviceId: 'cam' });
    let finishMic!: (stream: MediaStream) => void;
    getUserMedia.mockClear().mockImplementationOnce(() => new Promise(resolve => { finishMic = resolve; }))
      .mockResolvedValueOnce(makeFakeStream('video').stream);
    media.dispatchEvent(new Event('devicechange'));
    media.dispatchEvent(new Event('devicechange'));
    await vi.advanceTimersByTimeAsync(0);
    expect(getUserMedia.mock.calls).toEqual([[{ audio: processing }]]);
    finishMic(makeFakeStream('audio').stream);
    await vi.advanceTimersByTimeAsync(0);
    expect(getUserMedia).toHaveBeenCalledTimes(2);
    expect(ctrl.snapshot).toMatchObject({
      mics: [{ deviceId: 'mic' }], cameras: [{ deviceId: 'cam' }],
      micNotice: null, mediaNotice: null, micReady: true, cameraOn: true, canRetryCamera: false,
    });
    await ctrl.end();
    enumerateDevices.mockClear();
    media.dispatchEvent(new Event('devicechange'));
    await vi.advanceTimersByTimeAsync(0);
    expect(enumerateDevices).not.toHaveBeenCalled();
  });

  it('retries bare video once after 300 ms, then offers Retry camera and clears the notice on recovery', async () => {
    const { TandemCallStage } = await import('../src/chat/call-stage');
    const { backend, socket, audio } = makeSessionRig();
    const getUserMedia = vi.fn().mockRejectedValue(invalid);
    vi.stubGlobal('navigator', { mediaDevices: { getUserMedia } });
    const ctrl = new CallSessionController({ backend, createAudio: () => audio, createSocket: () => socket, pingIntervalMs: 0 });
    const stage = new TandemCallStage();
    Object.assign(stage, { controller: ctrl });
    ctrl.subscribe(snap => Object.assign(stage, { snap }));
    const start = ctrl.start('conv_01');
    await vi.advanceTimersByTimeAsync(299);
    expect(getUserMedia).toHaveBeenCalledTimes(4);
    await vi.advanceTimersByTimeAsync(1);
    await start;
    socket.onopen?.();
    expect(getUserMedia.mock.calls.slice(3)).toEqual([[{ video: true }], [{ video: true }]]);
    expect(ctrl.snapshot.mediaNotice).toContain('selected camera settings');
    const template = stage.render() as TemplateResult;
    const banner = template.values.find(v => markup(v).includes('Dismiss notice')) as TemplateResult;
    const button = banner.values.find(v => markup(v).includes('Retry camera')) as TemplateResult;
    getUserMedia.mockResolvedValueOnce(makeFakeStream('video').stream);
    (binding(button, '@click') as () => void)();
    expect(ctrl.snapshot.mediaNotice).toBeNull();
    await vi.advanceTimersByTimeAsync(0);
    expect(ctrl.snapshot).toMatchObject({ cameraOn: true, mediaNotice: null });
    expect(markup(stage.render())).not.toContain('Retry camera');
    await ctrl.end();
  });
});

describe('Responsive call stage and camera framing', () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  // Exercise the real sampler across an orientation change on the same live track.
  it('draws the complete portrait and landscape frames at the same pixel budget', async () => {
    const video = { videoWidth: 720, videoHeight: 1280, readyState: 4, play: async () => {} };
    const drawImage = vi.fn();
    const canvas = {
      getContext: () => ({ drawImage }),
      toBlob: (cb: BlobCallback) => cb(new Blob(['frame'])),
    };
    vi.stubGlobal('document', { createElement: (tag: string) => tag === 'video' ? video : canvas });
    vi.stubGlobal('navigator', { mediaDevices: { getUserMedia: async () => makeFakeStream('video').stream } });
    const capture = new CallMediaCapture();
    await capture.startCamera();
    for (const [videoWidth, videoHeight, width, height] of [[720, 1280, 360, 640], [1280, 720, 640, 360]]) {
      Object.assign(video, { videoWidth, videoHeight });
      expect(fitDimensions(videoWidth, videoHeight, 640, 360)).toEqual({ width, height });
      expect(await capture.captureNow()).toMatchObject({ width, height });
      expect(drawImage).toHaveBeenLastCalledWith(video, 0, 0, width, height);
      expect(canvas).toMatchObject({ width, height });
    }
    capture.dispose();
  });

  async function stageRig() {
    const { TandemCallStage } = await import('../src/chat/call-stage');
    const rig = makeSessionRig();
    const stage = new TandemCallStage();
    const snap = { ...rig.ctrl.snapshot, phase: 'listening', cameraOn: true, canListen: true, micReady: true, audioIn: true };
    Object.assign(stage, { controller: rig.ctrl, snap });
    const render = () => stage.render() as TemplateResult;
    const more = () => render().values.find(v => markup(v).includes('cs-more')) as TemplateResult;
    const sheet = () => render().values.find(v => markup(v).includes('<dialog')) as TemplateResult;
    return { ...rig, stage, snap, render, more, sheet };
  }

  it('uses the actual lens, switches sides instead of cycling rear devices and never inherits a mirror by ID', async () => {
    const { backend, audio, socket, stage, render } = await stageRig();
    const label = 'Vorderseitige Ultra-Weitwinkel-Kamera';
    const cameras = ['front', 'rear', 'tele'].map(deviceId => ({ deviceId, kind: 'videoinput', label }));
    const settings = [
      { facingMode: 'user', deviceId: 'front' },
      { facingMode: 'environment', deviceId: 'rear' },
      { facingMode: 'user', deviceId: 'front' },
      { facingMode: 'environment', deviceId: 'tele' },
      { facingMode: 'user', deviceId: 'front' },
      { deviceId: 'rear' },
    ];
    const getUserMedia = vi.fn(async (_constraints: MediaStreamConstraints) => {
      const { track, stream } = makeFakeStream('video');
      const current = settings.shift()!;
      track.getSettings = () => current;
      return stream;
    });
    vi.stubGlobal('navigator', { mediaDevices: { getUserMedia, enumerateDevices: async () => cameras } });
    const ctrl = new CallSessionController({ backend, createAudio: () => audio, createSocket: () => socket, pingIntervalMs: 0 });
    const capture = ctrl.mediaCapture;
    Object.assign(stage, { controller: ctrl });
    ctrl.subscribe(snap => Object.assign(stage, { snap }));
    await ctrl.start('conv_01', { mode: 'video', video_enabled: true });
    socket.onopen?.();
    expect(markup(render())).toMatch(/cs-video is-camera is-mirror/);
    expect(markup(render())).toContain('Front camera ▾');
    expect(markup(render())).toContain('>' + label + '</option>');
    await ctrl.switchCamera('rear');
    expect(getUserMedia.mock.calls[1][0].video).toMatchObject({ deviceId: { exact: 'rear' } });
    expect(ctrl.snapshot.selectedCameraId).toBe('rear');
    expect(capture.facingMode).toBe('environment');
    expect(markup(render())).toContain('Back camera ▾');
    expect(markup(render())).not.toContain('is-mirror');
    for (const facingMode of ['user', 'environment', 'user']) {
      await ctrl.switchCamera();
      const request = getUserMedia.mock.calls.at(-1)![0].video;
      expect(request).toMatchObject({ facingMode: { exact: facingMode } });
      expect(request).not.toHaveProperty('deviceId');
      expect(capture.facingMode).toBe(facingMode);
    }
    await ctrl.switchCamera('rear');
    expect(capture.facingMode).toBeNull();
    expect(markup(render())).toContain('>Camera ▾');
    expect(markup(render())).not.toContain('is-mirror');
    await ctrl.end();
  });

  it('alternates preferences without assuming a browser honored them when settings are absent', async () => {
    const { track, stream } = makeFakeStream('video');
    Object.assign(track, { getSettings: undefined });
    const getUserMedia = vi.fn(async (_constraints: MediaStreamConstraints) => stream);
    vi.stubGlobal('navigator', { mediaDevices: { getUserMedia } });
    const capture = new CallMediaCapture();
    await capture.startCamera();
    await capture.flipCamera();
    await capture.flipCamera();
    expect(getUserMedia.mock.calls.map(([c]) => (c.video as MediaTrackConstraints).facingMode))
      .toEqual([{ ideal: 'user' }, { exact: 'environment' }, { exact: 'user' }]);
    expect(capture.facingMode).toBeNull();
    capture.dispose();
  });

  it('keeps screen framing independent of Fit and mirrors only a front-facing camera inset', async () => {
    const { stage, snap, capture, render, more, sheet } = await stageRig();
    const camera = makeFakeStream('video').stream;
    Object.assign(capture, { activeStream: camera });
    expect(markup(render())).not.toContain('is-fit');
    (binding(more(), '@click') as () => void)();
    const cameraControls = sheet().values.find(v => markup(v).includes('Fit preview')) as TemplateResult;
    (binding(cameraControls.values[0] as TemplateResult, '@click') as () => void)();
    expect(markup(render())).toContain('cs-video is-camera is-mirror is-fit');
    expect(markup(sheet())).toContain('Fill preview');
    Object.assign(capture, { pipStream: camera, activeStream: makeFakeStream('video').stream });
    Object.assign(stage, { snap: { ...snap, screenOn: true } });
    expect(markup(render())).toContain('class="cs-video is-screen"');
    expect(markup(render())).toContain('cs-pip is-mirror');
    Object.assign(capture, { facingMode: 'environment' });
    expect(markup(render())).not.toContain('is-mirror');
  });

  it('opens and dismisses the shared controls sheet and gates both Screen actions on capability', async () => {
    const { render, more, sheet } = await stageRig();
    vi.stubGlobal('navigator', { mediaDevices: {} });
    expect(sheet()).toBeUndefined();
    expect(binding(more(), 'aria-expanded')).toBe(false);
    (binding(more(), '@click') as () => void)();
    expect(binding(more(), 'aria-expanded')).toBe(true);
    for (const label of ['Thinking', 'Tools', 'VAD', 'PTT', 'Barge-in', 'Camera device', 'Fit preview', 'Transcript', 'Diagnostics', 'Minimize call']) {
      expect(markup(sheet())).toContain(label);
    }
    expect(markup(render())).not.toContain('>Screen<');
    vi.stubGlobal('navigator', { mediaDevices: { getDisplayMedia: vi.fn() } });
    expect(markup(sheet())).toContain('>Screen<');
    expect(markup(render()).split('<dialog')[0]).toContain('>Screen<');
    (binding(sheet(), '@close') as () => void)();
    expect(sheet()).toBeUndefined();
  });

  it('keeps controls in the compact grid, captions outside the scroll area and chrome scoped to an expanded call', () => {
    const css = readFileSync(new URL('../src/styles/chat.css', import.meta.url), 'utf8');
    const shell = readFileSync(new URL('../src/styles/shell.css', import.meta.url), 'utf8');
    const [compact, wide] = css.slice(css.indexOf('tandem-call-stage.cs-host {')).split('@container call (min-width: 800px)');
    expect(compact).toMatch(/\.cs-topbar-left \{[^}]*grid-template-columns: auto minmax\(0, 1fr\) auto/);
    expect(compact).not.toMatch(/\.cs-topbar[\w-]* \{[^}]*(flex-wrap: wrap|overflow: hidden)/);
    expect(compact).toMatch(/\.cs-stage \{[^}]*grid-template: minmax\(0, 1fr\) auto/);
    expect(compact).toMatch(/\.cs-stage-overlays \{[^}]*overflow-y: auto/);
    expect(compact).toMatch(/\.cs-cam-tools \{[^}]*grid-template-columns: minmax\(0, 1fr\) auto/);
    expect(compact).toMatch(/\.cs-cam-flip \{[^}]*height: 40px/);
    expect(compact).toMatch(/\.cs-video\.is-camera \{[^}]*object-fit: cover/);
    expect(compact).toMatch(/\.cs-video\.is-camera\.is-fit,[^{]*\.cs-video\.is-screen \{\s*object-fit: contain/);
    expect(compact).toMatch(/\.cs-dock \{\s*display: grid;\s*grid-template-columns:(?: minmax\([^)]+\)){5};/);
    expect(compact).toMatch(/\.cs-dock \.cs-ctl \{[^}]*height: 48px/);
    expect(compact).toMatch(/\.cs-wide,\s*\.cs-overlay-stack \{\s*display: none/);
    expect(wide).toMatch(/\.cs-wide,\s*\.cs-overlay-stack \{\s*display: flex/);
    expect(css).toMatch(/\.has-expanded-call tandem-call-stage\.cs-host\.is-open \{\s*position: fixed/);
    for (const edge of ['top', 'right', 'bottom', 'left']) expect(css).toContain('env(safe-area-inset-' + edge + ')');
    expect(shell).toMatch(/:has\(\.has-expanded-call\)[^{]*\.topbar[^{]*\.bottombar[^{]*\{\s*display: none/);
  });

  it('reserves one action between Camera and More, keeping End last across turn transitions', async () => {
    const { stage, snap, render } = await stageRig();
    const docks = ['listening', 'thinking', 'speaking'].map(phase => {
      Object.assign(stage, { snap: { ...snap, phase, turnBusy: phase === 'thinking', assistantAudioActive: phase === 'speaking' } });
      const dock = markup(render()).split('<footer class="cs-dock"')[1].split('</footer>')[0];
      expect(dock).toMatch(/>Mic<.*>Camera<.*cs-primary.*cs-more.*cs-btn-end.*End call<\/span>\s*<\/button>\s*$/s);
      const [before, action] = dock.split('<div class="cs-primary">');
      const [slot, after] = action.split('</div>');
      expect(slot.match(/<button/g)).toHaveLength(1);
      expect(slot).toContain(phase === 'listening' ? '>Talk<' : '>Interrupt<');
      return before + after;
    });
    expect(new Set(docks).size).toBe(1);
  });

  it('commits a manual Talk hold once and preserves hands-free mode on release', async () => {
    vi.stubGlobal('navigator', { mediaDevices: {} });
    const { ctrl, socket } = makeSessionRig();
    await ctrl.start('conv_01', { mode: 'audio', video_enabled: false });
    socket.onopen?.();
    ctrl.beginPtt();
    expect(ctrl.snapshot).toMatchObject({ pttActive: true, inputMode: 'vad' });
    ctrl.handleMicChunk(sineInt16(1600, 0.1));
    ctrl.endPtt();
    ctrl.endPtt();
    expect(ctrl.snapshot).toMatchObject({ pttActive: false, inputMode: 'vad' });
    expect(socket.sentBinary).toHaveLength(1);
    expect(socket.sentText.filter(m => (m as { type: string }).type === 'input.commit')).toHaveLength(1);
    await ctrl.end();
  });

  it('orders urgent overlays first and makes the full live reasoning available in the drawer', async () => {
    const { stage, render, snap } = await stageRig();
    const liveThinking = 'A long line of live reasoning. '.repeat(20);
    Object.assign(stage, { snap: {
      ...snap, turnBusy: true, liveThinking, pendingPermission: { id: 'tool', name: 'tool', risk: 'low', summary: 'Permission needed' },
      audioState: 'blocked', error: 'Action required', mediaNotice: 'Camera status',
    } });
    const overlay = markup(render()).split('cs-stage-overlays')[1].split('cs-captions-bar')[0];
    expect(overlay).toMatch(/Permission needed.*Action required.*Tap to enable audio.*Camera status.*cs-cam-tools.*cs-overlay-stack/s);
    expect(overlay).not.toContain(liveThinking);
    Object.assign(stage, { drawerOpen: true });
    expect(markup(render()).split('cs-drawer-body')[1]).toContain(liveThinking);
  });

  it('restores chat chrome on minimize and expands the same mounted session', async () => {
    const { backend, stage, render } = await stageRig();
    const { view, conv } = callView(backend);
    Object.assign(conv, { ui: {} });
    Object.assign(view, { callOpen: true, callStageReady: true, callConvId: conv.id, renderChat: () => view.renderCallStage() });
    const chat = () => markup((view as unknown as QseChat).render());
    expect(chat()).toContain('has-expanded-call');
    Object.assign(stage, { dispatchEvent: (e: CustomEvent) => {
      (binding(view.renderCallStage(), '@call-minimize') as (e: CustomEvent) => void)(e);
      stage.minimized = binding(view.renderCallStage(), '.minimized') as boolean;
    } });
    const clickAfter = (label: string) => {
      const t = render();
      const i = t.strings.findIndex(part => part.includes(label) && part.endsWith('@click='));
      expect(i).toBeGreaterThanOrEqual(0);
      (t.values[i] as () => void)();
    };
    clickAfter('Minimize call');
    expect(chat()).not.toContain('has-expanded-call');
    expect(chat()).toContain('cs-host is-minimized');
    expect(markup(render())).toContain('cs-mini');
    clickAfter('Expand live call');
    expect(chat()).toContain('has-expanded-call');
    expect(chat()).toContain('cs-host is-open');
    expect(view.callOpen).toBe(true);
  });
});

describe('Live voice and location settings', () => {
  mockMediaSupport();

  it('applies saved modes, delegates mic fallback to the engine and confirms each call', async () => {
    const { ctrl, socket, audio, capture, backend } = makeSessionRig();
    const view = await backend.getCall('conv_01', 'call_01');
    vi.mocked(backend.startCall).mockResolvedValueOnce({
      ...view, voice: 'saved', video_enabled: false, input_mode: 'ptt', interruption_mode: 'headphones',
      preferred_mic_id: 'gone', preferred_speaker_id: 'headset', location_mode: 'call',
      turn_pace: 'patient', duplex_sensitivity: 'responsive',
    });
    const geolocation = { getCurrentPosition: vi.fn() };
    vi.stubGlobal('navigator', { mediaDevices: {}, geolocation });
    vi.stubGlobal('confirm', vi.fn(() => false));
    audio.setOutput = vi.fn();
    vi.mocked(audio.startMic).mockRejectedValueOnce({ name: 'OverconstrainedError' });
    await ctrl.start('conv_01');
    expect(audio.startMic).toHaveBeenNthCalledWith(1, 'gone');
    expect(audio.startMic).toHaveBeenCalledOnce();
    expect(ctrl.snapshot.micNotice).toContain('selected microphone settings');
    expect(audio.setOutput).toHaveBeenCalledWith('headset');
    expect(capture.startCamera).not.toHaveBeenCalled();
    expect(ctrl.snapshot).toMatchObject({ inputMode: 'ptt', autoBargeIn: true, voice: 'saved' });
    socket.onopen?.();
    socket.emitServerJson({ ...view, type: 'session.ready', video_enabled: false });
    expect(ctrl.snapshot).toMatchObject({ turnPace: 'patient', duplexSensitivity: 'responsive' });
    expect(confirm).toHaveBeenCalledOnce();
    expect(geolocation.getCurrentPosition).not.toHaveBeenCalled();
    expect(socket.sentText.at(-1)).toEqual({ type: 'call.settings', location_mode: 'off' });
    await ctrl.end();
  });

  it('changes pace during a pause, offers sensitivity only in duplex and changes location in one tap', async () => {
    const { TandemCallStage } = await import('../src/chat/call-stage');
    const { ctrl, socket, backend } = makeSessionRig();
    expect(ctrl.snapshot.thinking).toBe(false);
    await ctrl.start('conv_01', { mode: 'audio' });
    socket.onopen?.();
    const stage = new TandemCallStage();
    const sheet = () => {
      Object.assign(stage, { controller: ctrl, snap: ctrl.snapshot, moreOpen: true });
      return (stage.render() as TemplateResult).values.find(v => markup(v).includes('<dialog')) as TemplateResult;
    };
    const change = (label: string, value: string) => {
      const field = sheet().values.find(v => markup(v).includes(label)) as TemplateResult;
      (binding(field, '@change') as (e: unknown) => void)({ target: { value } });
    };
    expect(markup(sheet())).not.toContain('Duplex sensitivity');
    expect(markup(sheet())).toContain('Location: Off');
    const locations = sheet().values.find(v => Array.isArray(v) && markup(v).includes('Ask each time')) as TemplateResult[];
    (binding(locations[1], '@click') as () => void)();
    expect(markup(sheet())).toContain('Location: Ask');
    expect(socket.sentText.at(-1)).toEqual({ type: 'call.settings', location_mode: 'ask' });

    socket.emitServerJson({ type: 'call.config', turn_pace: 'patient' });
    expect(ctrl.snapshot.turnPace).toBe('patient');
    ctrl.handleMicChunk(sineInt16(6400, 0.2));
    ctrl.handleMicChunk(silenceInt16(27200)); // 1.7 s
    expect(ctrl.snapshot.vadFinishing).toBe(true);
    ctrl.handleMicChunk(sineInt16(1600, 0.2));
    ctrl.handleMicChunk(silenceInt16(11200)); // 0.7 s
    change('Turn-end pace', 'fast');
    expect(socket.sentText.at(-1)).toEqual({ type: 'call.config', turn_pace: 'fast' });
    expect(ctrl.snapshot).toMatchObject({ vadFinishing: true, turnPace: 'fast', turnBusy: false });
    ctrl.handleMicChunk(silenceInt16(1600));
    expect(socket.sentText.at(-1)).toMatchObject({ type: 'input.commit' });
    socket.emitServerJson({ type: 'turn.ignored', reason: 'silence' });

    const view = await backend.getCall('conv_01', 'call_01');
    socket.emitServerJson({ ...view, type: 'session.ready', call_mode: 'full_duplex', duplex_sensitivity: 'patient' });
    expect(ctrl.snapshot.duplexSensitivity).toBe('patient');
    change('Duplex sensitivity', 'responsive');
    expect(ctrl.snapshot.duplexSensitivity).toBe('responsive');
    expect(socket.sentText.at(-1)).toEqual({ type: 'call.config', duplex_sensitivity: 'responsive' });
    await ctrl.end();
  });

  it('selects a preset through the live sheet and sends only the next voice setting', async () => {
    const { TandemCallStage } = await import('../src/chat/call-stage');
    const { ctrl, socket } = makeSessionRig();
    await ctrl.start('conv_01', { mode: 'audio' });
    socket.onopen?.();
    socket.emitServerJson({
      type: 'session.ready', call_id: 'call_01', conversation_id: 'conv_01', model: 'omni',
      voice: 'a', voices: ['a', { id: 'b', name: 'Second preset' }], speech_streaming: true,
      thinking: true, tools_enabled: true, video_enabled: false, speak_tool_cues: true,
      tts_available: true, protocol_version: CALL_PROTOCOL_VERSION,
    });
    expect(ctrl.snapshot).toMatchObject({ voice: 'a', speechStreaming: true });
    const stage = new TandemCallStage();
    Object.assign(stage, { controller: ctrl, snap: ctrl.snapshot, moreOpen: true });
    const sheet = (stage.render() as TemplateResult).values.find(v => markup(v).includes('<dialog')) as TemplateResult;
    expect(markup(sheet)).toContain('Applies to next reply');
    expect(markup(sheet)).toContain('Second preset');
    (binding(sheet, '@change') as (e: unknown) => void)({ target: { value: 'b' } });
    expect(socket.sentText.at(-1)).toEqual({ type: 'call.settings', voice: 'b' });
    expect(ctrl.snapshot.voice).toBe('b');
    await ctrl.end();
  });

  it('ignores a late fix after revocation and asks again for each location request', async () => {
    const { ctrl, socket } = makeSessionRig();
    const getCurrentPosition = vi.fn();
    vi.stubGlobal('navigator', { geolocation: { getCurrentPosition } });
    vi.stubGlobal('confirm', vi.fn().mockReturnValueOnce(false).mockReturnValueOnce(true));
    await ctrl.start('conv_01', { mode: 'audio' });
    socket.onopen?.();
    ctrl.setLocation('call');
    expect(socket.sentText.at(-1)).toEqual({ type: 'call.settings', location_mode: 'call' });
    ctrl.setLocation('off');
    const point = { coords: { latitude: 1, longitude: 2, accuracy: 3 } };
    getCurrentPosition.mock.calls[0][0](point);
    await Promise.resolve();
    expect(socket.sentText.at(-1)).toEqual({ type: 'call.settings', location_mode: 'off' });
    ctrl.setLocation('ask');
    socket.emitServerJson({ type: 'location.request', id: 'x', mode: 'ask' });
    expect(socket.sentText.at(-1)).toMatchObject({ id: 'x', status: 'denied' });
    socket.emitServerJson({ type: 'location.request', id: 'y', mode: 'ask' });
    getCurrentPosition.mock.calls[1][0](point);
    await Promise.resolve();
    expect(socket.sentText.at(-1)).toMatchObject({ id: 'y', status: 'granted', location: { lat: 1, lon: 2 } });
    expect(ctrl.snapshot.locationStatus).toBe('granted');
    await ctrl.end();
    expect(ctrl.snapshot.locationStatus).toBe('');
  });
});
