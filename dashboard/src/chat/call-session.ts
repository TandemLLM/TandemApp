// Live interactive call session controller: orchestrates REST start/cancel/end, binary + JSON
// WebSocket framing, mic/camera/screen capture, VAD/PTT commit, instant (< 10 ms) barge-in with
// client-side epoch filtering, live thinking + tool execution chips, inline permission replies,
// and leak-free teardown.

import { DuplexUnitFramer, duplexUpdate, type CallMode } from './call-duplex';
import type { AecMetrics, AecMode } from './call-aec';
import { locate, locationConsent, type LocationMode } from './call-location';
import type { Voice } from './call-wire';
import type { CallAudioRuntime, CallAudioState } from './call-audio-runtime';
import { normalizeCompanionId, type CompanionId, type PlaybackProbe } from './companion-types';
import type { ChatBackend } from './backend';
import { CallAudioEngine, type CallAudioCallbacks, type CallAudioController, type MicState } from './call-audio';
import { CallMediaCapture, checkMediaSupport, diagnoseMediaError, type CallCaptureController, type CapturedFrame, type MediaDeviceOption } from './call-capture';
import { VoiceActivityDetector, type VadOptions } from './call-vad';
import {
  decodeServerBinary,
  encodeMicAudio,
  encodeVideoFrame,
  MIC_SAMPLE_RATE,
  parseServerJson,
  type CallAvailableTool,
  type CallAvailability,
  type CallWaiting,
  type CallClientMsg,
  type CallTask,
  type CallLiveState,
  type CallServerMsg,
  type CallServerTelemetry,
  type CallSessionView,
  type CallStartOptions,
  type CallToolSummary,
  type DuplexSensitivity,
  type TurnPace,
  type TurnSettings,
} from './call-wire';

export type CallPhase = 'idle' | 'connecting' | 'waiting' | 'cooldown' | CallLiveState;
export type CallInputMode = 'vad' | 'ptt';
const silenceEndMs = { fast: 800, balanced: 1250, patient: 1800 };

export interface CallSocket {
  readonly readyState: number;
  binaryType: string;
  onopen: ((ev?: unknown) => void) | null;
  onmessage: ((ev: { data: string | ArrayBuffer | Blob }) => void) | null;
  onerror: ((ev?: unknown) => void) | null;
  onclose: ((ev?: unknown) => void) | null;
  send(data: string | ArrayBuffer | ArrayBufferView): void;
  close(code?: number): void;
}

export interface CallLiveTool {
  callId: string;
  name: string;
  label: string;
  arguments: string;
  status: 'running' | 'asking' | 'done' | 'failed' | 'denied';
  summary?: string;
}

export interface CallPendingPermission {
  id: string;
  epoch: number;
  name: string;
  summary: string;
  risk: string;
}

export interface CallTranscriptTurn {
  id: string;
  role: 'user' | 'assistant';
  epoch: number;
  text: string;
  reasoning?: string;
  toolCalls?: CallToolSummary[];
  interrupted?: boolean;
  hasAudio?: boolean;
  framesAttached?: number;
  ttfaMs?: number | null;
  ttsRtf?: number | null;
  at: number;
}

export interface CallTelemetry {
  commitId?: string;
  turnId?: string;
  speechEndMs?: number;
  commitSentMs?: number;
  firstPcmScheduledMs?: number;
  playbackStartedMs?: number;
  playbackDrainedMs?: number;
  audibleTtfaMs?: number;
  outputUnderruns: number;
  server?: CallServerTelemetry;
}

export interface CallSnapshot {
  tasks: CallTask[];
  companionId: CompanionId;
  interruptSerial: number;
  voice: string;
  voices: (string | Voice)[];
  speechStreaming: boolean | null;
  locationMode: LocationMode;
  locationStatus: string;
  telemetry?: CallTelemetry;
  phase: CallPhase;
  availability: CallAvailability | null;
  vision: boolean;
  callId: string | null;
  conversationId: string | null;
  model: string;
  node: string | null;
  epoch: number;
  detail: string | null;
  error: string | null;
  mediaNotice: string | null;
  canRetryCamera: boolean;
  thinking: boolean;
  toolsEnabled: boolean;
  videoEnabled: boolean;
  speakToolCues: boolean;
  ttsAvailable: boolean;
  audioIn: boolean;
  callMode: CallMode;
  aecMode: AecMode;
  aec?: AecMetrics;
  pSpeak?: number;
  inputMode: CallInputMode;
  turnPace: TurnPace;
  duplexSensitivity: DuplexSensitivity;
  vadFinishing: boolean;
  /** Echo-safe default false (tap Interrupt on speakers); enable for hands-free voice barge-in on headphones. */
  autoBargeIn: boolean;
  pttActive: boolean;
  micMuted: boolean;
  micReady: boolean;
  micNotice: string | null;
  audioState: CallAudioState;
  speakerMuted: boolean;
  cameraOn: boolean;
  screenOn: boolean;
  cameras: MediaDeviceOption[];
  mics: MediaDeviceOption[];
  selectedCameraId: string | null;
  availableTools: CallAvailableTool[];
  activeTurnId: string | null;
  turnBusy: boolean;
  outputBusy: boolean;
  canListen: boolean;
  liveThinking: string;
  liveCaptions: string;
  duplexCaptionEpoch?: number;
  liveTools: CallLiveTool[];
  pendingPermission: CallPendingPermission | null;
  ttfaMs: number | null;
  ttsRtf: number | null;
  turnsCompleted: number;
  turnsFailed: number;
  turnsPartial: number;
  turnsInterrupted: number;
  framesSent: number;
  micSpeaking: boolean;
  assistantAudioActive: boolean;
  inputBars: number[];
  outputBars: number[];
  transcript: CallTranscriptTurn[];
  startedAtMs: number | null;
}

export interface CallSessionDeps {
  backend: ChatBackend;
  createSocket?: (url: string) => CallSocket;
  audioRuntime?: CallAudioRuntime;
  createAudio?: (cbs: CallAudioCallbacks) => CallAudioController;
  createCapture?: (opts: { onChange: () => void }) => CallCaptureController;
  vadOptions?: VadOptions;
  /** Interval between keepalive pings (ms). 0 disables timers (useful in tests). Default 20_000. */
  pingIntervalMs?: number;
  /** Interval between JPEG keyframes while video is active (ms). Default 1000. */
  videoSampleMs?: number;
  /** Post-playback echo-tail cooldown (ms) before re-arming mic VAD. Default 650. */
  echoTailMs?: number;
  /** Clock provider for deterministic tests. Default Date.now. */
  now?: () => number;
}

const WS_OPEN = 1;
const TTS_NOTICE = 'Speech is unavailable. Read the reply in the transcript.';
const PRE_ROLL_CHUNKS = 4; // 400 ms covers the 320 ms headphone barge-in detector.
const COMMIT_ACK_MS = 10_000;
const CAPTURE_BUDGET_MS = 250;
const DEFAULT_ECHO_TAIL_MS = 650; // Acoustic + hardware buffer tail after TTS ends on speakers

function emptyBars(): number[] {
  return new Array<number>(12).fill(0);
}

async function inputDiagnostic(err: unknown, what: 'camera' | 'microphone') {
  const name = (err as DOMException | null)?.name;
  if (name === 'OverconstrainedError' || name === 'NotFoundError') {
    // Safari can reject even bare constraints when Continuity Camera disappears.
    const kind = what === 'camera' ? 'videoinput' : 'audioinput';
    try {
      const devices = await navigator.mediaDevices.enumerateDevices();
      if (!devices.some(d => d.kind === kind)) {
        return {
          kind: 'device_not_found',
          message: `No ${what} detected. If using iPhone Continuity Camera, keep your iPhone locked nearby or connected by USB, then tap Retry.`,
        };
      }
    } catch { /* Enumeration unavailable. Keep the original capture diagnostic. */ }
  }
  return diagnoseMediaError(err, what);
}

async function cameraWarning(err: unknown) {
  const diagnostic = checkMediaSupport() ?? await inputDiagnostic(err, 'camera');
  return {
    mediaNotice: diagnostic.message,
    canRetryCamera: !['permission_denied', 'unsupported', 'insecure_context'].includes(diagnostic.kind),
  };
}

function initialSnapshot(): CallSnapshot {
  return {
    phase: 'idle',
    tasks: [],
    companionId: 'shiba',
    interruptSerial: 0,
    voice: 'default', voices: [], speechStreaming: null,
    locationMode: 'off', locationStatus: '',
    availability: null,
    vision: true,
    callId: null,
    conversationId: null,
    model: '',
    node: null,
    epoch: 0,
    detail: null,
    error: null,
    mediaNotice: null,
    canRetryCamera: false,
    thinking: false,
    toolsEnabled: true,
    videoEnabled: true,
    speakToolCues: true,
    ttsAvailable: true,
    audioIn: true,
    callMode: 'turn_based', aecMode: 'auto', pSpeak: undefined,
    inputMode: 'vad',
    turnPace: 'balanced', duplexSensitivity: 'balanced', vadFinishing: false,
    autoBargeIn: false,
    pttActive: false,
    micMuted: false,
    micReady: false,
    micNotice: null,
    audioState: 'inactive',
    speakerMuted: false,
    cameraOn: false,
    screenOn: false,
    cameras: [],
    mics: [],
    selectedCameraId: null,
    availableTools: [],
    activeTurnId: null,
    turnBusy: false,
    outputBusy: false,
    canListen: false,
    liveThinking: '',
    liveCaptions: '',
    liveTools: [],
    pendingPermission: null,
    ttfaMs: null,
    ttsRtf: null,
    turnsCompleted: 0,
    turnsFailed: 0,
    turnsPartial: 0,
    turnsInterrupted: 0,
    framesSent: 0,
    micSpeaking: false,
    assistantAudioActive: false,
    inputBars: emptyBars(),
    outputBars: emptyBars(),
    transcript: [],
    startedAtMs: null,
  };
}

export class CallSessionController {
  private readonly backend: ChatBackend;
  private readonly createSocket: (url: string) => CallSocket;
  private audio: CallAudioController;
  private readonly createAudio: () => CallAudioController;
  private micState: MicState | null = null;
  private startingMic = false;
  private mediaWork = Promise.resolve();
  private preferredMic?: string;
  private approximate = false;
  private locationGeneration = 0;
  private locationTimer?: ReturnType<typeof setTimeout>;
  private initialLocation: LocationMode = 'off';
  private readonly capture: CallCaptureController;
  private readonly vad: VoiceActivityDetector;
  private readonly defaultSilenceMs: number;
  private readonly pingIntervalMs: number;
  private readonly videoSampleMs: number;
  private readonly echoTailMs: number;
  private readonly nowFn: () => number;

  private snap: CallSnapshot = initialSnapshot();
  private listeners = new Set<(snap: CallSnapshot) => void>();
  private ws: CallSocket | null = null;
  private pingTimer: ReturnType<typeof setInterval> | null = null;
  private ended = false;
  private endRestSent = false;
  private minValidEpoch = 0;
  private micSeq = 0;
  private videoSeq = 0;
  private videoGen = 0;
  private switchingCamera = false;
  private preRoll: Int16Array[] = [];
  private vadSentChunks = 0;
  private pttSentChunks = 0;
  private pendingUserText: string | null = null;
  private pendingModel: string | null = null;
  private activeCommitId: string | null = null;
  private pendingCommit: { id: string; generation: number } | null = null;
  private ttsState: 'idle' | 'starting' | 'streaming' = 'idle';
  private duplex?: DuplexUnitFramer;
  private commitGeneration = 0;
  private cancelCapture: (() => void) | null = null;
  private ackTimer: ReturnType<typeof setTimeout> | null = null;
  private cooldownTimer: ReturnType<typeof setTimeout> | null = null;
  private lastOutputRms = 0;
  private playbackCooldownUntilMs = 0;
  private recordedAssistantTurns = new Set<string>();
  private unloadBound = false;
  private admissionTimer: ReturnType<typeof setTimeout> | null = null;
  private admissionGeneration = 0;
  private admissionOptions: CallStartOptions = {};
  private pollCount = 0;

  private get acceptsInput(): boolean {
    const sessionReady = !this.ended && !!this.snap.callId && this.ws?.readyState === WS_OPEN;
    const modelReady = this.pendingModel === null && this.snap.phase !== 'error' && this.snap.phase !== 'waiting'
      && this.snap.phase !== 'connecting' && this.snap.availability?.ready !== false;
    return sessionReady && modelReady;
  }

  private get micAvailable(): boolean {
    return this.acceptsInput && this.snap.audioIn && this.snap.micReady && !this.snap.micMuted;
  }

  private get echoTailActive(): boolean {
    return this.playbackCooldownUntilMs > this.nowFn();
  }

  private resetCooldown(): void {
    if (this.cooldownTimer !== null) clearTimeout(this.cooldownTimer);
    this.cooldownTimer = null;
    this.playbackCooldownUntilMs = 0;
  }

  private invalidateCommit(): void {
    this.commitGeneration++;
    this.cancelCapture?.();
    this.cancelCapture = null;
    if (this.ackTimer !== null) clearTimeout(this.ackTimer);
    this.ackTimer = null;
    this.pendingCommit = null;
    this.pendingUserText = null;
  }

  constructor(deps: CallSessionDeps) {
    this.backend = deps.backend;
    this.pingIntervalMs = deps.pingIntervalMs ?? 20_000;
    this.videoSampleMs = deps.videoSampleMs ?? 1000;
    this.echoTailMs = deps.echoTailMs ?? DEFAULT_ECHO_TAIL_MS;
    this.nowFn = deps.now ?? (() => Date.now());
    this.createSocket =
      deps.createSocket ??
      ((url: string) => {
        const sock = new WebSocket(url);
        sock.binaryType = 'arraybuffer';
        return sock as unknown as CallSocket;
      });

    this.defaultSilenceMs = deps.vadOptions?.silenceEndMs ?? silenceEndMs.balanced;
    this.vad = new VoiceActivityDetector({
      ...deps.vadOptions,
      onSpeechStart: () => {
        this.handleVadSpeechStart();
        deps.vadOptions?.onSpeechStart?.();
      },
      onSpeechEnd: (dur) => {
        this.handleVadSpeechEnd(dur);
        deps.vadOptions?.onSpeechEnd?.(dur);
      },
      onBargeIn: () => {
        this.handleVadBargeIn();
        deps.vadOptions?.onBargeIn?.();
      },
      onLevel: (_rms, bars) => {
        this.patch({ inputBars: bars, micSpeaking: this.vad.speaking });
        deps.vadOptions?.onLevel?.(_rms, bars);
      },
    });

    const callbacks: CallAudioCallbacks = {
      onAudioState: (audioState) => {
        if (this.ended) return;
        this.patch({ audioState });
      },
      onMicChange: (state) => {
        if (this.ended) return;
        this.micState = state;
        this.patch({ micNotice: state === 'ended' ? 'Microphone disconnected.' : state === 'muted' ? 'Microphone interrupted.' : null });
      },
      onMicChunk: (pcm16) => this.handleMicChunk(pcm16),
      onBurstScheduled: (missedEnd) => {
        const t = this.snap.telemetry;
        if (!t?.turnId) return;
        // Confirm starvation only on a subsequent burst. A final drain can precede tts.end.
        const gap = this.ttsState !== 'idle' && (missedEnd || t.playbackDrainedMs != null);
        this.patch({ telemetry: { ...t, playbackDrainedMs: undefined,
          firstPcmScheduledMs: t.firstPcmScheduledMs ?? this.nowFn(),
          outputUnderruns: t.outputUnderruns + Number(gap) } });
      },
      onPlaybackStart: (lag) => {
        const t = this.snap.telemetry;
        if (t?.firstPcmScheduledMs == null || t.playbackStartedMs != null) return;
        const start = Math.max(t.firstPcmScheduledMs, Math.round(this.nowFn() - lag));
        this.patch({ telemetry: { ...t, playbackStartedMs: start,
          audibleTtfaMs: t.commitSentMs == null ? undefined : start - t.commitSentMs } });
      },
      onPlaybackDrain: (lag) => {
        const t = this.snap.telemetry;
        if (t?.firstPcmScheduledMs != null) {
          this.patch({ telemetry: { ...t, playbackDrainedMs: Math.round(this.nowFn() - lag) } });
        }
      },
      onOutputLevel: (rms, bars) => {
        this.lastOutputRms = rms;
        this.patch({ outputBars: bars });
      },
      onPlaybackChange: (playing) => {
        if (this.snap.tasks.length) this.sendJson({ type: 'call.playback', active: playing });
        if (playing) this.resetCooldown();
        if (!playing && this.snap.assistantAudioActive) {
          this.lastOutputRms = 0;
          if (!this.ended && this.echoTailMs > 0) {
            const tail = this.snap.autoBargeIn ? Math.min(300, this.echoTailMs) : this.echoTailMs;
            this.playbackCooldownUntilMs = this.nowFn() + tail;
            this.cooldownTimer = setTimeout(() => {
              this.cooldownTimer = null;
              this.patch({});
            }, tail);
          }
          if (!this.snap.autoBargeIn) {
            this.vad.reset();
            this.preRoll = [];
            this.vadSentChunks = 0;
          }
        }
        this.patch({ assistantAudioActive: playing });
      },
    };
    this.createAudio = () => deps.createAudio?.(callbacks) ?? new CallAudioEngine(callbacks);
    this.audio = deps.audioRuntime && deps.audioRuntime.state !== 'disposed'
      ? new CallAudioEngine(callbacks, deps.audioRuntime) : this.createAudio();

    const captureFactory = deps.createCapture ?? ((opts) => new CallMediaCapture(opts));
    this.capture = captureFactory({
      onChange: () => this.handleCaptureChange(),
    });
  }

  get snapshot(): CallSnapshot {
    return this.snap;
  }

  get playbackProbe(): PlaybackProbe | null {
    return this.audio.readPlaybackProbe?.() ?? null;
  }

  setCompanionActive(active: boolean): void {
    this.audio.setCompanionActive?.(active && this.snap.companionId !== 'off');
  }

  // Admission seeds the selection. Later session.ready replies concern media settings only.
  setCompanion(id: CompanionId): void {
    if (id === this.snap.companionId) return;
    if (id === 'off') this.setCompanionActive(false);
    this.patch({ companionId: id });
  }

  get mediaCapture(): CallCaptureController {
    return this.capture;
  }

  subscribe(fn: (snap: CallSnapshot) => void): () => void {
    this.listeners.add(fn);
    return () => this.listeners.delete(fn);
  }

  private emit(): void {
    for (const fn of this.listeners) fn(this.snap);
  }

  private patch(p: Partial<CallSnapshot>): void {
    if (p.phase === 'error') {
      this.vad.reset();
      this.preRoll = [];
      this.vadSentChunks = this.pttSentChunks = 0;
      this.invalidateCommit();
      p = { ...p, micSpeaking: false, pttActive: false, inputBars: emptyBars() };
    }
    this.snap = { ...this.snap, ...p };
    const s = this.snap;
    // Audio, screen sharing and camera warnings share the same banner.
    if ('mediaNotice' in p) s.canRetryCamera = p.canRetryCamera ?? false;
    // A failed output source need not stop a healthy mic on the same context.
    const micReady = this.micState === 'ready' && this.audio.contextRunning !== false && !this.ended;
    if (s.micReady && !micReady && !this.ended) {
      this.clearPartialAudio();
      s.micSpeaking = s.pttActive = false;
      s.inputBars = emptyBars();
    }
    s.micReady = micReady;
    s.vadFinishing = this.vad.finishing;
    if (s.activeTurnId === null) this.activeCommitId = null;
    s.turnBusy = this.pendingCommit !== null || s.activeTurnId !== null ||
      (!!this.duplex && (s.phase === 'thinking' || s.phase === 'speaking' || s.phase === 'tool_running'));
    s.outputBusy = s.assistantAudioActive || this.echoTailActive;
    s.canListen = this.micAvailable && (!!this.duplex || (!s.turnBusy && !s.outputBusy));
    s.aec = this.audio.aec?.metrics;
    // Once the server releases a turn, only local audio can decide when listening resumes.
    if (!this.duplex && this.acceptsInput && !s.turnBusy) {
      s.phase = s.assistantAudioActive ? 'speaking' : s.outputBusy ? 'cooldown' : 'listening';
    }
    this.emit();
  }

  // ---- Lifecycle ------------------------------------------------------------------------------

  async start(conversationId: string, opts: CallStartOptions = {}): Promise<CallSessionView | null> {
    if (this.snap.phase !== 'idle' && this.snap.phase !== 'ended' && this.snap.phase !== 'error') {
      await this.end();
    }
    if (this.audio.audioState === 'disposed') this.audio = this.createAudio();
    // The view already activated its runtime on the original tap. Direct starts
    // and reconnects still have an opportunity to unlock on their own click.
    if (!this.audio.audioState || this.audio.audioState === 'inactive') this.audio.unlockPlayback?.();
    this.ended = false;
    this.admissionGeneration++;
    this.pollCount = 0;
    this.endRestSent = false;
    this.pendingModel = null;
    this.minValidEpoch = 0;
    this.micSeq = 0;
    this.videoSeq = 0;
    this.preRoll = [];
    this.vadSentChunks = 0;
    this.pttSentChunks = 0;
    this.invalidateCommit();
    this.lastOutputRms = 0;
    this.resetCooldown();
    this.recordedAssistantTurns.clear();
    this.ttsState = 'idle';
    this.vad.reset();
    this.vad.setSilenceEndMs(this.defaultSilenceMs);

    const wantVideo = opts.video_enabled ?? opts.mode !== 'audio';
    this.patch({
      ...initialSnapshot(),
      telemetry: undefined,
      audioState: this.audio.audioState ?? 'inactive',
      phase: 'connecting',
      conversationId,
      model: opts.model ?? '',
      thinking: opts.thinking ?? false,
      ...this.turnSettings(opts),
      toolsEnabled: opts.tools_enabled ?? true,
      videoEnabled: wantVideo,
      speakToolCues: opts.speak_tool_cues ?? true,
    });
    this.admissionOptions = {
      ...opts,
      mode: opts.mode ?? (wantVideo ? 'video' : 'audio'),
      replace: opts.replace ?? true,
    };
    return this.admit(this.admissionGeneration);
  }

  private failAdmission(error: string): void {
    this.audio.dispose();
    this.patch({ phase: 'error', audioState: 'disposed', error });
  }

  private waitForModel(a: CallAvailability): void {
    const failed = a.state === 'failed' || a.state === 'unavailable';
    if (failed) {
      this.patch({ availability: a });
      this.failAdmission(a.state === 'failed' ? 'The model failed to start. Please retry.' : 'The call model is unavailable. Please retry.');
      return;
    }
    this.patch({ availability: a, phase: 'waiting', error: null });
    if (a.state === 'standby' || this.ended) return;
    const generation = this.admissionGeneration;
    const seconds = Math.max(1, Math.min(15, a.retry_after_s || 2 ** Math.min(this.pollCount, 4)));
    this.pollCount++;
    this.admissionTimer = setTimeout(() => {
      this.admissionTimer = null;
      void this.admit(generation);
    }, seconds * 1000);
  }

  async wake(): Promise<void> {
    const a = this.snap.availability;
    if (this.ended || a?.state !== 'standby' || !a.can_wake || !a.node_id || !this.backend.wakeCallNode) return;
    const generation = this.admissionGeneration;
    const waking = { ...a, state: 'waking' as const, can_wake: false, retry_after_s: 3 };
    this.patch({ availability: waking });
    try {
      await this.backend.wakeCallNode(a.node_id);
      if (generation === this.admissionGeneration) this.waitForModel(waking);
    } catch {
      if (generation === this.admissionGeneration) {
        this.patch({ availability: null });
        this.failAdmission('Could not wake the workstation. Check your access and retry.');
      }
    }
  }

  private async admit(generation: number): Promise<CallSessionView | null> {
    const conversationId = this.snap.conversationId;
    if (!conversationId || generation !== this.admissionGeneration || this.ended) return null;
    // POST is itself the admission check. A waiting response owns no server session.
    let view: CallSessionView | CallWaiting;
    try {
      view = await this.backend.startCall(conversationId, this.admissionOptions);
    } catch {
      if (generation === this.admissionGeneration) {
        this.failAdmission('Could not reach the call service. Please retry.');
      }
      return null;
    }
    if (this.ended || generation !== this.admissionGeneration) {
      if ('call_id' in view) void this.backend.endCall(conversationId, view.call_id).catch(() => undefined);
      return null;
    }
    if (!('call_id' in view) || (view.availability && (view.availability.state !== 'ready' || view.availability.ready !== true))) {
      if ('call_id' in view) void this.backend.endCall(conversationId, view.call_id).catch(() => undefined);
      const model = this.admissionOptions.model || view.model;
      this.admissionOptions.model = model;
      this.patch({ model });
      if (view.availability) this.waitForModel(view.availability);
      else this.failAdmission('Could not confirm model readiness. Please retry.');
      return null;
    }

    this.preferredMic = view.preferred_mic_id || undefined;
    this.audio.setOutput?.(view.preferred_speaker_id || '');
    this.approximate = !!view.approximate;
    this.initialLocation = view.location_mode ?? 'off';
    this.minValidEpoch = view.epoch ?? 0;
    this.patch({
      phase: 'connecting',
      availability: view.availability ?? null,
      vision: view.modalities?.vision !== false,
      startedAtMs: Date.now(),
      callId: view.call_id,
      conversationId: view.conversation_id,
      model: view.model,
      voice: view.voice || 'default', voices: view.voices ?? [],
      companionId: normalizeCompanionId(view.companion_id, 'shiba'),
      speechStreaming: view.speech_streaming ?? null,
      callMode: view.call_mode ?? 'turn_based', aecMode: view.aec_mode ?? 'auto',
      inputMode: view.input_mode ?? 'vad',
      ...this.turnSettings(view),
      autoBargeIn: view.interruption_mode === 'headphones',
      locationMode: view.location_mode === 'ask' ? 'ask' : 'off',
      node: view.node ?? null,
      epoch: view.epoch ?? 0,
      thinking: view.thinking ?? this.snap.thinking,
      toolsEnabled: view.tools_enabled,
      videoEnabled: view.video_enabled,
      speakToolCues: view.speak_tool_cues,
      ttsAvailable: view.tts_available,
      audioIn: view.audio_in,
      availableTools: view.available_tools ?? [],
    });

    this.bindUnload();
    try {
      this.connectSocket(view);
    } catch {
      await this.end();
      this.patch({ phase: 'error', error: 'Could not connect to the call. Please retry.' });
      return null;
    }

    // Best-effort media initialization: failures show an actionable banner without blocking text-in + audio-out
    this.mediaWork = this.initLocalMedia(view.video_enabled && this.snap.vision);
    await this.mediaWork;
    return view;
  }

  private async initLocalMedia(wantVideo: boolean): Promise<void> {
    if (this.ended) return;
    const support = checkMediaSupport(false);
    if (support) {
      this.patch({ mediaNotice: support.message, micReady: false });
      return;
    }
    // Both tracks may share one Continuity Camera session. Open them in sequence.
    navigator.mediaDevices.addEventListener?.('devicechange', this.onDeviceChange);
    const generation = this.admissionGeneration;
    if (this.snap.audioIn) await this.startMicrophone();
    if (this.ended || generation !== this.admissionGeneration) return;
    if (wantVideo && this.snap.videoEnabled && !this.capture.cameraStream) await this.startCamera();
    if (this.ended || generation !== this.admissionGeneration) return;
    const devices = await this.capture.listDevices().catch(() => ({ cameras: [], mics: [] }));
    if (!this.ended && generation === this.admissionGeneration) {
      this.patch({
        cameras: devices.cameras,
        mics: devices.mics,
        selectedCameraId: this.capture.cameraDeviceId,
        cameraOn: Boolean(this.capture.cameraStream),
        screenOn: Boolean(this.capture.screenStream),
      });
    }
  }

  private onDeviceChange = () => {
    // Serialize bursts of device notifications behind initial acquisition.
    const generation = this.admissionGeneration;
    const active = () => !this.ended && generation === this.admissionGeneration;
    this.mediaWork = this.mediaWork.then(async () => {
      if (!active()) return;
      const devices = await this.capture.listDevices().catch(() => null);
      if (!devices || !active()) return;
      this.patch(devices);
      if (devices.mics.length && this.snap.audioIn && this.snap.micNotice) {
        await this.startMicrophone();
      }
      const s = this.snap;
      if (active() && devices.cameras.length && s.videoEnabled && s.vision && !s.cameraOn &&
          s.mediaNotice && s.canRetryCamera && !this.switchingCamera) {
        await this.startCamera();
      }
    });
  };

  private async startCamera(): Promise<void> {
    const generation = this.videoGen;
    try {
      await this.capture.startCamera();
      if (!this.ended && generation === this.videoGen && (this.capture.activeStream || this.capture.cameraStream)) {
        this.capture.startSampling((f) => this.sendVideoFrame(f), this.videoSampleMs);
        if (this.capture.cameraStream && this.snap.canRetryCamera) this.patch({ mediaNotice: null, cameraOn: true });
      }
    } catch (err) {
      const warning = await cameraWarning(err);
      if (!this.ended && generation === this.videoGen) this.patch(warning);
    }
  }

  private async startMicrophone(): Promise<void> {
    if (this.startingMic || this.ended) return;
    this.startingMic = true;
    const audio = this.audio;
    this.micState = null;
    this.patch({ micNotice: null });
    try {
      await audio.startMic(this.preferredMic);
      if (this.ended || audio !== this.audio) return;
      this.micState ??= 'ready';
      this.patch({});
    } catch (err) {
      const diagnostic = await inputDiagnostic(err, 'microphone');
      if (this.ended || audio !== this.audio) return;
      this.micState = 'ended';
      this.patch({ micNotice: diagnostic.message });
    } finally {
      if (audio === this.audio) this.startingMic = false;
    }
  }

  enableAudio(): void {
    if (this.ended) return;
    this.audio.unlockPlayback?.();
    if (this.snap.audioIn && this.snap.micNotice) void this.startMicrophone();
  }

  private connectSocket(view: CallSessionView): void {
    const sock = this.backend.openCallSocket
      ? this.backend.openCallSocket(view.conversation_id, view.call_id, view.ws_path)
      : this.createSocket(this.backend.callWsUrl(view.ws_path));
    sock.binaryType = 'arraybuffer';
    this.ws = sock;

    sock.onopen = () => {
      if (this.ws !== sock || this.ended) return;
      if (this.snap.phase === 'connecting' && this.snap.callMode !== 'full_duplex') {
        this.patch({ phase: 'listening', error: null });
      }
      if (this.pingIntervalMs > 0) {
        this.stopPing();
        this.pingTimer = setInterval(() => {
          this.sendJson({ type: 'ping', t: Date.now() });
        }, this.pingIntervalMs);
      }
    };

    sock.onmessage = (ev) => {
      if (this.ws !== sock || this.ended) return;
      const data = ev.data;
      if (typeof data === 'string') {
        const msg = parseServerJson(data);
        if (msg) this.handleServerMessage(msg);
        return;
      }
      if (data instanceof ArrayBuffer) {
        this.handleServerBinary(data);
        return;
      }
      if (typeof Blob !== 'undefined' && data instanceof Blob) {
        void data.arrayBuffer().then((buf) => {
          if (this.ws === sock && !this.ended) this.handleServerBinary(buf);
        });
      }
    };

    sock.onerror = () => {
      if (this.ws !== sock && this.ws !== null) return;
      this.ended = true;
      this.disposeMediaAndSocket();
      this.patch({
        phase: 'error',
        error: 'Call connection encountered a network error.',
        ...this.terminalMediaPatch(),
      });
    };

    sock.onclose = () => {
      if (this.ws !== sock && this.ws !== null) return;
      this.ended = true;
      this.disposeMediaAndSocket();
      this.patch({
        phase: 'ended',
        detail: this.snap.detail ?? 'disconnected',
        ...this.terminalMediaPatch(),
      });
    };
  }

  private bindUnload(): void {
    if (this.unloadBound || typeof window === 'undefined') return;
    this.unloadBound = true;
    window.addEventListener('beforeunload', this.onBeforeUnload);
    window.addEventListener('pagehide', this.onBeforeUnload);
  }

  private unbindUnload(): void {
    if (!this.unloadBound || typeof window === 'undefined') return;
    this.unloadBound = false;
    window.removeEventListener('beforeunload', this.onBeforeUnload);
    window.removeEventListener('pagehide', this.onBeforeUnload);
  }

  private onBeforeUnload = (): void => {
    if (this.ended) return;
    const cid = this.snap.conversationId;
    const callId = this.snap.callId;
    this.ended = true;
    this.disposeMediaAndSocket();
    if (cid && callId && this.backend.kind === 'remote') {
      try {
        void fetch(`/v1/chat-app/conversations/${encodeURIComponent(cid)}/calls/${encodeURIComponent(callId)}`, {
          method: 'DELETE',
          credentials: 'same-origin',
          keepalive: true,
        });
      } catch {
        /* best effort */
      }
    }
  };

  private stopPing(): void {
    if (this.pingTimer) {
      clearInterval(this.pingTimer);
      this.pingTimer = null;
    }
  }

  private terminalMediaPatch(): Partial<CallSnapshot> {
    return {
      activeTurnId: null,
      locationMode: 'off', locationStatus: '',
      cameraOn: false,
      screenOn: false,
      micReady: false,
      micNotice: null,
      audioState: 'disposed',
      micSpeaking: false,
      pttActive: false,
      assistantAudioActive: false,
      pendingPermission: null,
      inputBars: emptyBars(),
      outputBars: emptyBars(),
    };
  }

  /** Idempotent terminal cleanup of mic, camera/screen, timers, VAD buffers, and WebSocket. */
  private disposeMediaAndSocket(): void {
    if (typeof navigator !== 'undefined') navigator.mediaDevices?.removeEventListener?.('devicechange', this.onDeviceChange);
    this.duplex = undefined;
    this.locationGeneration++;
    clearTimeout(this.locationTimer);
    this.admissionGeneration++;
    if (this.admissionTimer !== null) clearTimeout(this.admissionTimer);
    this.admissionTimer = null;
    this.videoGen += 1;
    this.switchingCamera = false;
    this.unbindUnload();
    this.stopPing();
    this.micState = null;
    this.startingMic = false;
    this.capture.dispose();
    this.audio.dispose();
    this.vad.reset();
    this.preRoll = [];
    this.vadSentChunks = 0;
    this.pttSentChunks = 0;
    this.invalidateCommit();
    this.lastOutputRms = 0;
    this.resetCooldown();

    const ws = this.ws;
    this.ws = null;
    if (ws) {
      ws.onopen = null;
      ws.onmessage = null;
      ws.onerror = null;
      ws.onclose = null;
      try {
        ws.close(1000);
      } catch {
        /* ignore */
      }
    }
  }

  cancelTask(task_id: string): void {
    this.sendJson({ type: 'task.cancel', task_id });
  }

  async end(keepTasks = false): Promise<void> {
    this.ended = true;
    const cid = this.snap.conversationId;
    const callId = this.snap.callId;

    // Stop capture immediately. For keep, let DELETE detach the workers before WS close.
    const held = keepTasks ? this.ws : null;
    if (held) {
      this.ws = null;
      held.onmessage = held.onclose = held.onerror = held.onopen = null;
    }
    this.disposeMediaAndSocket();

    this.patch({
      phase: 'ended',
      detail: this.snap.detail ?? 'ended',
      ...this.terminalMediaPatch(),
    });

    if (cid && callId && !this.endRestSent) {
      this.endRestSent = true;
      try {
        if (keepTasks) await this.backend.endCall(cid, callId, true);
        else await this.backend.endCall(cid, callId);
      } catch {
        /* best effort teardown */
      }
    }
    held?.close(1000);
  }

  // ---- Wire send helpers ----------------------------------------------------------------------

  private sendJson(msg: CallClientMsg): boolean {
    if (msg.type === 'media.clear' && msg.video) this.duplex?.setVideo();
    if (!this.ws || this.ws.readyState !== WS_OPEN) return false;
    try {
      this.ws.send(JSON.stringify(msg));
      return true;
    } catch {
      return false;
    }
  }

  private sendMicChunk(pcm16: Int16Array): boolean {
    if (!this.ws || this.ws.readyState !== WS_OPEN) return false;
    try {
      this.micSeq = (this.micSeq + 1) >>> 0;
      this.ws.send(encodeMicAudio(this.micSeq, pcm16));
      return true;
    } catch {
      return false;
    }
  }

  private sendVideoFrame(frame: CapturedFrame): boolean {
    if (!this.acceptsInput || !this.snap.vision || !this.snap.videoEnabled || !this.ws || this.ws.readyState !== WS_OPEN) return false;
    try {
      if (this.duplex) {
        this.duplex.setVideo(frame.jpeg);
        return true;
      }
      this.videoSeq = (this.videoSeq + 1) >>> 0;
      this.ws.send(encodeVideoFrame(this.videoSeq, frame.width, frame.height, frame.jpeg));
      this.patch({ framesSent: this.snap.framesSent + 1 });
      return true;
    } catch {
      return false;
    }
  }

  // ---- Server message & binary handlers -------------------------------------------------------

  private handleServerBinary(buf: ArrayBuffer): void {
    let frame;
    try {
      frame = decodeServerBinary(buf);
    } catch {
      return;
    }
    // Instant barge-in epoch filter: drop stale audio frames immediately before playback
    if (frame.epoch < this.minValidEpoch) return;
    if (this.duplex) this.advanceEpoch(frame.epoch);
    if (frame.epoch > this.snap.epoch) {
      this.patch({ epoch: frame.epoch, ...(this.duplex && { liveThinking: '' }) });
    }
    // The local queue can drain between chunks of a single TTS utterance.
    const continuation = this.ttsState === 'streaming';
    if (this.duplex || this.ttsState === 'starting') this.ttsState = 'streaming';
    this.audio.enqueuePcm(frame.pcm, frame.sampleRate, continuation);
  }

  /** Advance client epoch filter and immediately flush playback when server advances epoch. */
  private advanceEpoch(epoch: number): void {
    if (epoch > this.minValidEpoch) {
      this.minValidEpoch = epoch;
      this.ttsState = 'idle';
      this.audio.flush();
    }
  }

  private handleServerMessage(msg: CallServerMsg): void {
    switch (msg.type) {
      case 'call.config':
        this.patch(this.turnSettings(msg));
        return;
      case 'call.tasks':
        this.patch({ tasks: msg.tasks });
        return;
      case 'task.update':
      case 'task.done': {
        const tasks = [...this.snap.tasks];
        const i = tasks.findIndex(t => t.task_id === msg.task.task_id);
        if (i < 0) tasks.push(msg.task);
        else if (!tasks[i].finished) tasks[i] = msg.task;
        const completed = tasks.filter(t => t.finished);
        this.patch({ tasks: completed.length > 8 ? tasks.filter(t => t !== completed[0]) : tasks });
        return;
      }
      case 'turn.transcript':
        this.patch({ transcript: this.snap.transcript.map(t => t.id === msg.user_message_id
          ? { ...t, text: msg.text, at: msg.speech_ts } : t) });
        return;
      case 'location.request':
        void this.shareLocation(msg.id);
        return;
      case 'duplex.state':
      case 'duplex.unit_done':
      case 'duplex.text.delta':
      case 'duplex.thinking.delta':
      case 'duplex.context_limit':
      case 'duplex.error': {
        if (!this.duplex) return;
        const patch = duplexUpdate(msg, this.snap);
        if (patch.epoch != null) {
          if (patch.epoch < this.minValidEpoch) return;
          this.advanceEpoch(patch.epoch);
        }
        // Duplex has no tts.start/end. Timing-only acknowledgements preserve the utterance.
        if ('state' in msg && msg.state && msg.state !== 'speaking') this.ttsState = 'idle';
        if (msg.type === 'duplex.context_limit') this.sendJson({ type: 'duplex.reset' });
        this.patch(patch);
        return;
      }
      case 'session.ready':
        // Settings replies for the previous model can still be in flight.
        if (this.pendingModel !== null && msg.model !== this.pendingModel) return;
        this.pendingModel = null;
        const mode = msg.call_mode ?? 'turn_based';
        if (msg.restart_duplex || !!this.duplex !== (mode === 'full_duplex')) {
          this.ttsState = 'idle';
          this.audio.flush();
          this.vad.reset();
          this.preRoll = [];
          this.vadSentChunks = this.pttSentChunks = 0;
          this.invalidateCommit();
          this.minValidEpoch = msg.epoch ?? 0;
          this.duplex = mode === 'full_duplex' ? new DuplexUnitFramer(unit => {
            if (this.ws?.readyState !== WS_OPEN) return;
            this.ws.send(unit);
            if (unit.length > 32017) this.patch({ framesSent: this.snap.framesSent + 1 });
          }) : undefined;
          this.patch({ epoch: this.minValidEpoch, phase: 'listening', activeTurnId: null, pSpeak: undefined,
            pttActive: false, pendingPermission: null, detail: null,
            liveThinking: '', liveCaptions: '', duplexCaptionEpoch: undefined, liveTools: [] });
        }
        if (!msg.video_enabled) this.duplex?.setVideo();
        this.audio.aec?.configure(msg.aec_mode ?? this.snap.aecMode, !!this.duplex || !this.snap.autoBargeIn);
        this.patch({
          callMode: mode, aecMode: msg.aec_mode ?? this.snap.aecMode,
          ...this.turnSettings(msg),
          ...(msg.mode_notice ? { mediaNotice: msg.mode_notice } : {}),
          callId: msg.call_id,
          conversationId: msg.conversation_id,
          model: msg.model,
          voice: msg.voice || this.snap.voice,
          voices: msg.voices ?? this.snap.voices,
          speechStreaming: msg.speech_streaming ?? null,
          audioIn: msg.modalities?.audio_in ?? this.snap.audioIn,
          vision: msg.modalities?.vision ?? this.snap.vision,
          node: msg.node ?? null,
          thinking: msg.thinking ?? this.snap.thinking,
          toolsEnabled: msg.tools_enabled,
          videoEnabled: msg.video_enabled,
          speakToolCues: msg.speak_tool_cues,
          ttsAvailable: msg.tts_available,
          availableTools: msg.available_tools ?? this.snap.availableTools,
          phase: this.snap.phase === 'connecting' ? 'listening' : this.snap.phase,
        });
        if (this.initialLocation === 'call') {
          this.initialLocation = 'off';
          this.setLocation(confirm(locationConsent + ' Allow for this call?') ? 'call' : 'off');
        }
        return;

      case 'state':
        if (msg.state === 'ended') {
          this.ended = true;
          this.disposeMediaAndSocket();
          this.patch({
            phase: 'ended',
            detail: msg.detail ?? null,
            epoch: Math.max(this.snap.epoch, msg.epoch),
            ...this.terminalMediaPatch(),
          });
          return;
        }
        if (msg.epoch < this.minValidEpoch) return;
        this.advanceEpoch(msg.epoch);
        if (msg.state === 'listening' && (this.snap.turnBusy || !this.acceptsInput)) {
          this.patch({ epoch: Math.max(this.snap.epoch, msg.epoch) });
          return;
        }
        this.patch({
          phase: msg.state,
          epoch: Math.max(this.snap.epoch, msg.epoch),
          detail: msg.state === 'error' ? null : msg.detail ?? null,
          ...(msg.state === 'listening' ? { pendingPermission: null, error: null } : {}),
        });
        return;

      case 'turn.ignored': {
        if (!this.acceptsInput || (msg.epoch != null && msg.epoch < this.minValidEpoch)) return;
        const id = this.pendingCommit?.id ?? this.activeCommitId;
        if (!id || (msg.commit_id != null && msg.commit_id !== id)) return;
        this.invalidateCommit();
        if (msg.epoch != null) this.advanceEpoch(msg.epoch);
        this.patch({ phase: 'listening', detail: null, activeTurnId: null, pendingPermission: null,
          epoch: Math.max(this.snap.epoch, msg.epoch ?? 0), telemetry: undefined });
        return;
      }

      case 'turn.start': {
        if (!this.acceptsInput || msg.epoch < this.minValidEpoch) return;
        if (msg.commit_id !== undefined && msg.commit_id !== this.pendingCommit?.id) return;
        if (this.snap.activeTurnId !== null || this.recordedAssistantTurns.has(msg.turn_id)) return;
        this.advanceEpoch(msg.epoch);
        this.ttsState = 'idle';
        const typed = this.pendingUserText;
        const telemetry = this.pendingCommit ? this.snap.telemetry : undefined;
        this.activeCommitId = this.pendingCommit?.id ?? null;
        this.invalidateCommit();
        const userLabel =
          typed ||
          (msg.has_audio && msg.frames_attached > 0
            ? '[Video + Voice turn]'
            : msg.has_audio
              ? '[Voice turn]'
              : '[Video turn]');
        const userTurn: CallTranscriptTurn = {
          id: msg.user_message_id || `${msg.turn_id}:user`,
          role: 'user',
          epoch: msg.epoch,
          text: userLabel,
          hasAudio: msg.has_audio,
          framesAttached: msg.frames_attached,
          at: Date.now(),
        };
        this.patch({
          epoch: msg.epoch,
          activeTurnId: msg.turn_id,
          ...(this.snap.mediaNotice === TTS_NOTICE ? { mediaNotice: null } : {}),
          telemetry: { outputUnderruns: 0, ...telemetry, turnId: msg.turn_id },
          phase: 'thinking',
          detail: null,
          liveThinking: '',
          liveCaptions: '',
          liveTools: [],
          pendingPermission: null,
          error: null,
          transcript: [...this.snap.transcript, userTurn],
        });
        return;
      }

      case 'thinking.delta':
        if (msg.epoch < this.minValidEpoch) return;
        this.patch({
          liveThinking: this.snap.liveThinking + msg.text,
          phase: this.snap.phase === 'listening' ? 'thinking' : this.snap.phase,
        });
        return;

      case 'tool.call': {
        if (msg.epoch < this.minValidEpoch) return;
        const existing = this.snap.liveTools.find((t) => t.callId === msg.call_id);
        const tool: CallLiveTool = {
          callId: msg.call_id,
          name: msg.name,
          label: msg.label || msg.name,
          arguments: msg.arguments,
          status: 'running',
        };
        const liveTools = existing
          ? this.snap.liveTools.map((t) => (t.callId === msg.call_id ? { ...t, ...tool } : t))
          : [...this.snap.liveTools, tool];
        this.patch({ liveTools: this.duplex ? liveTools.slice(-6) : liveTools, phase: 'tool_running', detail: tool.label });
        return;
      }

      case 'permission.request': {
        if (msg.epoch < this.minValidEpoch) return;
        const liveTools = this.snap.liveTools.map((t) => (t.callId === msg.id ? { ...t, status: 'asking' as const } : t));
        this.patch({
          liveTools,
          pendingPermission: {
            id: msg.id,
            epoch: msg.epoch,
            name: msg.name,
            summary: msg.summary,
            risk: msg.risk ?? 'exec',
          },
        });
        return;
      }

      case 'tool.result': {
        if (msg.epoch < this.minValidEpoch) return;
        const status: CallLiveTool['status'] =
          msg.status === 'done' ? 'done' : msg.status === 'denied' ? 'denied' : 'failed';
        const liveTools = this.snap.liveTools.map((t) =>
          t.callId === msg.call_id ? { ...t, status, summary: msg.summary } : t,
        );
        const pendingPermission =
          this.snap.pendingPermission?.id === msg.call_id ? null : this.snap.pendingPermission;
        this.patch({ liveTools, pendingPermission });
        return;
      }

      case 'assistant.delta': {
        if (msg.epoch < this.minValidEpoch) return;
        const toolBusy = this.snap.liveTools.some((t) => t.status === 'running' || t.status === 'asking');
        const nextPhase =
          this.snap.phase === 'listening' || this.snap.phase === 'thinking' || (this.snap.phase === 'tool_running' && !toolBusy)
            ? 'speaking'
            : this.snap.phase;
        this.patch({ liveCaptions: this.snap.liveCaptions + msg.text, phase: nextPhase });
        return;
      }

      case 'tts.start': {
        if (msg.epoch < this.minValidEpoch) return;
        this.advanceEpoch(msg.epoch);
        this.ttsState = 'starting';
        const toolBusy = this.snap.liveTools.some((t) => t.status === 'running' || t.status === 'asking');
        this.patch({
          epoch: Math.max(this.snap.epoch, msg.epoch),
          ...(!toolBusy ? { phase: 'speaking' as const } : {}),
        });
        return;
      }

      case 'tts.end':
        if (msg.epoch < this.minValidEpoch) return;
        this.ttsState = 'idle';
        this.patch({
          ttfaMs: msg.ttfa_ms ?? this.snap.ttfaMs,
          ttsRtf: msg.rtf ?? this.snap.ttsRtf,
        });
        return;

      case 'turn.done': {
        const turnKey = msg.turn_id || `ep_${msg.epoch}`;
        if (this.recordedAssistantTurns.has(turnKey)) return;
        this.recordedAssistantTurns.add(turnKey);
        const status = msg.status ?? (msg.interrupted ? 'interrupted' : msg.tts_error ? 'partial' : this.snap.error ? 'error' : 'completed');
        const counts = {
          turnsCompleted: this.snap.turnsCompleted + Number(status === 'completed'),
          turnsFailed: this.snap.turnsFailed + Number(status === 'error'),
          turnsInterrupted: this.snap.turnsInterrupted + Number(status === 'interrupted'),
          turnsPartial: this.snap.turnsPartial + Number(status === 'partial'),
        };
        const hasBody = Boolean(msg.text || msg.reasoning || (msg.tool_calls && msg.tool_calls.length));
        let transcript = this.snap.transcript;
        if (hasBody) {
          transcript = [
            ...transcript,
            {
              id: msg.assistant_message_id || `${turnKey}:assistant`,
              role: 'assistant',
              epoch: msg.epoch,
              text: msg.text,
              reasoning: msg.reasoning || undefined,
              toolCalls: msg.tool_calls?.length ? msg.tool_calls : undefined,
              interrupted: msg.interrupted,
              ttfaMs: msg.ttfa_ms,
              ttsRtf: msg.tts_rtf,
              at: Date.now(),
            },
          ];
        }
        // Native playback and phase are driven by duplex events, independently
        // of transcript delivery (including late interrupted turns).
        if (this.duplex) {
          this.patch({ transcript, ...counts });
          return;
        }
        // Late outcomes count once, but epochs alone cannot establish ownership.
        const ownsPending = msg.commit_id !== undefined && msg.commit_id === this.pendingCommit?.id;
        const t = this.snap.telemetry;
        if (t && (t.turnId ? t.turnId === msg.turn_id : t.commitId === msg.commit_id)) {
          this.ttsState = 'idle';
          this.patch({ telemetry: { ...t, server: msg.telemetry } });
        }
        if (msg.turn_id !== this.snap.activeTurnId && !ownsPending) {
          this.patch({ transcript, ...counts });
          return;
        }
        if (ownsPending) this.invalidateCommit();
        this.advanceEpoch(msg.epoch);
        this.patch({
          epoch: Math.max(this.snap.epoch, msg.epoch),
          detail: null,
          transcript,
          activeTurnId: null,
          pendingPermission: null,
          ttfaMs: msg.ttfa_ms ?? this.snap.ttfaMs,
          ttsRtf: msg.tts_rtf ?? this.snap.ttsRtf,
          ...counts,
        });
        return;
      }

      case 'turn.error': {
        if (msg.epoch < this.minValidEpoch) return;
        const ownsPending = msg.commit_id !== undefined && msg.commit_id === this.pendingCommit?.id;
        const ownsTurn = msg.turn_id !== undefined
          ? msg.turn_id === this.snap.activeTurnId
          : msg.commit_id !== undefined && msg.commit_id === this.activeCommitId;
        if ((msg.turn_id !== undefined || msg.commit_id !== undefined) && !ownsTurn && !ownsPending) return;
        if (msg.code === 'empty_input' || msg.code === 'turn_busy') {
          if (this.snap.activeTurnId !== null) return;
          this.invalidateCommit();
          this.patch({ epoch: Math.max(this.snap.epoch, msg.epoch), detail: msg.message });
          return;
        }
        this.advanceEpoch(msg.epoch);
        if (msg.code === 'tts_error' || msg.code === 'tts_invalid_audio') {
          this.patch({ epoch: msg.epoch, mediaNotice: TTS_NOTICE });
          return;
        }
        this.patch({
          phase: 'error', epoch: Math.max(this.snap.epoch, msg.epoch),
          // Legacy peers identify the turn only by its current epoch.
          ...(ownsTurn || msg.epoch === this.snap.epoch ? { activeTurnId: null, pendingPermission: null } : {}),
          model: msg.model || this.snap.model, availability: msg.availability ?? null,
          error: msg.code === 'connect_error' ? 'The call service is unavailable. Reconnect to try again.'
            : msg.code === 'model_loading' || msg.code === 'loading' ? 'The model is loading. Retry shortly.'
            : msg.code === 'tts_timeout' ? 'Speech timed out. The transcript is still available.'
            : 'Could not complete the turn. Please retry.',
        });
        return;
      }

      case 'pong':
        return;
    }
  }

  // ---- Audio / VAD / PTT / Barge-in -----------------------------------------------------------

  /** Feed an incoming 16 kHz PCM16 mic frame (also callable directly in unit tests). */
  handleMicChunk(pcm16: Int16Array): void {
    if (!this.micAvailable) return;
    if (this.duplex) {
      const speaking = this.snap.assistantAudioActive || this.snap.phase === 'speaking';
      const open = this.snap.inputMode !== 'ptt' || this.snap.pttActive;
      const frame = open ? pcm16 : new Int16Array(pcm16.length);
      const result = this.vad.process(frame, MIC_SAMPLE_RATE, { enabled: open, assistantSpeaking: speaking,
        allowBargeIn: open });
      if (speaking && !result.bargedIn && result.rms >= 0.022 && this.audio.aec?.metrics.doubleTalk) {
        this.interrupt({ keepVadSpeech: true });
      }
      this.duplex.push(frame);
      return;
    }
    if (this.snap.outputBusy && !this.snap.assistantAudioActive && !this.echoTailActive) this.patch({});
    if (this.snap.inputMode === 'ptt' || this.snap.pttActive) {
      // In PTT mode, compute live meter levels without auto-committing
      this.vad.process(pcm16, MIC_SAMPLE_RATE, { enabled: false, assistantSpeaking: false });
      if (this.snap.pttActive && this.snap.canListen) {
        if (this.sendMicChunk(pcm16)) this.pttSentChunks++;
      }
      return;
    }

    const { canListen, autoBargeIn } = this.snap;
    const allowBargeIn = !canListen && autoBargeIn && !this.echoTailActive;
    if (!canListen && !allowBargeIn) {
      this.preRoll = [];
    } else if (!this.vad.speaking) {
      this.preRoll.push(pcm16);
      if (this.preRoll.length > PRE_ROLL_CHUNKS) this.preRoll.shift();
    }
    const res = this.vad.process(pcm16, MIC_SAMPLE_RATE, {
      enabled: canListen,
      assistantSpeaking: !canListen,
      allowBargeIn,
      outputRms: this.lastOutputRms,
    });
    // The start/barge-in callback already sent the current chunk as part of pre-roll.
    if (canListen && res.speaking && !res.speechStarted && !res.bargedIn) {
      if (this.sendMicChunk(pcm16)) this.vadSentChunks++;
    }
  }

  private handleVadSpeechStart(): void {
    this.vadSentChunks = 0;
    for (const chunk of this.preRoll) {
      if (this.sendMicChunk(chunk)) this.vadSentChunks++;
    }
    this.preRoll = [];
    this.patch({ micSpeaking: true });
  }

  private handleVadBargeIn(): void {
    this.interrupt({ keepVadSpeech: true });
    this.vadSentChunks = 0;
    for (const chunk of this.preRoll) {
      if (this.sendMicChunk(chunk)) this.vadSentChunks++;
    }
    this.preRoll = [];
    this.patch({ micSpeaking: true });
  }

  private handleVadSpeechEnd(speechDurationMs: number): void {
    const hadAudio = this.vadSentChunks > 0;
    this.vadSentChunks = 0;
    this.patch({ micSpeaking: false });
    if (speechDurationMs < this.vad.minUtteranceMs) {
      if (hadAudio) this.sendJson({ type: 'media.clear', audio: true });
      return;
    }
    this.duplex?.endUtterance();
    if (hadAudio && !this.ended && this.snap.inputMode === 'vad') {
      void this.commitInput();
    }
  }

  /** Instant local + server barge-in: flushes playback (< 10 ms), bumps local epoch filter, sends turn.cancel. */
  interrupt(opts?: { keepVadSpeech?: boolean; newTurn?: boolean }): void {
    // Keep the legacy cancel frame for turns without a correlated local commit.
    const origin = this.activeCommitId || this.pendingCommit
      ? opts?.keepVadSpeech ? 'barge_in' : opts?.newTurn ? 'new_turn' : undefined
      : undefined;
    this.invalidateCommit();
    if (!this.acceptsInput) return;
    // flush() can synchronously publish a playback change. Include the reaction in that snapshot.
    this.snap = { ...this.snap, interruptSerial: this.snap.interruptSerial + 1 };
    this.audio.unlockPlayback?.();
    this.audio.flush();
    this.ttsState = 'idle';
    this.lastOutputRms = 0;
    if (opts?.keepVadSpeech) this.resetCooldown();
    if (!opts?.keepVadSpeech) {
      this.vad.reset();
      this.preRoll = [];
      this.vadSentChunks = 0;
    }
    const nextEpoch = Math.max(this.minValidEpoch, this.snap.epoch) + 1;
    this.minValidEpoch = nextEpoch;
    this.patch({
      epoch: nextEpoch,
      phase: 'listening',
      ...(this.duplex && { liveThinking: '' }),
      activeTurnId: null,
      detail: null,
      pendingPermission: null,
      assistantAudioActive: false,
      micSpeaking: opts?.keepVadSpeech ? this.snap.micSpeaking : false,
      outputBars: emptyBars(),
    });
    if (this.duplex) {
      this.duplex.interrupt();
      this.sendJson({ type: 'duplex.interrupt', reason: opts?.keepVadSpeech ? 'barge_in' : 'user_interrupt' });
      return;
    }
    this.sendJson({ type: 'media.clear', audio: true });
    const sent = this.sendJson({ type: 'turn.cancel', origin });
    if (!sent && this.snap.conversationId && this.snap.callId) {
      void this.backend.cancelCall(this.snap.conversationId, this.snap.callId).catch(() => undefined);
    }
  }

  /** Commit buffered audio/video and/or explicit text to start a turn. */
  async commitInput(text?: string): Promise<boolean> {
    if (!this.acceptsInput) return false;
    const trimmed = text?.trim() ?? '';
    if (this.duplex) return !!trimmed && this.sendJson({ type: 'duplex.text_inject', text: trimmed });
    const speechEndMs = trimmed ? undefined : this.nowFn();
    if (trimmed) {
      this.audio.unlockPlayback?.();
      if (this.snap.turnBusy || this.snap.assistantAudioActive) this.interrupt({ newTurn: true });
      this.pendingUserText = trimmed;
    } else if (!this.snap.canListen) {
      return false;
    }
    const generation = ++this.commitGeneration;
    const id = `${this.snap.callId}-${generation}`;
    this.pendingCommit = { id, generation };
    this.patch({ phase: 'thinking', detail: null });

    // Samples already stream into the server's frame ring. On timeout, commit with
    // its latest valid frame instead of re-uploading a stale or cleared image.
    if (this.snap.videoEnabled && this.capture.activeStream) {
      const vGen = this.videoGen;
      let timer: ReturnType<typeof setTimeout> | undefined;
      let frame: CapturedFrame | null = null;
      try {
        frame = await Promise.race([
          this.capture.captureNow(),
          new Promise<null>((resolve) => {
            this.cancelCapture = () => resolve(null);
            timer = setTimeout(this.cancelCapture, CAPTURE_BUDGET_MS);
          }),
        ]);
      } catch {
        // Encoding is best-effort.
      } finally {
        clearTimeout(timer);
      }
      if (generation !== this.commitGeneration) return false;
      this.cancelCapture = null;
      if (frame && vGen === this.videoGen) this.sendVideoFrame(frame);
    }
    if (generation !== this.commitGeneration) return false;
    const commitSentMs = this.nowFn();
    this.ackTimer = setTimeout(() => {
      if (this.pendingCommit?.generation !== generation) return;
      this.invalidateCommit();
      this.sendJson({ type: 'media.clear', audio: true });
      this.patch({ detail: 'No acknowledgement received. Check the transcript before retrying.' });
    }, COMMIT_ACK_MS);
    if (!this.acceptsInput || !this.sendJson({
      type: 'input.commit',
      commit_id: id,
      ...(trimmed ? { text: trimmed } : {}),
      include_video: this.snap.videoEnabled,
      thinking: this.snap.thinking,
      tools: this.snap.toolsEnabled,
    })) {
      this.invalidateCommit();
      this.sendJson({ type: 'media.clear', audio: true });
      this.patch({ detail: 'Could not send this turn.' });
      return false;
    }
    this.patch({ telemetry: { commitId: id, speechEndMs, commitSentMs, outputUnderruns: 0 } });
    return true;
  }

  async sendText(text: string): Promise<boolean> {
    return !!text.trim() && this.commitInput(text);
  }

  // ---- Controls & settings --------------------------------------------------------------------

  private sendVideoCleared(disableVideo: boolean): void {
    if (disableVideo) {
      this.sendJson({ type: 'call.settings', video_enabled: false, clear_video: true });
    }
    this.sendJson({ type: 'media.clear', video: true });
  }

  private handleCaptureChange(): void {
    const cameraOn = Boolean(this.capture.cameraStream);
    const screenOn = Boolean(this.capture.screenStream);
    const hasVideo = cameraOn || screenOn;
    const hadVideo = this.snap.cameraOn || this.snap.screenOn;
    const stoppedAllVideo = hadVideo && !hasVideo;
    const stoppedOneSource = (this.snap.screenOn && !screenOn) || (this.snap.cameraOn && !cameraOn);
    if (stoppedAllVideo || stoppedOneSource) {
      this.videoGen += 1;
    }

    this.patch({
      cameraOn,
      screenOn,
      selectedCameraId: this.capture.cameraDeviceId,
      ...(stoppedAllVideo && !this.switchingCamera ? { videoEnabled: false } : {}),
      ...(stoppedOneSource && hasVideo ? { videoEnabled: true } : {}),
    });

    if (this.ended) return;
    if (stoppedAllVideo) {
      this.capture.stopSampling();
      if (this.switchingCamera) {
        this.sendJson({ type: 'media.clear', video: true });
      } else {
        this.sendVideoCleared(true);
      }
    } else if (stoppedOneSource) {
      this.sendJson({ type: 'media.clear', video: true });
      if (hasVideo) {
        this.sendJson({ type: 'call.settings', video_enabled: true });
      }
    }
  }

  setAutoBargeIn(enabled: boolean): void {
    if (this.snap.autoBargeIn === enabled) return;
    this.clearPartialAudio();
    this.audio.aec?.configure(this.snap.aecMode, !!this.duplex || !enabled);
    this.patch({ autoBargeIn: enabled, pttActive: false, micSpeaking: false });
  }

  private turnSettings({ turn_pace, duplex_sensitivity }: TurnSettings): Partial<CallSnapshot> {
    if (turn_pace) this.vad.setSilenceEndMs(silenceEndMs[turn_pace]);
    return {
      ...(turn_pace && { turnPace: turn_pace }),
      ...(duplex_sensitivity && { duplexSensitivity: duplex_sensitivity }),
    };
  }

  setTurnPace(turn_pace: TurnPace): void {
    this.patch(this.turnSettings({ turn_pace }));
    this.sendJson({ type: 'call.config', turn_pace });
  }

  setDuplexSensitivity(duplex_sensitivity: DuplexSensitivity): void {
    this.patch({ duplexSensitivity: duplex_sensitivity });
    this.sendJson({ type: 'call.config', duplex_sensitivity });
  }

  setInputMode(mode: CallInputMode): void {
    if (this.snap.inputMode === mode) return;
    this.clearPartialAudio();
    this.patch({ inputMode: mode, pttActive: false, micSpeaking: false });
  }

  private clearPartialAudio(): void {
    this.duplex?.clearAudio();
    // Audio waiting for a JPEG has not yet been consumed by input.commit.
    if (this.cancelCapture && !this.pendingUserText) this.invalidateCommit();
    this.vad.reset();
    this.preRoll = [];
    this.vadSentChunks = 0;
    this.pttSentChunks = 0;
    this.sendJson({ type: 'media.clear', audio: true });
  }

  /** A deliberate Talk hold can take one turn without changing the selected input mode. */
  beginPtt(): void {
    if (!this.acceptsInput || !this.snap.audioIn || !this.snap.micReady || this.snap.pttActive) return;
    if (this.snap.inputMode === 'vad') {
      this.vad.reset();
      this.preRoll = [];
    }
    this.audio.unlockPlayback?.();
    if (this.snap.micMuted) this.setMicMuted(false);
    if (this.snap.turnBusy || this.snap.assistantAudioActive) this.interrupt({ newTurn: true });
    this.resetCooldown(); // Holding PTT is an explicit request to speak immediately.
    // Keep any speech already uploaded by VAD as part of this same turn.
    this.pttSentChunks = this.vadSentChunks;
    this.vadSentChunks = 0;
    this.patch({ pttActive: true, micSpeaking: true });
  }

  endPtt(): void {
    if (!this.snap.pttActive) return;
    this.duplex?.endUtterance();
    const hadAudio = this.pttSentChunks > 0;
    this.pttSentChunks = 0;
    this.patch({ pttActive: false, micSpeaking: false });
    if (hadAudio && !this.ended) {
      void this.commitInput();
    }
  }

  setMicMuted(muted: boolean): void {
    if (!muted) this.enableAudio();
    this.audio.setMicMuted(muted);
    if (muted) {
      this.clearPartialAudio();
    }
    this.patch({
      micMuted: muted,
      micSpeaking: muted ? false : this.snap.micSpeaking,
      inputBars: muted ? emptyBars() : this.snap.inputBars,
    });
  }

  setSpeakerMuted(muted: boolean): void {
    if (!muted) this.audio.unlockPlayback?.();
    this.audio.setSpeakerMuted(muted);
    this.patch({ speakerMuted: muted });
  }

  async retryCamera(): Promise<void> {
    if (!this.acceptsInput || !this.snap.vision || this.snap.cameraOn) return;
    this.patch({ mediaNotice: null });
    await this.toggleCamera(true);
  }

  async toggleCamera(on?: boolean): Promise<void> {
    if (!this.acceptsInput || !this.snap.vision) return;
    const want = on ?? !this.snap.cameraOn;
    if (!want) {
      this.videoGen += 1;
      const wasActive = this.snap.cameraOn || this.snap.videoEnabled;
      this.capture.stopCamera();
      const hasVideo = Boolean(this.capture.activeStream || this.capture.screenStream);
      if (!hasVideo) {
        this.capture.stopSampling();
        if (this.snap.cameraOn || this.snap.videoEnabled) {
          this.patch({ cameraOn: false, videoEnabled: false });
          if (wasActive) this.sendVideoCleared(true);
        }
      } else if (this.snap.cameraOn || !this.snap.videoEnabled) {
        this.patch({ cameraOn: false, videoEnabled: true });
        this.sendJson({ type: 'media.clear', video: true });
        this.sendJson({ type: 'call.settings', video_enabled: true });
      }
      return;
    }
    const generation = this.videoGen;
    try {
      await this.capture.startCamera();
      if (this.ended || generation !== this.videoGen || !this.capture.cameraStream) return;
      this.capture.startSampling((f) => this.sendVideoFrame(f), this.videoSampleMs);
      const devices = await this.capture.listDevices().catch(() => ({ cameras: this.snap.cameras, mics: this.snap.mics }));
      if (this.ended || generation !== this.videoGen || !this.capture.cameraStream) return;
      this.patch({
        cameraOn: true,
        videoEnabled: true,
        cameras: devices.cameras,
        mics: devices.mics,
        selectedCameraId: this.capture.cameraDeviceId,
        mediaNotice: null,
      });
      this.updateSettings({ video_enabled: true });
    } catch (err) {
      const warning = await cameraWarning(err);
      if (this.ended || generation !== this.videoGen) return;
      this.patch({ ...warning, cameraOn: false });
    }
  }

  async switchCamera(deviceId?: string): Promise<void> {
    if (!this.acceptsInput || !this.snap.vision) return;
    this.switchingCamera = true;
    this.videoGen += 1;
    this.capture.disableVideo?.();
    this.sendJson({ type: 'media.clear', video: true });
    try {
      if (deviceId) await this.capture.startCamera({ deviceId });
      else await this.capture.flipCamera();
      this.switchingCamera = false;
      if (this.ended) return;
      const hasVideo = Boolean(this.capture.activeStream || this.capture.cameraStream || this.capture.screenStream);
      if (hasVideo) {
        this.capture.startSampling((f) => this.sendVideoFrame(f), this.videoSampleMs);
        this.patch({
          cameraOn: Boolean(this.capture.cameraStream),
          screenOn: Boolean(this.capture.screenStream),
          selectedCameraId: this.capture.cameraDeviceId,
          videoEnabled: true,
          mediaNotice: null,
        });
        this.sendJson({ type: 'media.clear', video: true });
        this.updateSettings({ video_enabled: true });
      } else {
        this.capture.stopSampling();
        this.patch({
          cameraOn: false,
          screenOn: false,
          selectedCameraId: null,
          videoEnabled: false,
        });
        this.sendVideoCleared(true);
      }
    } catch (err) {
      const warning = await cameraWarning(err);
      this.switchingCamera = false;
      if (this.ended) return;
      const hasVideo = Boolean(this.capture.activeStream || this.capture.cameraStream || this.capture.screenStream);
      this.patch({
        cameraOn: Boolean(this.capture.cameraStream),
        screenOn: Boolean(this.capture.screenStream),
        selectedCameraId: this.capture.cameraDeviceId,
        videoEnabled: hasVideo,
        ...warning,
      });
      if (hasVideo) {
        this.sendJson({ type: 'media.clear', video: true });
        this.sendJson({ type: 'call.settings', video_enabled: true });
      } else {
        this.capture.stopSampling();
        this.sendVideoCleared(true);
      }
    } finally {
      this.switchingCamera = false;
    }
  }

  async toggleScreen(on?: boolean): Promise<void> {
    if (!this.acceptsInput || !this.snap.vision) return;
    const want = on ?? !this.snap.screenOn;
    if (!want) {
      this.videoGen += 1;
      const wasActive = this.snap.screenOn || this.snap.videoEnabled;
      this.capture.stopScreen();
      const hasVideo = Boolean(this.capture.activeStream || this.capture.cameraStream);
      if (!hasVideo) {
        this.capture.stopSampling();
        if (this.snap.screenOn || this.snap.videoEnabled) {
          this.patch({ screenOn: false, videoEnabled: false });
          if (wasActive) this.sendVideoCleared(true);
        }
      } else if (this.snap.screenOn || !this.snap.videoEnabled) {
        this.patch({ screenOn: false, videoEnabled: true });
        this.sendJson({ type: 'media.clear', video: true });
        this.sendJson({ type: 'call.settings', video_enabled: true });
      }
      return;
    }
    try {
      await this.capture.startScreen();
      if (this.ended) return;
      this.capture.startSampling((f) => this.sendVideoFrame(f), this.videoSampleMs);
      this.patch({ screenOn: true, videoEnabled: true, mediaNotice: null });
      this.updateSettings({ video_enabled: true });
    } catch (err) {
      const diag = diagnoseMediaError(err, 'screen');
      if (diag.kind !== 'cancelled') {
        this.patch({ mediaNotice: diag.message });
      }
      this.patch({ screenOn: false });
    }
  }

  setLocation(mode: LocationMode): void {
    this.locationGeneration++;
    clearTimeout(this.locationTimer);
    this.patch({ locationMode: mode, locationStatus: '' });
    this.sendJson({ type: 'call.settings', location_mode: mode });
    if (mode === 'call') void this.shareLocation();
  }

  private async shareLocation(id?: string): Promise<void> {
    const generation = this.locationGeneration;
    const mode = this.snap.locationMode;
    if (mode === 'off' || (mode === 'ask' && !confirm(locationConsent))) {
      if (mode === 'ask') this.patch({ locationStatus: 'denied' });
      this.sendJson({ type: 'location.reply', id, status: 'denied' });
      return;
    }
    this.patch({ locationStatus: 'requesting' });
    const answer = await locate(this.approximate);
    if (this.ended || generation !== this.locationGeneration) return;
    this.sendJson({ type: 'location.reply', id, ...answer });
    this.patch({ locationStatus: answer.status });
    clearTimeout(this.locationTimer);
    if (answer.status === 'granted') {
      this.locationTimer = setTimeout(() => this.patch({ locationStatus: '' }), mode === 'ask' ? 10000 : 300000);
    }
  }

  updateSettings(patch: {
    call_mode?: CallMode;
    aec_mode?: AecMode;
    thinking?: boolean;
    tools?: boolean;
    voice?: string | null;
    model?: string;
    video_enabled?: boolean;
    clear_video?: boolean;
    speak_tool_cues?: boolean;
  }): void {
    if (patch.call_mode && patch.call_mode !== this.snap.callMode) {
      this.audio.flush();
      this.clearPartialAudio();
      this.patch({ phase: 'connecting' });
    }
    if (patch.model !== undefined) {
      if (this.snap.turnBusy || this.snap.assistantAudioActive) this.interrupt();
      else {
        this.invalidateCommit();
        this.clearPartialAudio();
      }
      this.pendingModel = patch.model.trim() || null;
    }
    this.patch({
      ...(patch.voice !== undefined ? { voice: patch.voice || 'default' } : {}),
      ...(patch.thinking !== undefined ? { thinking: patch.thinking } : {}),
      ...(patch.tools !== undefined ? { toolsEnabled: patch.tools } : {}),
      ...(patch.model !== undefined ? { phase: 'connecting' as const, micSpeaking: false, pttActive: false } : {}),
      ...(patch.video_enabled !== undefined ? { videoEnabled: patch.video_enabled } : {}),
      ...(patch.speak_tool_cues !== undefined ? { speakToolCues: patch.speak_tool_cues } : {}),
    });
    if (patch.video_enabled === false || patch.clear_video) {
      this.videoGen += 1;
      this.capture.disableVideo?.();
    }
    if (patch.video_enabled === false) {
      this.sendJson({ type: 'call.settings', ...patch, clear_video: true });
      this.sendJson({ type: 'media.clear', video: true });
    } else {
      this.sendJson({ type: 'call.settings', ...patch });
    }
  }

  replyPermission(id: string, decision: 'allow' | 'deny'): void {
    const perm = this.snap.pendingPermission;
    const liveTools = this.snap.liveTools.map((t) =>
      t.callId === id ? { ...t, status: decision === 'allow' ? ('running' as const) : ('denied' as const) } : t,
    );
    this.patch({
      liveTools,
      pendingPermission: perm?.id === id ? null : perm,
    });
    this.sendJson({ type: 'permission.reply', id, decision });
  }
}
