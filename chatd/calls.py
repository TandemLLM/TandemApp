"""Live video + voice call engine with real-time thinking, concurrent streaming TTS,
mid-call tool calling with spoken continuity cues, and instant barge-in cancellation.

REST routes (mounted in `chatd/http.py`):
  POST   /conversations/{id}/calls                  Start a live call session
  GET    /conversations/{id}/calls/{call_id}        Inspect session state & turns
  PATCH  /conversations/{id}/calls/{call_id}        Update live call preferences
  DELETE /conversations/{id}/calls/{call_id}        End a live call cleanly
  POST   /conversations/{id}/calls/{call_id}/cancel Trigger immediate barge-in cancel
  GET    /conversations/{id}/calls/{call_id}/ws     Upgrade to binary + JSON WS (protocol v2)
"""

from __future__ import annotations

import base64
import collections
from concurrent.futures import ThreadPoolExecutor
import io
import json
import math
import queue
import re
import threading
import time

from chatd import egress, location
from chatd import engine as engine_mod
from chatd import render
from chatd import tools as tools_mod
from chatd.agent import ToolCtx
from chatd.call_memory import CallMemory
from chatd.call_tasks import CallTasks, Progress
from chatd.call_speech import (
    ClauseChunker,
    _CJK,
    _CJK_SOFT,
    _spoken_units,
    analyze_pcm16,
    is_silent_pcm16,
    normalize_quiet_pcm16,
    pcm16_to_wav,
    raw_pcm16_chunks,
    spoken_tool_cue,
    wav_stream_to_pcm16,
)
from chatd import call_duplex
from chatd.call_wire import (
    BIN_MIC_AUDIO,
    BIN_VIDEO_FRAME,
    MAX_TURN_AUDIO_BYTES,
    MIC_SAMPLE_RATE,
    PROTOCOL_VERSION,
    TTS_CHUNK_MS,
    CallWs,
    decode_client_binary,
    slice_pcm16_chunks,
)
from chatd.ids import iso, now_ms, ulid
from chatd.sandbox import Unavailable
from chatd.store import dumps
from chatd.terminals import WsConn, ws_accept
from chatd.tools import PathError, Result, ToolError

MAX_CALL_TOOL_STEPS = 6
MAX_CALL_IMAGES = 6          # Strict ceiling well below engine SRV_MAX_IMGS = 16
MAX_ACTIVE_TURN_FRAMES = 1   # Single freshest keyframe on active turn for low-latency ViT prefill
MAX_CALL_FRAME_DIM = 448     # Cap Turn-Based live call keyframes at 448px to avoid multi-tile ViT prefill
MAX_PRIOR_TURN_FRAMES = 0    # Keep text history, send only the current frame
MAX_CALL_AUDIOS = 1          # Current turn only; never resend historical audio blobs
MAX_HISTORY_MESSAGES = 24    # Recent branch text history carried into live calls
VIDEO_RING_MAX = 4
READ_PARALLEL = 4
PERMISSION_TIMEOUT_S = 120.0
_CALL_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_LIVE_MODES = ("input_mode", "interruption_mode", "location_mode", "turn_pace", "duplex_sensitivity")


def _cap_call_frame_jpeg(jpeg: bytes, max_dim: int = MAX_CALL_FRAME_DIM) -> bytes:
    """Downscale oversized live call JPEGs so max(width, height) <= max_dim.

    No-op fallback when Pillow is unavailable, bytes are not a decodable image,
    or the frame already fits within max_dim.
    """
    if not jpeg or max_dim <= 0:
        return jpeg
    try:
        from PIL import Image
    except Exception:                                       # noqa: BLE001
        return jpeg
    try:
        with Image.open(io.BytesIO(jpeg)) as img:
            w, h = img.size
            longest = max(w, h)
            if longest <= max_dim or w <= 0 or h <= 0:
                return jpeg
            scale = max_dim / float(longest)
            nw = min(max_dim, max(2, int(round(w * scale)) & ~1))
            nh = min(max_dim, max(2, int(round(h * scale)) & ~1))
            resample = getattr(getattr(Image, "Resampling", Image), "BILINEAR", 2)
            out_img = img.convert("RGB").resize((nw, nh), resample)
            buf = io.BytesIO()
            out_img.save(buf, format="JPEG", quality=80)
            return buf.getvalue()
    except Exception:                                       # noqa: BLE001
        return jpeg


def _turn_totals(turns):
    finished = [t for t in turns if t["ended"] is not None]
    counts = collections.Counter(t["status"] for t in finished)
    measured = {}
    for turn in finished:
        stats = json.loads(turn["stats"]) if turn["stats"] else None
        if isinstance(stats, dict) and stats.get("telemetry"):
            measured[turn["epoch"]] = stats["telemetry"]
    summary = {}
    for key in ("first_content_token_ms", "first_pcm_sent_ms", "first_tts_synth_ms", "turn_total_ms"):
        values = [data[key] for data in measured.values() if data.get(key) is not None]
        if values:
            summary[key] = {"n": len(values), "avg": round(sum(values) / len(values))}
    return {"turns_completed": counts["completed"], "turns_interrupted": counts["interrupted"],
            "turns_failed": counts["error"], "turns_partial": counts["partial"],
            "tool_calls_total": sum(t["tool_calls_count"] or 0 for t in finished),
            "latest_telemetry": measured[max(measured)] if measured else None,
            "telemetry_summary": summary}


_TOKEN_FIELDS = ("prompt_tokens", "cached_tokens", "completion_tokens", "reasoning_tokens")


def _read_usage(event: dict, tokens: dict, timings: dict) -> None:
    """Merge cumulative SSE snapshots within one request, including choices=[] frames."""
    usage = event.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    for key in _TOKEN_FIELDS:
        value = usage.get(key)
        if key in ("cached_tokens", "reasoning_tokens"):
            details = usage.get("prompt_tokens_details" if key == "cached_tokens"
                                else "completion_tokens_details")
            if isinstance(details, dict) and type(details.get(key)) is int:
                value = details[key]
        if type(value) is int and value >= 0:
            tokens[key] = value
    # Keep numeric engine measurements only. Never copy arbitrary provider payloads.
    for source in (usage, usage.get("timings"), event.get("timings")):
        if not isinstance(source, dict):
            continue
        for key, value in source.items():
            if (re.fullmatch(r"[a-zA-Z0-9_]{1,48}", key)
                    and (source is not usage or key.endswith(("_ms", "_ns", "_us", "_tps", "_tps_x10", "_per_second")))
                    and type(value) in (float, int) and 0 <= value < math.inf):
                timings[key] = value


def _call_error(code=None, status=None):
    """Allowlisted client messages. Upstream diagnostics belong only in the log."""
    if code in ("loading", "model_loading", "weights_loading", "starting"):
        return "model_loading", "The model is loading. Retry in a moment."
    if code in ("busy", "model_busy") or status == 429:
        return "model_busy", "The model is busy. Please retry shortly."
    if code == "connect_error" or status in (0, 502, 503, 504):
        return "connect_error", "The call service is unavailable. Reconnect to try again."
    return "engine_error", "The model could not finish this turn. Please retry."


# ---------------------------------------------------------------------- model discovery
def inspect_model_modalities(m: dict) -> dict:
    """Normalize modality & capability metadata from `/v1/models` or `Service._build_caps`.

    Explicit boolean fields in `capabilities` are strictly authoritative: model name heuristics
    (`omni`, `minicpm-o`) only fill in unknown (`None`) capabilities and never override an
    explicit `False`.
    """
    mid = str(m.get("id") or "")
    card = m.get("tandem") if isinstance(m.get("tandem"), dict) else {}
    caps = (
        card.get("capabilities")
        if isinstance(card.get("capabilities"), dict)
        else (m.get("capabilities") if isinstance(m.get("capabilities"), dict) else {})
    )
    in_raw = m.get("input_modalities") or card.get("input_modalities") or []
    out_raw = m.get("output_modalities") or card.get("output_modalities") or []
    in_mods = [str(x).lower() for x in in_raw if isinstance(x, str)]
    out_mods = [str(x).lower() for x in out_raw if isinstance(x, str)]

    low = mid.lower()
    name_hint = ("omni" in low) or ("minicpm-o" in low) or ("minicpm_o" in low)

    exp_vision = caps.get("vision") if isinstance(caps.get("vision"), bool) else None
    exp_audio_in = caps.get("audio_in") if isinstance(caps.get("audio_in"), bool) else None
    exp_audio_out = caps.get("audio_out") if isinstance(caps.get("audio_out"), bool) else None
    exp_tts = caps.get("tts") if isinstance(caps.get("tts"), bool) else None

    if exp_vision is not None:
        vision = exp_vision
    elif in_mods:
        vision = ("image" in in_mods) or ("vision" in in_mods)
    else:
        vision = name_hint

    if exp_audio_in is not None:
        audio_in = exp_audio_in
    elif in_mods:
        audio_in = "audio" in in_mods
    else:
        audio_in = name_hint

    if exp_audio_out is not None:
        audio_out = exp_audio_out
    elif out_mods:
        audio_out = "audio" in out_mods
    elif exp_tts is False:
        audio_out = False
    else:
        audio_out = name_hint

    if exp_tts is not None:
        tts = exp_tts
    elif exp_audio_out is not None:
        tts = exp_audio_out
    elif out_mods:
        tts = "audio" in out_mods
    else:
        tts = name_hint

    tts_available = exp_tts if exp_tts is not None else bool(tts or audio_out)
    thinking = bool(caps.get("thinking", False))
    tools = bool(caps.get("tools", True))
    is_omni = bool(audio_in and (audio_out or tts_available))

    raw_loaded = card.get("loaded") if "loaded" in card else m.get("loaded")
    loaded = raw_loaded is True

    node = (
        card.get("node")
        or card.get("host")
        or m.get("_node")
        or card.get("backend")
        or m.get("owned_by")
        or "engine"
    )
    norm_in = in_mods or (["text"] + (["image"] if vision else []) + (["audio"] if audio_in else []))
    norm_out = out_mods or (["text"] + (["audio"] if (audio_out or tts_available) else []))
    return {
        "id": mid,
        "node": str(node) if node else None,
        "loaded": loaded,
        "is_omni": is_omni,
        "realtime_duplex": caps.get("realtime_duplex", card.get(
            "realtime_duplex", m.get("realtime_duplex"))) is True,
        "vision": vision,
        "audio_in": audio_in,
        "audio_out": audio_out,
        "tts_available": bool(tts_available),
        "speech_streaming": caps.get("speech_streaming", card.get("speech_streaming")),
        "speech_formats": caps.get("speech_formats", card.get("speech_formats", [])),
        "voices": card.get("voices", m.get("voices", [])),
        "default_voice": card.get("default_voice", m.get("default_voice")),
        "thinking": thinking,
        "tools": tools,
        "effort_levels": list(caps.get("effort_levels") or []),
        "effort_off": caps.get("effort_off") or m.get("_effort_off"),
        "modalities": {
            "input": norm_in,
            "output": norm_out,
            "vision": vision,
            "audio_in": audio_in,
            "audio_out": audio_out,
            "tts": bool(tts_available),
            "thinking": thinking,
            "tools": tools,
        },
    }


def _prefer_loaded(metas: list[dict]) -> list[dict]:
    return [m for m in metas if m.get("loaded", False)] + [
        m for m in metas if not m.get("loaded", False)
    ]


def select_call_model(
    raw_models: list[dict],
    requested: str | None,
    conv_model: str | None,
) -> tuple[dict, str, bool]:
    """Select `(selected_model_meta, tts_model_id, tts_available)` for a live call.

    Priority:
      1. Explicitly requested `model` in `POST /calls`
      2. Conversation's current omni model, including while it starts
      3. First loaded omni-capable model from `engine.models()` (else first omni)
      4. Graceful fallback to conversation's model (or first loaded model / "default")
    """
    metas = [inspect_model_modalities(m) for m in raw_models if isinstance(m, dict) and m.get("id")]
    ordered = _prefer_loaded(metas)
    by_id = {m["id"]: m for m in metas}
    omni = _prefer_loaded([m for m in metas if m["is_omni"]])
    tts_models = _prefer_loaded([m for m in metas if m["tts_available"]])

    req = (requested or "").strip()
    cm = (conv_model or "").strip()

    if req:
        chosen = by_id.get(req) or inspect_model_modalities({"id": req, "loaded": False})
    elif cm and (cm not in by_id or by_id[cm]["is_omni"]):
        chosen = by_id.get(cm) or inspect_model_modalities({"id": cm})
    elif omni:
        chosen = omni[0]
    elif cm:
        chosen = by_id.get(cm) or inspect_model_modalities({"id": cm})
    elif ordered:
        chosen = ordered[0]
    else:
        chosen = inspect_model_modalities({"id": "default"})

    if chosen["tts_available"]:
        tts_model = chosen["id"]
        tts_available = True
    elif tts_models:
        tts_model = tts_models[0]["id"]
        tts_available = True
    else:
        tts_model = chosen["id"]
        tts_available = False

    speech = by_id.get(tts_model, chosen)
    chosen["speech_backend"] = (speech["node"], tts_model)
    for key in ("speech_streaming", "speech_formats", "voices", "default_voice"):
        chosen[key] = speech[key]

    # An unconfirmed selection identifies what to wait for, never permission to run it.
    return chosen, tts_model, bool(chosen["loaded"] and tts_available and by_id.get(
        tts_model, {}).get("loaded"))


# ---------------------------------------------------------------------- multimodal sliding window
def enforce_multimodal_limits(
    messages: list[dict],
    *,
    max_images: int = MAX_CALL_IMAGES,
    max_audios: int = MAX_CALL_AUDIOS,
) -> list[dict]:
    """Guarantee outgoing LLM payloads never exceed `max_images` total images or `max_audios`
    audio inputs, and that `input_audio` is attached ONLY on the final active user turn."""
    last_user_idx = -1
    for i, m in enumerate(messages):
        if m.get("role") == "user":
            last_user_idx = i

    # 1. Strip all input_audio from non-final messages; cap final user message to max_audios
    cleaned: list[dict] = []
    img_coords: list[tuple[int, int]] = []

    for i, m in enumerate(messages):
        content = m.get("content")
        if not isinstance(content, list):
            cleaned.append(dict(m))
            continue
        new_parts: list[dict] = []
        audio_seen = 0
        for p in content:
            if not isinstance(p, dict):
                continue
            ptype = p.get("type")
            if ptype == "input_audio":
                if i != last_user_idx or audio_seen >= max_audios:
                    continue
                audio_seen += 1
            elif ptype == "image_url":
                img_coords.append((i, len(new_parts)))
            new_parts.append(p)
        cleaned.append({**m, "content": new_parts})

    # 2. If total images exceed max_images, drop the oldest image_url parts first
    excess = len(img_coords) - max_images
    if excess > 0:
        drop = set(img_coords[:excess])
        for i, m in enumerate(cleaned):
            content = m.get("content")
            if not isinstance(content, list):
                continue
            kept = [p for idx, p in enumerate(content) if (i, idx) not in drop]
            if not kept:
                cleaned[i] = {**m, "content": ""}
            elif len(kept) == 1 and kept[0].get("type") == "text":
                cleaned[i] = {**m, "content": kept[0].get("text") or ""}
            else:
                cleaned[i] = {**m, "content": kept}

    return cleaned


def _compact_call_schema(schema: dict) -> dict:
    """Shorten documentation only, leaving shared tool definitions and literal values intact."""
    def compact(node):
        if isinstance(node, list):
            return [compact(item) for item in node]
        if not isinstance(node, dict):
            return node
        result = node.copy()
        for key, value in node.items():
            if key == "description" and isinstance(value, str):
                line = re.split(r"\n|(?<=[.!?])\s+", value.strip(), maxsplit=1)[0]
                line = " ".join(line.split())
                if len(line) > 120:
                    line = line[:121].rsplit(" ", 1)[0][:120]
                result[key] = line
            elif key in ("properties", "patternProperties", "definitions", "$defs", "dependentSchemas"):
                result[key] = {name: compact(item) for name, item in value.items()}
            elif key in ("function", "parameters", "items", "prefixItems", "additionalProperties",
                         "allOf", "anyOf", "oneOf", "not", "if", "then", "else", "contains"):
                result[key] = compact(value)
        return result

    return compact(schema)


def _voice_system_prompt(*, has_video: bool, has_audio: bool, tools_enabled: bool,
                         tool_names: list[str], base_prompt: str | None = None) -> str:
    parts: list[str] = []
    if base_prompt and base_prompt.strip():
        parts.append(base_prompt.strip())
    rules = ["You're in a live call. Speak naturally in the user's language. "
             "Answer simple questions immediately and briefly. Avoid markdown, URLs and code unless asked."]
    if has_audio:
        rules.append("Answer the user's spoken message directly. If audio is unclear, "
                     "silent or just background noise, briefly ask them to repeat instead of guessing "
                     "or describing the camera.")
    if has_video:
        rules.append("Use camera or screen frames only if relevant to the user's question about "
                     "something visible ('this', 'look', 'what am I holding?', 'what do you see?'). "
                     "Never narrate their chair, clothes, room, background or people unprompted.")
    if tools_enabled and tool_names:
        rules.append("When you need a tool, including location or web search, call it immediately. "
                     "Never say 'Let me check' without making the tool call.")
    if tools_enabled and "get_client_location" in tool_names:
        rules.append("For 'near me', nearby restaurants, local weather, or directions, "
                     "call get_client_location first before searching the web.")
    if tools_enabled and "web_search" in tool_names:
        rules.append("For quick lookups like restaurants, weather, or facts, use web_search directly.")
    if tools_enabled and "delegate_task" in tool_names:
        rules.append("For building websites, live previews, coding, file edits, shell commands, "
                     "MCP tools, multi-page research, or other complex tasks, call delegate_task "
                     "to run a background worker while we keep talking.")
    parts.append(" ".join(rules))
    return "\n\n".join(parts)


def _strip_invalidated_images(messages: list[dict]) -> None:
    """Remove all `image_url` parts from prepared messages after video is cleared/disabled."""
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        kept = [p for p in content if not (isinstance(p, dict) and p.get("type") == "image_url")]
        if len(kept) == len(content):
            continue
        if not kept:
            msg["content"] = ""
        elif len(kept) == 1 and isinstance(kept[0], dict) and kept[0].get("type") == "text":
            msg["content"] = kept[0].get("text") or ""
        else:
            msg["content"] = kept


# ---------------------------------------------------------------------- thinking tag splitter
class _ThinkSplitter:
    """Split inline `<think>...</think>` tags out of streamed `content` chunks."""

    OPEN = "<think>"
    CLOSE = "</think>"

    def __init__(self) -> None:
        self.in_tag = False
        self.carry = ""
        self.trim = False

    def feed(self, text: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        s = self.carry + text
        self.carry = ""
        while s:
            tag = self.CLOSE if self.in_tag else self.OPEN
            idx = s.find(tag)
            if idx >= 0:
                head = s[:idx].lstrip("\n") if self.trim else s[:idx]
                if head:
                    self.trim = False
                    out.append(("thinking" if self.in_tag else "text", head))
                self.in_tag = not self.in_tag
                self.trim = True
                s = s[idx + len(tag):]
                continue
            keep = 0
            for k in range(min(len(tag) - 1, len(s)), 0, -1):
                if tag.startswith(s[-k:]):
                    keep = k
                    break
            body = s[:len(s) - keep] if keep else s
            if self.trim and body:
                body = body.lstrip("\n")
                self.trim = not body
            if body:
                out.append(("thinking" if self.in_tag else "text", body))
            self.carry = s[len(s) - keep:] if keep else ""
            break
        return out

    def flush(self) -> list[tuple[str, str]]:
        if not self.carry:
            return []
        kind = "thinking" if self.in_tag else "text"
        rem = self.carry
        self.carry = ""
        return [(kind, rem)]


# ---------------------------------------------------------------------- tool execution shim
class _CallToolRun:
    """Minimal Run-compatible shim so live calls reuse chatd's real ToolCtx & tool executors."""

    def __init__(self, conv, turn_id: str, cancel: threading.Event):
        self.id = turn_id
        self.conv = conv
        self.cancel = cancel
        self.agents = False
        self.result_cap = 16_000
        self.pend: dict = {}

    def set_phase(self, phase: str, words: str, **_kw) -> None:
        pass


class _CallToolCtx(ToolCtx):
    """ToolCtx subclass for live calls: captures output locally without mutating `conv.live`."""

    def output(self, text: str) -> None:
        self._out.append(text)


_TTS_QUOTES = str.maketrans("", "", '„“”‚‘’«»"')


def _prepare_tts_clause(text: str) -> str:
    """Give the speech model a sentence boundary without changing the transcript."""
    text = text.translate(_TTS_QUOTES).strip().rstrip(" \t\r\n:,;-—–" + _CJK_SOFT).rstrip()
    # OTTS can stall on uppercase headings with a colon. Keep times and short acronyms.
    text = re.sub(r"(?<!\d):|:(?!\d)", ", ", text)
    text = re.sub(r"\b[A-Z]{4,}\b", lambda m: m.group().capitalize(), text)
    text = " ".join(text.split()).replace(" ,", ",")
    unquoted = text.rstrip("\"'」』)）")
    if not text or unquoted.endswith((".", "!", "?", "。", "！", "？", "…")):
        return text
    return text + ("。" if re.fullmatch(rf"[{_CJK}]", text[-1]) else ".")


# ---------------------------------------------------------------------- TTS content-type check
_WAV_CONTENT_TYPES = frozenset({
    "audio/wav",
    "audio/x-wav",
    "audio/wave",
    "audio/vnd.wave",
    "application/octet-stream",
})
_RAW_PCM_CONTENT_TYPES = frozenset({"audio/pcm", "audio/l16"})


def _parse_tts_content_type(raw_ct: str | None, sample_rate: str | None = None) -> tuple[bool, int]:
    """Validate `/v1/audio/speech` Content-Type before decoding PCM.

    Returns `(allow_raw_pcm, default_sample_rate)`. Raises `ValueError` for non-audio
    content types (such as `application/json`, `text/plain`, `text/html`).
    """
    raw = (raw_ct or "").strip()
    parts = [p.strip() for p in raw.split(";") if p.strip()]
    media = parts[0].lower() if parts else ""
    if media in _WAV_CONTENT_TYPES:
        return False, 24000
    if media in _RAW_PCM_CONTENT_TYPES:
        rate = 24000
        for param in parts[1:]:
            if "=" in param:
                k, v = param.split("=", 1)
                if k.strip().lower() == "rate":
                    try:
                        parsed = int(v.strip())
                        if parsed > 0:
                            rate = parsed
                    except ValueError:
                        pass
        try:
            header_rate = int(sample_rate or "")
            if 8000 <= header_rate <= 192000:
                rate = header_rate
        except (TypeError, ValueError):
            pass
        return True, rate if 8000 <= rate <= 192000 else 24000
    raise ValueError(f"unsupported TTS content type: {media or 'missing'}")


# ---------------------------------------------------------------------- Per-turn context
class _TurnContext:
    """Strictly per-turn state and I/O handles; never shared across turns."""

    def __init__(
        self,
        *,
        epoch: int,
        commit_id: str | None,
        model: str,
        tts_model: str,
        voice: str | None,
        tts_available: bool,
        thinking: bool,
        tools_enabled: bool,
        text: str,
        pcm: bytes,
        frames: list[dict],
        include_video: bool,
        video_gen: int = 0,
        commit_received: float | None = None,
    ) -> None:
        self.id = ulid()
        self.epoch = epoch  # Immutable key for call_turns and _inflight_turns.
        self.wire_epoch = epoch  # May advance to invalidate audio while inference continues.
        self.commit_id = commit_id
        self.model = model
        self.tts_model = tts_model
        self.speech_backend = (None, tts_model)
        self.stream_pcm = True
        self.voice = voice
        self.tts_available = tts_available
        self.thinking = thinking
        self.tools_enabled = tools_enabled
        self.text = text
        self.pcm = pcm
        self.audio_stats = None
        self.frames = frames
        self.include_video = include_video
        self.video_gen = video_gen
        self.started_ms = now_ms()
        self.started_mono = time.monotonic()
        # Keep the existing TTFA/duration clock separate from commit receipt (before admission).
        self.commit_received = self.started_mono if commit_received is None else commit_received
        self.telemetry = dict.fromkeys((
            "tools_resolved_ms", "engine_request_started_ms", "first_reasoning_token_ms",
            "first_content_token_ms", "first_clause_ready_ms", "tts_enqueued_ms",
            "first_pcm_received_ms", "first_pcm_sent_ms", "first_tts_synth_ms",
            "turn_total_ms", "cancel_origin", *_TOKEN_FIELDS,
        ))
        self.telemetry.update(tool_schema_count=0, tool_schema_bytes=0, current_images=0,
                              prior_images=0, audio_bytes=len(pcm), first_clause_words=0,
                              first_clause_chars=0, clauses_synthesized=0)
        self.first_speech_request: float | None = None
        self.cancel_event = threading.Event()
        self.tts_done_event = threading.Event()
        self.lock = threading.Lock()
        self.expected_parent_id: str | None = None
        self.user_message_id: str | None = None
        self.assistant_message_id: str | None = None
        self.llm_conn = None
        self.llm_call = None
        self.tts_conn = None
        self.tts_stream = None
        self.ttfa_ms: int | None = None
        self.tts_rtf: float | None = None
        self.tts_queued = False
        self.tts_started = False
        self.speaking_emitted = False
        self.tts_ended = False
        self.tts_aborted = False
        self.tts_error: str | None = None
        self.tts_audio_s = 0.0
        self.tts_synth_s = 0.0
        self.finalized = False

    def mark(self, key: str, now: float | None = None) -> None:
        if self.telemetry[key] is None:
            stamp = time.monotonic() if now is None else now
            self.telemetry[key] = int((stamp - self.commit_received) * 1000)

    def finish_telemetry(self) -> dict:
        self.mark("turn_total_ms")
        # A cancelled speech worker may still be unwinding. Freeze the wire/DB snapshot.
        return self.telemetry.copy()

    def wire_identity(self) -> dict:
        fields = {"turn_id": self.id, "epoch": self.wire_epoch}
        if self.commit_id is not None:
            fields["commit_id"] = self.commit_id
        return fields

    def abort_tts(self, *, signal_done: bool = True) -> None:
        with self.lock:
            self.tts_aborted = True
            tts_stream = self.tts_stream
            tts_conn = self.tts_conn
        if signal_done:
            self.tts_done_event.set()
        if tts_stream is not None:
            tts_stream.close()
        elif tts_conn is not None:
            engine_mod.shut(tts_conn)

    def abort(self) -> None:
        self.cancel_event.set()
        with self.lock:
            self.tts_aborted = True
            llm_call = self.llm_call
            llm_conn = self.llm_conn
            tts_stream = self.tts_stream
            tts_conn = self.tts_conn
        self.tts_done_event.set()
        if llm_call is not None:
            llm_call.close()
        elif llm_conn is not None:
            engine_mod.shut(llm_conn)
        if tts_stream is not None:
            tts_stream.close()
        elif tts_conn is not None:
            engine_mod.shut(tts_conn)


_TurnState = _TurnContext


# ---------------------------------------------------------------------- CallSession
class CallSession:
    """One active live video + voice call attached to a conversation."""

    TTS_WAIT_TIMEOUT_S = 120.0
    UNATTACHED_TIMEOUT_S = 60.0

    def __init__(
        self,
        manager: CallManager,
        cid: str,
        *,
        model_meta: dict,
        tts_model: str,
        tts_available: bool,
        mode: str = "video",
        voice: str | None = None,
        thinking: bool = True,
        tools_enabled: bool = True,
        video_enabled: bool = True,
        speak_tool_cues: bool = True,
    ) -> None:
        self.manager = manager
        self.svc = manager.svc
        self.id = ulid()
        self.conversation_id = cid
        self.model_meta = model_meta
        self.model = model_meta["id"]
        self.node = model_meta.get("node")
        self.tts_model = tts_model
        self._tts_available = tts_available
        # Probe unknown providers once per call and speech route.
        self._wav_only: set[tuple[str | None, str]] = set()
        self.mode = mode if mode in ("video", "audio") else "video"
        self.voice = (voice or "").strip() or None
        self.preferences = {}
        self.jobs = {}
        self.progress = Progress()
        self._fix = None
        self._fix_until = 0
        self._location_epoch = 0
        self._requests = {}
        self.thinking = bool(thinking)
        self.tools_enabled = bool(tools_enabled)
        self.video_enabled = bool(video_enabled) and (self.mode != "audio")
        self.speak_tool_cues = bool(speak_tool_cues)
        self.started_ms = now_ms()
        self.ended_ms: int | None = None
        self.status = "active"
        self.state = "listening"
        self.epoch = 0

        self.lock = threading.RLock()
        self.duplex: call_duplex.DuplexBridge | None = None
        self.ws: CallWs | None = None
        self._active_ws: CallWs | None = None
        self._ws_ever_attached = False
        self._unattached_timer: threading.Timer | None = None
        self.ended = False

        # Media input buffers
        self._mic_buf = bytearray()
        self._video_ring: collections.deque[dict] = collections.deque(maxlen=VIDEO_RING_MAX)
        self._last_consumed_video_seq: int | None = None
        self._media_clear_gen = 0
        # Recent committed turn keyframes: (user_message_id, jpeg_b64)
        self._recent_turn_frames: collections.deque[tuple[str, str]] = collections.deque(
            maxlen=MAX_PRIOR_TURN_FRAMES
        )

        # Active and in-flight per-turn contexts (handles live strictly on _TurnContext)
        self._active_turn: _TurnContext | None = None
        self._inflight_turns: dict[int, _TurnContext] = {}
        self._turn_thread: threading.Thread | None = None
        self._pending_perms: dict[str, dict] = {}

        # Dedicated concurrent TTS synthesis worker (started lazily on WS attach / first TTS)
        self._tts_queue: queue.Queue = queue.Queue()
        self._tts_thread: threading.Thread | None = None

    def _arm_unattached_timer(self) -> None:
        with self.lock:
            if self.ended or self._ws_ever_attached or self._unattached_timer is not None:
                return
            timeout = self.UNATTACHED_TIMEOUT_S
            if timeout <= 0:
                return
            t = threading.Timer(timeout, self._expire_if_unattached)
            t.daemon = True
            self._unattached_timer = t
            t.start()

    def _cancel_unattached_timer_locked(self) -> None:
        t = self._unattached_timer
        self._unattached_timer = None
        if t is not None:
            t.cancel()

    def _expire_if_unattached(self) -> None:
        with self.lock:
            self._unattached_timer = None
            if self.ended or self._ws_ever_attached:
                return
        self.end(reason="unattached_timeout")

    def _ensure_tts_worker(self) -> None:
        with self.lock:
            if self.ended or self._tts_thread is not None:
                return
            t = threading.Thread(
                target=self._tts_loop,
                name=f"chatd-call-tts-{self.id[-6:]}",
                daemon=True,
            )
            self._tts_thread = t
            t.start()

    # ------------------------------------------------------------------ metadata / views
    def _voice_tools(self, settings, info):
        delegate = self.preferences.get("delegation_enabled") and self.preferences.get("background_model")
        return self.svc.tools_for(dict(settings, _call=True, _delegate=bool(delegate)),
                                  info, self.conversation_id)

    def available_tools(self) -> list[dict]:
        settings = self.svc.settings_of(self.conversation_id)
        info = self._model_info()
        tools = self._voice_tools(settings, info)
        return [
            {
                "name": t.name,
                "description": t.description,
                "risk": t.risk,
                "source": t.source,
            }
            for t in tools
        ]

    @property
    def tts_available(self) -> bool:
        # Native speech can deliver task updates without a separate TTS route.
        return self.duplex is not None or self._tts_available

    @property
    def modalities(self) -> dict:
        mods = self.model_meta.get("modalities")
        return mods if isinstance(mods, dict) else {}

    def _model_info(self) -> dict:
        base = self.svc.model_info(self.model)
        mods = self.modalities
        if "vision" in mods:
            vision = bool(mods["vision"])
        elif "vision" in self.model_meta:
            vision = bool(self.model_meta["vision"])
        else:
            vision = bool(base.get("vision"))
        return {
            **base,
            "id": self.model,
            "vision": vision,
            "tools": bool(self.model_meta.get("tools", True)),
            "effort_levels": self.model_meta.get("effort_levels") or base.get("effort_levels") or [],
            "effort_off": self.model_meta.get("effort_off") or base.get("effort_off"),
        }

    def _voice_info(self):
        return {"voice": self.voice or self.model_meta.get("default_voice") or "default",
                "voices": self.model_meta.get("voices") or [],
                "speech_streaming": False if self.model_meta.get("speech_backend") in self._wav_only
                else self.model_meta.get("speech_streaming"),
                **self.preferences}

    def view(self) -> dict:
        turns = self.svc.store.all(
            "SELECT * FROM call_turns WHERE call_id = ? ORDER BY started",
            (self.id,),
        )
        return {
            "call_id": self.id,
            "conversation_id": self.conversation_id,
            "ws_path": f"/v1/chat-app/conversations/{self.conversation_id}/calls/{self.id}/ws",
            "model": self.model,
            "node": self.node,
            "status": self.status,
            "state": self.state,
            "epoch": self.epoch,
            "mode": self.mode,
            **self._voice_info(),
            "thinking": self.thinking,
            "tools_enabled": self.tools_enabled,
            "video_enabled": self.video_enabled,
            "speak_tool_cues": self.speak_tool_cues,
            "tts_available": self.tts_available,
            "audio_in": bool(self.model_meta.get("audio_in")),
            "modalities": self.model_meta.get("modalities"),
            "available_tools": self.available_tools() if self.tools_enabled else [],
            "protocol_version": PROTOCOL_VERSION,
            "started_at": iso(self.started_ms),
            "ended_at": iso(self.ended_ms),
            "stats": _turn_totals(turns),
            "turns": [_turn_row_view(r) for r in turns],
        }

    def _session_ready_payload(self) -> dict:
        return {
            "type": "session.ready",
            **self._voice_info(),
            "call_id": self.id,
            "conversation_id": self.conversation_id,
            "model": self.model,
            "node": self.node,
            "modalities": self.model_meta.get("modalities"),
            "thinking": self.thinking,
            "tools_enabled": self.tools_enabled,
            "video_enabled": self.video_enabled,
            "speak_tool_cues": self.speak_tool_cues,
            "tts_available": self.tts_available,
            "available_tools": self.available_tools(),
            "protocol_version": PROTOCOL_VERSION,
        }

    def _send_json(self, obj: dict) -> None:
        ws = self.ws
        if ws is not None and not ws.closed:
            ws.send_json(obj)

    def _announce_ready(self, **fields) -> None:
        payload = dict(self._session_ready_payload(), **fields)
        self._send_json(payload)
        self._send_json(dict(payload, type="call.ready"))

    def _emit_state(self, state: str, epoch: int, detail: str | None = None) -> None:
        with self.lock:
            if self.ended or epoch != self.epoch:
                return
            self.state = state
        ev: dict = {"type": "state", "state": state, "epoch": epoch}
        if detail:
            ev["detail"] = detail
        self._send_json(ev)

    # ------------------------------------------------------------------ WS serving loop
    def serve_ws(self, ws: CallWs) -> None:
        attached = False
        try:
            with self.lock:
                if self.ended:
                    ws.close(final_json={"type": "state", "state": "ended", "epoch": self.epoch})
                    return
                self._ws_ever_attached = True
                self._cancel_unattached_timer_locked()
                old_ws = self._active_ws
                self._active_ws = ws
                self.ws = ws
                attached = True
            if old_ws is not None and old_ws is not ws:
                old_ws.close()

            call_duplex.configure(self)
            self._announce_ready()
            if self.preferences.get("delegation_enabled"):
                self._send_json({"type": "call.tasks", "tasks": self.manager.tasks.status(self, full=True)})
            self._emit_state("listening", self.epoch)
            if bridge := self.duplex:
                bridge.start()

            while not self.ended and not ws.closed:
                msg = ws.recv()
                if msg is None:
                    break
                op, data = msg
                if op == 0x2:
                    self._handle_binary(data)
                elif op == 0x1:
                    self._handle_text(data)
        finally:
            if attached:
                self.end(reason="ws_closed", expected_ws=ws)
            ws.close()

    def _handle_binary(self, data: bytes) -> None:
        if bridge := self.duplex:
            return bridge.unit(data)
        try:
            kind, payload = decode_client_binary(data)
        except ValueError as exc:
            self._send_json({
                "type": "turn.error",
                "epoch": self.epoch,
                "code": "bad_binary_frame",
                "message": str(exc),
            })
            return

        with self.lock:
            if kind == BIN_MIC_AUDIO:
                pcm = payload["pcm"]
                if pcm:
                    self.progress.last_input = time.monotonic()
                    if getattr(self._inflight_turns.get(self.epoch), "notification", False):
                        self.cancel_turn(origin="barge_in")
                    first_chunk = not self._mic_buf
                    self._mic_buf.extend(pcm)
                    if first_chunk:
                        self.manager.memory.notify_activity(self)
                    if len(self._mic_buf) > MAX_TURN_AUDIO_BYTES:
                        excess = (len(self._mic_buf) - MAX_TURN_AUDIO_BYTES + 1) & ~1
                        del self._mic_buf[:excess]
            elif kind == BIN_VIDEO_FRAME:
                if not self.video_enabled:
                    return
                self._video_ring.append({
                    "seq": payload["seq"],
                    "width": payload["width"],
                    "height": payload["height"],
                    "jpeg": payload["jpeg"],
                    "ts": time.monotonic(),
                })

    def _handle_text(self, data: bytes) -> None:
        try:
            obj = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json({
                "type": "turn.error",
                "epoch": self.epoch,
                "code": "bad_json",
                "message": "expected a JSON text frame",
            })
            return
        if not isinstance(obj, dict):
            return
        mtype = obj.get("type")
        if mtype == "ping":
            self._send_json({"type": "pong", "t": obj.get("t")})
        elif mtype == "task.cancel":
            try:
                self.manager.tasks.cancel(self, str(obj.get("task_id") or ""))
            except ToolError:
                pass  # stale card
        elif mtype == "call.playback":
            self.progress.playing = obj.get("active") is True
        elif mtype == "turn.cancel":
            origin = obj.get("origin")
            self.cancel_turn(origin=origin if origin in ("barge_in", "new_turn") else "user_interrupt")
        elif mtype in ("call.settings", "call.config"):
            self._update_settings(obj)
        elif mtype == "media.clear":
            self._handle_media_clear(obj)
        elif mtype == "location.reply":
            self._location_reply(obj)
        elif mtype == "permission.reply":
            self._handle_permission_reply(obj)
        elif bridge := self.duplex:
            bridge.control(obj)
        elif mtype == "input.commit":
            self._commit_input(obj)

    def _clear_location(self):
        self._fix = None
        self._fix_until = 0
        self._location_epoch += 1
        for pending in self._requests.values():
            pending["event"].set()
        self._requests.clear()

    def _location_reply(self, obj):
        with self.lock:
            mode = self.preferences.get("location_mode", "off")
            if self.ended or mode == "off":
                return
            key = obj.get("id")
            pending = self._requests.get(key) if isinstance(key, str) else None
            if not pending and (key is not None or mode != "call"):
                return
            point = (location.fix(obj.get("location"), self.preferences.get("approximate"))
                     if obj.get("status", "granted") == "granted" else None)
            if mode == "call":
                self._fix = point
                self._fix_until = time.monotonic() + 300
            if pending:
                pending["fix"] = point
                reason = obj.get("status")
                if reason in ("timeout", "denied", "unavailable"):
                    pending["reason"] = reason
                pending["event"].set()

    def _location(self, turn, *, request=True):
        with self.lock:
            mode = self.preferences.get("location_mode", "off")
            generation = self._location_epoch
            if mode == "off" or self.ended or turn.cancel_event.is_set():
                return location.DISABLED
            if time.monotonic() >= self._fix_until:
                self._fix = None
            point = self._fix if mode == "call" else None
            if not point:
                if not request or not self.ws:
                    return {"available": False, "reason": "unavailable"}
                key = ulid()
                pending = {"event": threading.Event(), "reason": "timeout"}
                self._requests[key] = pending
        if not point:
            try:
                self._send_json({"type": "location.request", "id": key, "mode": mode})
                deadline = time.monotonic() + (40 if mode == "ask" else 12)
                while time.monotonic() < deadline and not turn.cancel_event.is_set():
                    if pending["event"].wait(.2):
                        break
                point = pending.get("fix")
                if not point:
                    return {"available": False, "reason": pending["reason"]}
            finally:
                with self.lock:
                    self._requests.pop(key, None)
        value = location.describe(point)
        with self.lock:
            if generation != self._location_epoch or turn.cancel_event.is_set() or self.ended:
                return location.DISABLED
            turn.location_numbers = getattr(turn, "location_numbers", set()) | location.coordinates(point)
            turn.location_epoch = generation
            return value

    def _handle_media_clear(self, obj: dict) -> None:
        clear_audio = bool(obj.get("audio"))
        clear_video = bool(obj.get("video"))
        with self.lock:
            if clear_audio:
                self._mic_buf.clear()
                self.manager.memory.notify_activity(self)
            if clear_video:
                self._media_clear_gen += 1
                self._video_ring.clear()
                self._recent_turn_frames.clear()
                self._last_consumed_video_seq = None

    def _check_model(self, model: str, commit_id: str | None = None):
        try:
            meta, speech, ok, result = self.manager._admission(model, self.model)
        except Exception as exc:                                    # noqa: BLE001
            self.svc.log(f"[call] {self.id} model check failed: {exc!r}")
            code, message = _call_error(status=0)
            failure = {"code": code, "message": message}
        else:
            if result["ready"]:
                return meta, speech, ok
            message = "The call model is not ready. Retry to check availability."
            failure = {"code": result["state"], "message": message, "availability": result}
        with self.lock:
            self._mic_buf.clear()
            self.manager.memory.notify_activity(self)
            self._video_ring.clear()
            epoch = self.epoch
        if commit_id is not None:
            failure["commit_id"] = commit_id
        self._send_json({"type": "turn.error", "epoch": epoch, "model": model, **failure})
        self._emit_state("error", epoch, detail=message)
        return None

    def _update_settings(self, obj: dict) -> None:
        from chatd.service import OMNI_MODES

        req = obj["model"].strip() if isinstance(obj.get("model"), str) else ""
        selection = self._check_model(req) if req else None
        if req and not selection:
            return
        if selection:
            self.manager.catalog(selection[0], selection[1])
        with self.lock:
            for key in _LIVE_MODES:
                if obj.get(key) in OMNI_MODES[key]:
                    if key == "location_mode":
                        self._clear_location()
                    self.preferences[key] = obj[key]
            if "thinking" in obj and obj["thinking"] is not None:
                self.thinking = bool(obj["thinking"])
            if "tools" in obj and obj["tools"] is not None:
                self.tools_enabled = bool(obj["tools"])
            if "voice" in obj:
                v = obj["voice"]
                self.voice = str(v).strip() if isinstance(v, str) and v.strip() else None
            if "video_enabled" in obj and obj["video_enabled"] is not None:
                self.video_enabled = bool(obj["video_enabled"])
            if obj.get("video_enabled") is False or obj.get("clear_video"):
                self._media_clear_gen += 1
                self._video_ring.clear()
                self._recent_turn_frames.clear()
                self._last_consumed_video_seq = None
            if "speak_tool_cues" in obj and obj["speak_tool_cues"] is not None:
                self.speak_tool_cues = bool(obj["speak_tool_cues"])
            if selection:
                meta, tts_model, tts_ok = selection
                if "voice" not in obj and meta["speech_backend"] != self.model_meta.get("speech_backend"):
                    if meta["voices"] or self.model_meta.get("voices"):
                        self.voice = meta["voice"]
                self.model_meta = meta
                self.model = meta["id"]
                self.node = meta.get("node")
                self.tts_model = tts_model
                self._tts_available = tts_ok
            thinking_i = 1 if self.thinking else 0
            tools_i = 1 if self.tools_enabled else 0
            model_s = self.model
            voice_s = self.voice
        self.svc.store.run(
            "UPDATE call_sessions SET model = ?, voice = ?, thinking = ?, tools_enabled = ? "
            "WHERE id = ?",
            (model_s, voice_s, thinking_i, tools_i, self.id),
        )
        if self.ws is None and self.duplex is None and self.preferences.get("call_mode") == "full_duplex":
            # A REST patch before WS attachment must not open a realtime engine connection.
            return
        call_duplex.configure(self, obj)

    def _handle_permission_reply(self, obj: dict) -> None:
        cid = str(obj.get("id") or "")
        decision = str(obj.get("decision") or "").lower()
        if decision not in ("allow", "deny"):
            return
        with self.lock:
            wait = self._pending_perms.get(cid)
        if wait is not None:
            wait["decision"] = decision
            wait["event"].set()
        elif self.jobs:
            from chatd.service import ApiError
            try:
                self.manager.tasks.reply(self, cid, decision)
            except ApiError:
                pass  # answered in the chat or on another device

    # ------------------------------------------------------------------ barge-in cancellation
    def cancel_turn(self, *, emit_listening: bool = True, origin: str = "user_interrupt") -> int:
        """Immediate barge-in / interrupt: bump epoch, set cancel_event, clear pending TTS
        queue, and shut per-turn LLM and TTS HTTP connections from any thread."""
        with self.lock:
            self.epoch += 1
            new_epoch = self.epoch
            bridge = self.duplex
            if bridge:
                bridge.begin_interrupt()
            turns: list[_TurnContext] = list(self._inflight_turns.values())
            if self._active_turn is not None and self._active_turn not in turns:
                turns.append(self._active_turn)
            for t in turns:
                if t.telemetry["cancel_origin"] is None:
                    t.telemetry["cancel_origin"] = origin
                t.cancel_event.set()
                t.tts_aborted = True
                t.tts_done_event.set()
                if getattr(t, "notification", False):
                    self._inflight_turns.pop(t.epoch, None)
            perms = list(self._pending_perms.values())
            self._drain_tts_queue_locked()

        if bridge:
            bridge.interrupt(origin)
        for wait in perms:
            wait["event"].set()
        for t in turns:
            t.abort()

        if emit_listening and not self.ended:
            self._emit_state("listening", new_epoch)
        return new_epoch

    def _abort_turn_tts(
        self,
        turn: _TurnContext,
        *,
        bump_epoch: bool = False,
        signal_done: bool = True,
    ) -> int:
        """Abort active TTS stream and discard all queued TTS clauses for `turn`.
        Returns the session's current epoch after any bump."""
        with self.lock:
            old_epoch = turn.wire_epoch
            if getattr(turn, "notification", False):
                self._inflight_turns.pop(turn.epoch, None)
                self._emit_state("listening", old_epoch)
            turn.tts_aborted = True
            if bump_epoch and self._turn_is_current_locked(turn):
                self.epoch += 1
                turn.wire_epoch = self.epoch
            cur_epoch = self.epoch
            self._drain_tts_queue_locked(epoch=old_epoch, signal_done=signal_done)
            need_tts_end = turn.tts_started and not turn.tts_ended
            if need_tts_end:
                turn.tts_ended = True
            end_epoch = turn.wire_epoch
        turn.abort_tts(signal_done=signal_done)
        if need_tts_end and not self.ended:
            self._send_json({
                "type": "tts.end",
                "epoch": end_epoch,
                "ttfa_ms": turn.ttfa_ms,
                "rtf": turn.tts_rtf,
            })
        return cur_epoch

    def _drain_tts_queue_locked(
        self, epoch: int | None = None, *, signal_done: bool = True
    ) -> None:
        keep: list[tuple] = []
        while True:
            try:
                ep, kind, payload = self._tts_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "stop" or (epoch is not None and ep != epoch):
                keep.append((ep, kind, payload))
                continue
            if kind == "done" and signal_done:
                if isinstance(payload, tuple) and len(payload) == 2:
                    payload[1].set()
                elif isinstance(payload, threading.Event):
                    payload.set()
        for item in keep:
            self._tts_queue.put(item)

    def end(self, *, reason: str = "ended", expected_ws: CallWs | None = None, keep_tasks=False) -> dict:
        """Terminate this call session cleanly, aborting in-flight I/O and stopping workers."""
        with self.lock:
            if expected_ws is not None and self._active_ws is not expected_ws:
                skip = True
            elif self.ended:
                skip = True
            else:
                skip = False
                self.ended = True
                self.manager.memory.notify_activity(self)
                bridge, self.duplex = self.duplex, None
                self._clear_location()
                # Kept workers may outlive this session. Release uncommitted media now.
                self._mic_buf.clear()
                self._video_ring.clear()
                self._recent_turn_frames.clear()
                self.status = "ended"
                self.state = "ended"
                self.ended_ms = now_ms()
                self._cancel_unattached_timer_locked()
                ws = self._active_ws or self.ws
                self._active_ws = None
                if not bridge:
                    self.ws = None
                has_tts_worker = self._tts_thread is not None
                stats = {
                    "reason": reason,
                    "node": self.node,
                    "epoch": self.epoch,
                    "turn_pace": self.preferences.get("turn_pace", "balanced"),
                    "duplex_sensitivity": self.preferences.get("duplex_sensitivity", "balanced"),
                    "video_enabled": self.video_enabled,
                    "speak_tool_cues": self.speak_tool_cues,
                    "tts_available": self.tts_available,
                    "audio_in": bool(self.model_meta.get("audio_in")),
                    "modalities": self.model_meta.get("modalities"),
                }
        if skip:
            return self.view()
        self.manager.tasks.close(self, keep_tasks)
        self.cancel_turn(emit_listening=False, origin=reason if reason in (
            "replaced", "conversation_deleted", "shutdown") else "client_close")
        if bridge:
            # Flush any last duplex turn while the browser can still receive turn.done.
            bridge.close()
            self.ws = None
        if has_tts_worker:
            self._tts_queue.put((0, "stop", None))
        if ws is not None and not ws.closed:
            ws.close(final_json={
                "type": "state",
                "state": "ended",
                "epoch": self.epoch,
                "detail": reason,
            })
        self._save_totals(stats)
        self.manager._unregister(self)
        return self.view()

    def _save_totals(self, stats=None):
        # Serialize end with late worker finalizations. Whichever writes last sees all
        # committed outcomes. A worker finishing before end's transaction needs no write.
        with self.svc.store.tx() as db:
            if stats is None:
                row = db.execute("SELECT stats FROM call_sessions WHERE id=? AND status='ended'",
                                 (self.id,)).fetchone()
                if not row:
                    return
                stats = json.loads(row["stats"] or "{}")
            rows = db.execute("SELECT status, ended, tool_calls_count, epoch, stats FROM call_turns WHERE call_id=?",
                              (self.id,)).fetchall()
            stats.update(_turn_totals(rows))
            db.execute("UPDATE call_sessions SET status='ended', ended=?, stats=? WHERE id=?",
                       (self.ended_ms, dumps(stats), self.id))

    # ------------------------------------------------------------------ turn initiation
    def _commit_input(self, obj: dict) -> None:
        # Cover model admission as well as inference, including text-only turns.
        with self.lock:
            self.manager.memory.notify_activity(self, committing=True)
        try:
            self._start_turn(obj)
        finally:
            with self.lock:
                self.manager.memory.notify_activity(self)

    def _start_turn(self, obj: dict) -> None:
        commit_received = time.monotonic()
        self.progress.last_input = commit_received
        commit_id = obj.get("commit_id") if isinstance(obj.get("commit_id"), str) else None
        correlation = {"commit_id": commit_id} if commit_id is not None else {}
        text = obj["text"].strip() if isinstance(obj.get("text"), str) else ""
        with self.lock:
            active = self._active_turn
            busy = active is not None and not active.cancel_event.is_set()
            reject = busy and not text and obj.get("interrupt") is not True
            if reject:
                # Discard only the rejected utterance. Do not disturb ongoing inference.
                self._mic_buf.clear()
                self._video_ring.clear()
                epoch = self.epoch
        if reject:
            self._send_json({"type": "turn.error", **correlation, "epoch": epoch,
                             "code": "turn_busy", "message": "A turn is already in progress."})
            return
        if busy:
            self.cancel_turn(emit_listening=False, origin="new_turn" if text else "barge_in")

        # Gate the committed clip before model admission, epoch allocation or persistence.
        with self.lock:
            if self.ended:
                return
            pcm = bytes(self._mic_buf)
            self._mic_buf.clear()
            epoch = self.epoch
        stats = None
        if pcm and not text:
            stats = analyze_pcm16(pcm)
            if is_silent_pcm16(stats):
                with self.lock:
                    self._video_ring.clear()
                self._send_json({"type": "turn.ignored", "reason": "silence", "epoch": epoch,
                                 **({"commit_id": commit_id} if commit_id else {})})
                self._emit_state("listening", epoch)
                return

        selection = self._check_model(self.model, commit_id)
        if not selection:
            return
        with self.lock:
            if self.ended:
                return
            if "location" in obj and self.preferences.get("location_mode") == "call":
                self._location_reply({"location": obj["location"]})
            # Admission refreshes health on every turn, not the registry.
            if selection[0]["speech_backend"] == self.model_meta.get("speech_backend"):
                for key in ("voices", "default_voice"):
                    selection[0][key] = self.model_meta[key]
            else:
                self.voice = selection[0].get("default_voice") or "default"
            self.model_meta, self.tts_model, self._tts_available = selection
            include_video = (
                bool(obj["include_video"])
                if "include_video" in obj and obj["include_video"] is not None
                else self.video_enabled
            )
            thinking = (
                bool(obj["thinking"])
                if "thinking" in obj and obj["thinking"] is not None
                else self.thinking
            )
            tools_enabled = (
                bool(obj["tools"])
                if "tools" in obj and obj["tools"] is not None
                else self.tools_enabled
            )
            video_gen = self._media_clear_gen
            frames: list[dict] = []
            if include_video and self.video_enabled and self._video_ring:
                fresh = [
                    f for f in self._video_ring
                    if f["seq"] != self._last_consumed_video_seq
                ]
                frames = fresh[-MAX_ACTIVE_TURN_FRAMES:]
                self._video_ring.clear()
                if frames:
                    self._last_consumed_video_seq = frames[-1]["seq"]
            if not text and not pcm and not frames:
                self._send_json({
                    "type": "turn.error",
                    "epoch": self.epoch,
                    **correlation,
                    "code": "empty_input",
                    "message": "commit requires audio, video frames, or text",
                })
                return

            self.epoch += 1
            turn = _TurnContext(
                epoch=self.epoch,
                commit_id=commit_id,
                tts_model=self.tts_model,
                voice=self.voice,
                tts_available=self.tts_available,
                model=self.model,
                thinking=thinking,
                tools_enabled=tools_enabled,
                text=text,
                pcm=pcm,
                frames=frames,
                include_video=include_video,
                video_gen=video_gen,
                commit_received=commit_received,
            )
            if stats is not None:
                turn.telemetry.update(audio_rms=round(stats["rms"], 4),
                                      audio_peak=round(stats["peak"], 4),
                                      audio_voiced_ms=stats["voiced_ms"])
            turn.audio_stats = stats
            turn.speech_backend = self.model_meta.get("speech_backend", (self.node, turn.tts_model))
            turn.stream_pcm = self.model_meta.get("speech_streaming") is not False
            self._active_turn = turn
            self._inflight_turns[turn.epoch] = turn
            t = threading.Thread(
                target=self._run_turn,
                args=(turn,),
                name=f"chatd-call-turn-{self.id[-6:]}-{turn.epoch}",
                daemon=True,
            )
            self._turn_thread = t
            t.start()

    def _turn_is_current_locked(self, turn: _TurnContext) -> bool:
        return (
            not self.ended
            and not turn.cancel_event.is_set()
            and self.epoch == turn.wire_epoch
            and self._active_turn is turn
        )

    # ------------------------------------------------------------------ durable turn persistence
    def _begin_turn_messages(
        self,
        conv,
        turn: _TurnContext,
        user_display: str,
    ) -> tuple[list[dict], str, str] | None:
        """Atomically insert user message + placeholder assistant message (`status='streaming'`)
        and initial `call_turns` row inside one SQLite write transaction.
        Returns `None` without modifying the DB if `turn` was cancelled or superseded."""
        with self.lock:
            if not self._turn_is_current_locked(turn):
                return None

        with conv.lock:
            with self.svc.store.tx() as db:
                with self.lock:
                    if not self._turn_is_current_locked(turn):
                        return None
                    row = db.execute(
                        "SELECT * FROM conversations WHERE id = ? AND deleted IS NULL",
                        (self.conversation_id,),
                    ).fetchone()
                    if row is None:
                        raise RuntimeError("conversation no longer exists")
                    head_before = row["head_id"]
                    u_now = now_ms()
                    um = {
                        "id": ulid(),
                        "role": "user",
                        "created": u_now,
                        "parent_id": head_before,
                        "run_id": None,
                        "status": "done",
                        "parts": [{"type": "text", "text": user_display}],
                        "attachments": None,
                        "stats": None,
                        "client_msg_id": None,
                    }
                    db.execute(
                        "INSERT INTO messages (id, conversation_id, parent_id, role, created, "
                        "status, parts, attachments, run_id, client_msg_id) VALUES "
                        "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            um["id"], self.conversation_id, head_before, "user", u_now, "done",
                            dumps(um["parts"]), None, None, None,
                        ),
                    )
                    db.execute(
                        "UPDATE conversations SET head_id = ?, updated = ? WHERE id = ?",
                        (um["id"], u_now, self.conversation_id),
                    )
                    # Pre-insert placeholder assistant row so any newer turn chains off it
                    # and late finalization of this turn can never drop or rewind newer history.
                    a_now = now_ms()
                    asst_mid = ulid()
                    db.execute(
                        "INSERT INTO messages (id, conversation_id, parent_id, role, created, "
                        "status, parts, attachments, run_id, client_msg_id) VALUES "
                        "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            asst_mid, self.conversation_id, um["id"], "assistant", a_now,
                            "streaming", dumps([]), None, None, None,
                        ),
                    )
                    cur = db.execute(
                        "SELECT head_id FROM conversations WHERE id = ?",
                        (self.conversation_id,),
                    ).fetchone()
                    if cur is not None and cur["head_id"] == um["id"]:
                        db.execute(
                            "UPDATE conversations SET head_id = ?, updated = ? WHERE id = ?",
                            (asst_mid, a_now, self.conversation_id),
                        )
                    db.execute(
                        "INSERT INTO call_turns (id, call_id, conversation_id, epoch, "
                        "user_message_id, assistant_message_id, started, status) VALUES "
                        "(?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            turn.id, self.id, self.conversation_id, turn.epoch,
                            um["id"], asst_mid, turn.started_ms, "running",
                        ),
                    )

            turn.user_message_id = um["id"]
            turn.assistant_message_id = asst_mid
            turn.expected_parent_id = um["id"]
            branch_before, msgs_map = self.svc._branch(conv, head_before)
            if turn.text:
                self.svc._title_from(conv, row, turn.text)
            self.svc.emit(
                conv,
                {
                    "type": "message.created",
                    "message": self.svc._wire_message(um, self.svc._children(msgs_map)),
                },
            )
            return branch_before, um["id"], asst_mid

    def _persist_turn_assistant(
        self,
        conv,
        turn: _TurnContext,
        parts: list[dict],
        msg_status: str,
        *,
        stats: dict | None = None,
    ) -> str | None:
        """Finalize this turn's assistant message in place inside a SQLite write transaction.
        Never rewinds `conversations.head_id` if a newer turn has already advanced the branch."""
        final_parts = parts if parts else [{"type": "text", "text": ""}]
        if hasattr(turn, "location_epoch"):
            final_parts = location.redact(final_parts, turn.location_numbers)
        user_mid = turn.user_message_id
        asst_mid = turn.assistant_message_id
        ended_at = now_ms()
        is_current_head = False
        stats_json = dumps(stats) if stats is not None else None

        with conv.lock:
            with self.svc.store.tx() as db:
                cur_row = db.execute(
                    "SELECT head_id FROM conversations WHERE id = ?",
                    (self.conversation_id,),
                ).fetchone()
                cur_head = cur_row["head_id"] if cur_row is not None else None
                if asst_mid is not None:
                    db.execute(
                        "UPDATE messages SET status = ?, parts = ?, stats = ? WHERE id = ?",
                        (msg_status, dumps(final_parts), stats_json, asst_mid),
                    )
                    if cur_head == user_mid:
                        db.execute(
                            "UPDATE conversations SET head_id = ?, updated = ? WHERE id = ?",
                            (asst_mid, ended_at, self.conversation_id),
                        )
                        is_current_head = True
                    elif cur_head == asst_mid:
                        db.execute(
                            "UPDATE conversations SET updated = ? WHERE id = ?",
                            (ended_at, self.conversation_id),
                        )
                        is_current_head = True
                else:
                    asst_mid = ulid()
                    db.execute(
                        "INSERT INTO messages (id, conversation_id, parent_id, role, created, "
                        "status, parts, attachments, run_id, client_msg_id, stats) VALUES "
                        "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            asst_mid, self.conversation_id, user_mid, "assistant", ended_at,
                            msg_status, dumps(final_parts), None, None, None, stats_json,
                        ),
                    )
                    if cur_head == user_mid:
                        db.execute(
                            "UPDATE conversations SET head_id = ?, updated = ? WHERE id = ?",
                            (asst_mid, ended_at, self.conversation_id),
                        )
                        is_current_head = True

            msgs_map = self.svc._messages(self.conversation_id)
            am = msgs_map.get(asst_mid)
            if am is not None and is_current_head:
                self.svc.emit(
                    conv,
                    {
                        "type": "message.created",
                        "message": self.svc._wire_message(am, self.svc._children(msgs_map)),
                    },
                )
            row_after = self.svc._row(self.conversation_id)
            branch_after, _ = self.svc._branch(conv, row_after["head_id"])
            self.svc.summary_changed(
                conv,
                status=self.svc._status(conv, branch_after),
                updated_at=iso(ended_at),
            )
        return asst_mid

    # ------------------------------------------------------------------ turn execution loop
    def _finish_unstarted_turn(self, turn: _TurnContext, *, interrupted: bool) -> None:
        """Close the wire transaction even if no user or assistant row was created."""
        telemetry = turn.finish_telemetry()
        with self.lock:
            current = self._active_turn is turn
            if current:
                self._active_turn = None
            if self.ended:
                return
        if not interrupted:
            code, message = _call_error()
            self._send_json({"type": "turn.error", **turn.wire_identity(),
                             "code": code, "message": message})
        self._send_json({
            "type": "turn.done", **turn.wire_identity(),
            "status": "interrupted" if interrupted else "error",
            "assistant_message_id": turn.assistant_message_id,
            "text": "", "reasoning": "", "tool_calls": [],
            "interrupted": interrupted, "ttfa_ms": None, "tts_rtf": None,
            "telemetry": telemetry, "ttft_ms": None,
        })
        if current and not interrupted:
            self._emit_state("error", turn.wire_epoch, detail=message)

    def _run_turn(self, turn: _TurnContext) -> None:
        try:
            self._run_turn_inner(turn)
        except Exception as exc:                                    # noqa: BLE001
            self.svc.log(f"[call] {self.id} turn {turn.id} failed: {type(exc).__name__}")
            if not turn.finalized:
                self._finish_unstarted_turn(turn, interrupted=turn.cancel_event.is_set())
        finally:
            if turn.assistant_message_id is not None and not turn.finalized:
                try:
                    conv = self.svc.conv(self.conversation_id)
                    self._persist_turn_assistant(
                        conv,
                        turn,
                        [{"type": "error", "message": "turn failed unexpectedly", "retryable": True}],
                        "error",
                    )
                except Exception:                                   # noqa: BLE001
                    pass
                try:
                    self.svc.store.run(
                        "UPDATE call_turns SET ended = ?, status = 'error', stats = ? "
                        "WHERE id = ? AND status = 'running'",
                        (now_ms(), dumps({"telemetry": turn.finish_telemetry()}), turn.id),
                    )
                except Exception:                                   # noqa: BLE001
                    pass
            if self.ended:
                self._save_totals()
            with self.lock:
                if self._inflight_turns.get(turn.epoch) is turn:
                    self._inflight_turns.pop(turn.epoch, None)
                if self._active_turn is turn:
                    self._active_turn = None
                self.manager.memory.notify_activity(self)

    def _run_turn_inner(self, turn: _TurnContext) -> None:
        conv = self.svc.conv(self.conversation_id)
        has_audio = bool(turn.pcm)
        audio_allowed = self.modalities.get("audio_in") is not False and self.model_meta.get("audio_in") is not False
        frames_attached = len(turn.frames)

        # 1. Persist user message + placeholder assistant message cleanly
        if turn.text:
            user_display = turn.text
        elif has_audio and frames_attached:
            user_display = "[Video + Voice turn]"
        elif has_audio:
            user_display = "[Voice turn]"
        else:
            user_display = "[Video turn]"

        started = self._begin_turn_messages(conv, turn, user_display)
        if started is None:
            self._finish_unstarted_turn(turn, interrupted=True)
            return
        branch_before, user_mid, _placeholder_asst_mid = started

        all_parts: list[dict] = []
        full_text_chunks: list[str] = []
        full_reasoning_chunks: list[str] = []
        tool_call_summaries: list[dict] = []
        active_b64_frames: list[str] = []
        error_code: str | None = None
        error_message: str | None = None

        try:
            self._send_json({
                "type": "turn.start",
                **turn.wire_identity(),
                "user_message_id": user_mid,
                "has_audio": has_audio,
                "frames_attached": frames_attached,
            })

            # 2. Resolve tools & build sliding multimodal context window
            settings = self.svc.settings_of(self.conversation_id)
            model_info = self._model_info()
            active_tools = (
                self._voice_tools(settings, model_info)
                if turn.tools_enabled
                else []
            )
            tools_by_name = {t.name: t for t in active_tools}
            original_schemas = [t.openai() for t in active_tools]
            tool_schemas = [_compact_call_schema(schema) for schema in original_schemas] or None
            turn.mark("tools_resolved_ms")
            if tool_schemas:
                turn.telemetry.update(tool_schema_count=len(tool_schemas),
                                      tool_schema_original_bytes=len(dumps(original_schemas).encode()),
                                      tool_schema_bytes=len(dumps(tool_schemas).encode()))

            messages, active_b64_frames = self._build_messages(
                branch_before,
                turn,
                settings=settings,
                model_info=model_info,
                tool_names=[t.name for t in active_tools],
            )

            point = self._location(turn, request=False)
            point_epoch = getattr(turn, "location_epoch", None)
            turn_start = len(messages)
            shared_results = {}
            # 3. Multi-step LLM streaming + tool-calling loop
            for step in range(1, MAX_CALL_TOOL_STEPS + 1):
                if turn.cancel_event.is_set() or self.ended:
                    break

                # Revalidate video capture generation across request build & encode so a
                # media.clear(video=True) arriving before or during encoding never dispatches
                # cleared images.
                while True:
                    with self.lock:
                        gen_before = self._media_clear_gen
                    if gen_before != turn.video_gen:
                        _strip_invalidated_images(messages)
                    req_body = self._build_request_body(
                        turn=turn,
                        messages=messages,
                        settings=settings,
                        model_info=model_info,
                        tool_schemas=tool_schemas,
                    )
                    loc_epoch = self._location_epoch
                    private = hasattr(turn, "location_epoch")
                    if point_epoch == loc_epoch and point["available"] and time.monotonic() < self._fix_until:
                        req_body = location.attach(req_body, point)
                    if private:
                        # Keep the prefix intact on revocation. Never replay a result from
                        # a previous grant, even when sharing is re-enabled in this turn.
                        outbound = list(req_body["messages"])
                        if turn.location_epoch != loc_epoch:
                            outbound[turn_start:] = location.redact(
                                outbound[turn_start:], turn.location_numbers)
                        for index, (generation, content) in shared_results.items():
                            if generation == loc_epoch:
                                outbound[index] = dict(outbound[index], content=content)
                        req_body["messages"] = outbound
                    encoded_body = render.encode(req_body)
                    with self.lock:
                        if loc_epoch != self._location_epoch:
                            continue
                        if self._media_clear_gen == gen_before or gen_before != turn.video_gen:
                            break
                req_headers = render.headers(self.conversation_id)
                if private:
                    req_headers.update(location.PRIVATE)
                if step == 1:
                    # Measure the actual first payload after media generation revalidation.
                    for message in messages:
                        parts = message.get("content")
                        if isinstance(parts, list):
                            key = "current_images" if message is messages[-1] else "prior_images"
                            turn.telemetry[key] += sum(p.get("type") == "image_url" for p in parts)

                def _on_llm_open(conn) -> None:
                    with turn.lock:
                        turn.llm_conn = conn
                        should_shut = turn.cancel_event.is_set() or self.ended
                    if should_shut:
                        engine_mod.shut(conn)

                try:
                    turn.mark("engine_request_started_ms")
                    call = self.svc.engine.stream(
                        encoded_body, req_headers, opened=_on_llm_open
                    )
                except engine_mod.EngineError as exc:
                    if turn.cancel_event.is_set() or self.ended:
                        break
                    self.svc.log(f"[call] {self.id} HTTP {exc.status} " +
                                 ("private turn" if private else str(exc)))
                    error_code, error_message = _call_error(exc.code or exc.kind, exc.status)
                    break

                with turn.lock:
                    turn.llm_call = call
                    should_close = turn.cancel_event.is_set() or self.ended
                if should_close:
                    call.close()
                    break

                chunker = ClauseChunker()
                splitter = _ThinkSplitter()
                step_text_chunks: list[str] = []
                step_reasoning_chunks: list[str] = []
                step_tcs: dict[int, dict] = {}
                emitted_spoken_clause = False
                in_thinking_state = False
                saw_done = False
                finish_reason: str | None = None
                tokens: dict = {}
                timings: dict = {}

                try:
                    for ev_kind, obj in call.events():
                        if turn.cancel_event.is_set() or self.ended:
                            break
                        if ev_kind == "done":
                            saw_done = True
                            break
                        if ev_kind == "end":
                            break
                        if ev_kind == "broken":
                            if not turn.cancel_event.is_set() and not self.ended:
                                error_code = "stream_broken"
                                error_message = "model stream ended unexpectedly"
                            break
                        if ev_kind != "data" or not isinstance(obj, dict):
                            continue
                        if obj.get("usage") or obj.get("timings"):
                            _read_usage(obj, tokens, timings)
                        if obj.get("error") and not obj.get("choices"):
                            err = obj["error"]
                            self.svc.log(f"[call] {self.id} stream error " +
                                         ("private turn" if private else str(err)[:500]))
                            fields = err if isinstance(err, dict) else {}
                            error_code, error_message = _call_error(
                                fields.get("code") or fields.get("type"), fields.get("status"))
                            break

                        for ch in obj.get("choices") or []:
                            if not isinstance(ch, dict):
                                continue
                            fr = ch.get("finish_reason")
                            if isinstance(fr, str) and fr:
                                finish_reason = fr
                            delta = ch.get("delta") or {}

                            r = delta.get("reasoning_content") or delta.get("reasoning")
                            if isinstance(r, str) and r:
                                turn.mark("first_reasoning_token_ms")
                                if not in_thinking_state:
                                    in_thinking_state = True
                                    turn.speaking_emitted = False
                                    self._emit_state("thinking", turn.wire_epoch)
                                step_reasoning_chunks.append(r)
                                full_reasoning_chunks.append(r)
                                self._send_json({
                                    "type": "thinking.delta",
                                    "epoch": turn.wire_epoch,
                                    "text": r,
                                })

                            c = delta.get("content")
                            if isinstance(c, str) and c:
                                for piece_kind, piece in splitter.feed(c):
                                    if piece_kind == "thinking":
                                        turn.mark("first_reasoning_token_ms")
                                        if not in_thinking_state:
                                            in_thinking_state = True
                                            turn.speaking_emitted = False
                                            self._emit_state("thinking", turn.wire_epoch)
                                        step_reasoning_chunks.append(piece)
                                        full_reasoning_chunks.append(piece)
                                        self._send_json({
                                            "type": "thinking.delta",
                                            "epoch": turn.wire_epoch,
                                            "text": piece,
                                        })
                                    else:
                                        turn.mark("first_content_token_ms")
                                        step_text_chunks.append(piece)
                                        full_text_chunks.append(piece)
                                        self._send_json({
                                            "type": "assistant.delta",
                                            "epoch": turn.wire_epoch,
                                            "text": piece,
                                        })
                                        for clause in chunker.feed(piece):
                                            emitted_spoken_clause = True
                                            self._enqueue_tts(turn, clause)

                            for tc in delta.get("tool_calls") or []:
                                if isinstance(tc, dict):
                                    self._accum_tool_delta(step_tcs, tc)
                finally:
                    # Count each request once even if the engine repeats its usage snapshot.
                    for key, value in tokens.items():
                        turn.telemetry[key] = (turn.telemetry[key] or 0) + value
                    if timings:
                        if step == 1:
                            turn.telemetry["timings"] = timings
                        else:
                            turn.telemetry.setdefault("step_timings", {})[str(step)] = timings
                    call.close()
                    with turn.lock:
                        if turn.llm_call is call:
                            turn.llm_call = None
                        turn.llm_conn = None

                if turn.cancel_event.is_set() or self.ended or error_message is not None:
                    partial_reasoning = "".join(step_reasoning_chunks)
                    partial_text = "".join(step_text_chunks)
                    if partial_reasoning:
                        all_parts.append({
                            "type": "thinking",
                            "text": partial_reasoning,
                            "tokens": None,
                            "done": True,
                            "step": step,
                        })
                    if partial_text:
                        all_parts.append({"type": "text", "text": partial_text, "step": step})
                    break

                # Guard against incomplete or truncated streams before dispatching any tool calls
                stream_clean = saw_done or (finish_reason in ("stop", "tool_calls"))
                bad_tool_finish = bool(
                    step_tcs and finish_reason not in (None, "tool_calls", "stop")
                )
                if finish_reason == "length" or not stream_clean or bad_tool_finish:
                    partial_reasoning = "".join(step_reasoning_chunks)
                    partial_text = "".join(step_text_chunks)
                    if partial_reasoning:
                        all_parts.append({
                            "type": "thinking",
                            "text": partial_reasoning,
                            "tokens": None,
                            "done": True,
                            "step": step,
                        })
                    if partial_text:
                        all_parts.append({"type": "text", "text": partial_text, "step": step})
                    error_code = "truncated_stream"
                    if finish_reason == "length":
                        error_message = "model response was truncated at the token limit"
                    else:
                        error_message = "model stream ended before completion"
                    break

                # Flush carry from splitter and chunker at end of this LLM step
                for piece_kind, piece in splitter.flush():
                    turn.mark("first_reasoning_token_ms" if piece_kind == "thinking" else "first_content_token_ms")
                    if piece_kind == "thinking":
                        step_reasoning_chunks.append(piece)
                        full_reasoning_chunks.append(piece)
                        self._send_json({
                            "type": "thinking.delta",
                            "epoch": turn.wire_epoch,
                            "text": piece,
                        })
                    else:
                        step_text_chunks.append(piece)
                        full_text_chunks.append(piece)
                        self._send_json({
                            "type": "assistant.delta",
                            "epoch": turn.wire_epoch,
                            "text": piece,
                        })
                        for clause in chunker.feed(piece):
                            emitted_spoken_clause = True
                            self._enqueue_tts(turn, clause)

                for clause in chunker.flush():
                    emitted_spoken_clause = True
                    self._enqueue_tts(turn, clause)

                step_reasoning = "".join(step_reasoning_chunks)
                step_text = "".join(step_text_chunks)
                if step_reasoning:
                    all_parts.append({
                        "type": "thinking",
                        "text": step_reasoning,
                        "tokens": None,
                        "done": True,
                        "step": step,
                    })
                if step_text:
                    all_parts.append({"type": "text", "text": step_text, "step": step})

                if not step_tcs:
                    break

                if step >= MAX_CALL_TOOL_STEPS:
                    error_code = "tool_step_limit"
                    error_message = (
                        f"reached maximum of {MAX_CALL_TOOL_STEPS} tool steps in one call turn"
                    )
                    all_parts.append({
                        "type": "error",
                        "message": error_message,
                        "retryable": False,
                    })
                    break

                # Execute accumulated tool calls for this step
                ordered_tcs = [step_tcs[k] for k in sorted(step_tcs)]
                parsed_calls: list[tuple[dict, dict | None, str]] = []
                for tc in ordered_tcs:
                    name = tc["name"]
                    raw_args = tc["arguments"]
                    try:
                        parsed = tools_mod.parse_args(raw_args)
                        label = tools_mod.summary(name, parsed)
                    except ToolError:
                        parsed = None
                        label = name
                    parsed_calls.append((tc, parsed, label))
                    self._send_json({
                        "type": "tool.call",
                        "epoch": turn.wire_epoch,
                        "call_id": tc["id"],
                        "name": name,
                        "label": label,
                        "arguments": raw_args,
                    })

                turn.speaking_emitted = False
                self._emit_state(
                    "tool_running",
                    turn.wire_epoch,
                    detail=parsed_calls[0][2] if parsed_calls else None,
                )

                # Speak-while-working continuity cue if the model called tools silently
                if (
                    self.speak_tool_cues
                    and turn.tts_available
                    and not emitted_spoken_clause
                    and parsed_calls
                ):
                    cue = spoken_tool_cue(parsed_calls[0][0]["name"], parsed_calls[0][1])
                    self._enqueue_tts(turn, cue)

                step_results = self._execute_tool_calls(
                    conv=conv,
                    turn=turn,
                    step=step,
                    parsed_calls=parsed_calls,
                    tools_by_name=tools_by_name,
                    settings=settings,
                )

                for rec in step_results:
                    all_parts.append(rec["part"])
                    tool_call_summaries.append({
                        "call_id": rec["id"],
                        "name": rec["name"],
                        "status": rec["status"],
                        "summary": rec["summary"],
                    })
                    self._send_json({
                        "type": "tool.result",
                        "epoch": turn.wire_epoch,
                        "call_id": rec["id"],
                        "name": rec["name"],
                        "status": rec["status"],
                        "summary": rec["summary"],
                    })

                if turn.cancel_event.is_set() or self.ended:
                    break

                # Append assistant tool_calls + tool responses for next LLM step
                asst_msg: dict = {
                    "role": "assistant",
                    "content": step_text,
                    "tool_calls": [
                        {
                            "id": tc["id"],
                            "type": "function",
                            "function": {"name": tc["name"], "arguments": tc["arguments"]},
                        }
                        for tc in ordered_tcs
                    ],
                }
                if step_reasoning:
                    asst_msg["reasoning_content"] = step_reasoning
                messages.append(asst_msg)
                for rec in step_results:
                    content = rec["model_content"]
                    if rec["name"] == "get_client_location" and rec["summary"] == location.REDACTED:
                        shared_results[len(messages)] = (turn.location_epoch, content)
                        content = location.REDACTED
                    messages.append({"role": "tool", "tool_call_id": rec["id"], "content": content})
                if step_text:
                    full_text_chunks.append("\n")

        except Exception as exc:                                    # noqa: BLE001
            if not turn.cancel_event.is_set() and not self.ended:
                self.svc.log(f"[call] {self.id} turn {turn.id} failed: {type(exc).__name__}")
                error_code, error_message = _call_error(status=0 if isinstance(exc, OSError) else None)

        # 4. Wait for queued TTS playback frames to finish streaming (unless cancelled/errored)
        interrupted = turn.cancel_event.is_set() or self.ended
        if not interrupted and error_message is None and turn.tts_queued and not turn.tts_aborted:
            self._tts_queue.put((turn.wire_epoch, "done", (turn, turn.tts_done_event)))
            finished = turn.tts_done_event.wait(timeout=self.TTS_WAIT_TIMEOUT_S)
            interrupted = turn.cancel_event.is_set() or self.ended
            if not finished and not interrupted:
                turn.telemetry["cancel_origin"] = "timeout"
                error_code = "tts_timeout"
                error_message = "TTS synthesis timed out"
                turn.tts_error = error_message
                self._abort_turn_tts(turn, bump_epoch=True)
        elif error_message is not None and not interrupted:
            self._abort_turn_tts(turn, bump_epoch=True)

        # 5. Persist assistant message in place & update call_turns (never rewinding head_id)
        full_text = "".join(full_text_chunks).strip()
        full_reasoning = "".join(full_reasoning_chunks).strip()
        tts_error = turn.tts_error

        if interrupted and not all_parts and (full_text or full_reasoning):
            if full_reasoning:
                all_parts.append({
                    "type": "thinking",
                    "text": full_reasoning,
                    "tokens": None,
                    "done": True,
                    "step": 1,
                })
            if full_text:
                all_parts.append({"type": "text", "text": full_text, "step": 1})

        if error_message is not None and not any(p.get("type") == "error" for p in all_parts):
            all_parts.append({"type": "error", "message": error_message, "retryable": True})

        msg_status = (
            "stopped"
            if interrupted
            else ("error" if (error_message or (tts_error and not full_text)) else "done")
        )
        asst_mid = self._persist_turn_assistant(conv, turn, all_parts, msg_status)

        if interrupted:
            turn_status = "interrupted"
        elif error_code == "tts_timeout" and full_text:
            turn_status = "partial"
        elif error_message is not None:
            turn_status = "error"
        elif tts_error is not None:
            turn_status = "partial" if full_text else "error"
        else:
            turn_status = "completed"

        ended_at = now_ms()
        telemetry = turn.finish_telemetry()
        turn_stats = {
            "telemetry": telemetry,
            "model": turn.model,
            "has_audio": has_audio,
            "frames_attached": frames_attached,
            "thinking": turn.thinking,
            "tools_enabled": turn.tools_enabled,
            "duration_ms": int((time.monotonic() - turn.started_mono) * 1000),
            "error": error_message,
            "tts_error": tts_error,
        }
        self.svc.store.run(
            "UPDATE call_turns SET assistant_message_id = ?, ended = ?, status = ?, ttfa_ms = ?, "
            "tts_rtf = ?, tool_calls_count = ?, interrupted = ?, stats = ? WHERE id = ?",
            (
                asst_mid,
                ended_at,
                turn_status,
                turn.ttfa_ms,
                turn.tts_rtf,
                len(tool_call_summaries),
                1 if interrupted else 0,
                dumps(turn_stats),
                turn.id,
            ),
        )
        turn.finalized = True

        with self.lock:
            still_current = (self._active_turn is turn)
            if still_current:
                if (MAX_PRIOR_TURN_FRAMES and turn_status == "completed" and active_b64_frames
                        and self._media_clear_gen == turn.video_gen and not self.ended
                        and not turn.cancel_event.is_set()):
                    self._recent_turn_frames.append((user_mid, active_b64_frames[-1]))
                self._active_turn = None
            cur_epoch = self.epoch

        if error_message is not None and not interrupted:
            self._send_json({
                "type": "turn.error",
                **turn.wire_identity(),
                "code": error_code or "engine_error",
                "message": error_message,
            })

        turn_done_ev: dict = {
            "type": "turn.done",
            "telemetry": telemetry,
            "ttft_ms": min((v for v in (telemetry["first_reasoning_token_ms"],
                                        telemetry["first_content_token_ms"]) if v is not None), default=None),
            "status": turn_status,
            **turn.wire_identity(),
            "assistant_message_id": asst_mid,
            "text": full_text,
            "reasoning": full_reasoning,
            "tool_calls": tool_call_summaries,
            "interrupted": interrupted,
            "ttfa_ms": turn.ttfa_ms,
            "tts_rtf": turn.tts_rtf,
        }
        if tts_error is not None:
            turn_done_ev["tts_error"] = tts_error
        self._send_json(turn_done_ev)
        if still_current and not interrupted and cur_epoch == turn.wire_epoch:
            self._emit_state("error" if error_message else "listening", cur_epoch, detail=error_message)
        if turn_status == "completed" and turn.pcm and not turn.text and audio_allowed:
            self.manager.memory.enqueue(self, turn)

    # ------------------------------------------------------------------ request builders
    def _build_messages(
        self,
        branch_before: list[dict],
        turn: _TurnState,
        *,
        settings: dict,
        model_info: dict,
        tool_names: list[str],
    ) -> tuple[list[dict], list[str]]:
        mods = self.modalities
        if mods.get("vision") is False or self.model_meta.get("vision") is False:
            vision_ok = False
        else:
            vision_ok = bool(
                mods.get("vision")
                or model_info.get("vision")
                or self.model_meta.get("is_omni")
            )
        audio_in_ok = (
            mods.get("audio_in") is not False
            and self.model_meta.get("audio_in") is not False
        )

        with self.lock:
            frames_valid = (self._media_clear_gen == turn.video_gen)
            prior_frames_list = list(self._recent_turn_frames)

        active_b64_frames = (
            [base64.b64encode(_cap_call_frame_jpeg(f["jpeg"])).decode("ascii") for f in turn.frames[:MAX_ACTIVE_TURN_FRAMES]]
            if (vision_ok and turn.include_video and turn.frames and frames_valid)
            else []
        )

        # Resolve optional conversation system prompt / preset
        base_prompt = None
        if settings.get("prompt_id") and hasattr(self.svc, "prompt_text"):
            try:
                base_prompt = self.svc.prompt_text(settings.get("prompt_id"))
            except Exception:                                       # noqa: BLE001
                base_prompt = None

        # Keep the live-call system prompt invariant across turns (based on call capabilities
        # rather than per-turn frame/audio presence) so KV prefix caches hit even with tools on.
        sys_text = _voice_system_prompt(
            has_video=bool(vision_ok),
            has_audio=bool(audio_in_ok),
            tools_enabled=turn.tools_enabled,
            tool_names=tool_names,
            base_prompt=base_prompt,
        )
        messages: list[dict] = [{"role": "system", "content": sys_text}]

        # Prior visual keyframes budget: leave room for active turn frames within MAX_CALL_IMAGES
        prior_budget = max(0, MAX_CALL_IMAGES - len(active_b64_frames)) if (vision_ok and turn.include_video) else 0
        prior_map = dict(prior_frames_list[-prior_budget:]) if prior_budget > 0 else {}

        # Recent branch text history (no historical audio blobs!)
        for m in branch_before[-MAX_HISTORY_MESSAGES:]:
            role = m.get("role")
            if role == "user":
                txt = render.text_of(m.get("parts") or []).strip()
                prior_b64 = prior_map.get(m.get("id"))
                if prior_b64:
                    messages.append({
                        "role": "user",
                        "content": [
                            {"type": "text", "text": txt or "[Prior video turn]"},
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:image/jpeg;base64,{prior_b64}"},
                            },
                        ],
                    })
                elif txt:
                    messages.append({"role": "user", "content": txt})
            elif role == "assistant":
                txt = render.text_of(m.get("parts") or []).strip()
                tool_notes = []
                for p in m.get("parts") or []:
                    if p.get("type") == "tool_call":
                        tname = p.get("name") or "tool"
                        st = p.get("status") or "done"
                        out = ((p.get("output") or {}).get("content") or "").strip()
                        snippet = out[:160].replace("\n", " ")
                        tool_notes.append(f"[{tname} ({st}): {snippet}]" if snippet else f"[{tname}: {st}]")
                combined = txt
                if tool_notes and not combined:
                    combined = " ".join(tool_notes)
                if combined:
                    messages.append({"role": "assistant", "content": combined})

        # Put speech before visual context. Keep the original PCM for memory's own gate.
        attach_audio = bool(audio_in_ok and turn.pcm)
        user_parts: list[dict] = []
        if turn.text:
            user_parts.append({"type": "text", "text": turn.text})
        elif not attach_audio:
            if turn.pcm:
                cue = "Audio unavailable. Ask the user to repeat in text."
            elif active_b64_frames:
                cue = "Describe or respond to the attached live video frame(s)."
            else:
                cue = "[Media input omitted: unsupported by selected model]"
            user_parts.append({"type": "text", "text": cue})

        if attach_audio:
            pcm = normalize_quiet_pcm16(turn.pcm, stats=turn.audio_stats) if not turn.text else turn.pcm
            wav_bytes = pcm16_to_wav(pcm, sample_rate=MIC_SAMPLE_RATE, channels=1)
            wav_b64 = base64.b64encode(wav_bytes).decode("ascii")
            user_parts.append({
                "type": "input_audio",
                "input_audio": {"data": wav_b64, "format": "wav"},
            })

        for b64 in active_b64_frames:
            user_parts.append({
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
            })

        if len(user_parts) == 1 and user_parts[0]["type"] == "text":
            messages.append({"role": "user", "content": user_parts[0]["text"]})
        else:
            messages.append({"role": "user", "content": user_parts})

        # Final hard safety invariant: images <= 6, audios <= 1 (active turn only)
        messages = enforce_multimodal_limits(
            messages, max_images=MAX_CALL_IMAGES, max_audios=MAX_CALL_AUDIOS
        )
        return messages, active_b64_frames

    def _build_request_body(
        self,
        *,
        turn: _TurnState,
        messages: list[dict],
        settings: dict,
        model_info: dict,
        tool_schemas: list[dict] | None,
    ) -> dict:
        body: dict = {
            "model": turn.model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if turn.tools_enabled and tool_schemas:
            body["tools"] = tool_schemas
            body["parallel_tool_calls"] = True

        effort_off = model_info.get("effort_off")
        levels = model_info.get("effort_levels") or []
        if turn.thinking:
            body["chat_template_kwargs"] = {"enable_thinking": True}
            body["reasoning_effort"] = render.nearest_effort("low", levels)
        else:
            if effort_off:
                body["reasoning_effort"] = effort_off
            else:
                body["chat_template_kwargs"] = {"enable_thinking": False}
        return body

    @staticmethod
    def _accum_tool_delta(step_tcs: dict[int, dict], tc: dict) -> None:
        idx = int(tc.get("index") or 0)
        fn = tc.get("function") or {}
        if idx not in step_tcs:
            call_id = str(tc.get("id") or "")
            if not _CALL_ID_RE.fullmatch(call_id) or set(call_id) == {"."}:
                call_id = f"call_{ulid()[-12:]}"
            step_tcs[idx] = {"id": call_id, "name": str(fn.get("name") or ""), "arguments": ""}
        entry = step_tcs[idx]
        if fn.get("name") and not entry["name"]:
            entry["name"] = str(fn["name"])
        args = fn.get("arguments")
        if isinstance(args, str) and args:
            entry["arguments"] += args

    # ------------------------------------------------------------------ real tool execution
    def _execute_tool_calls(
        self,
        *,
        conv,
        turn: _TurnState,
        step: int,
        parsed_calls: list[tuple[dict, dict | None, str]],
        tools_by_name: dict,
        settings: dict,
    ) -> list[dict]:
        jobs: list[tuple[int, dict, object, dict, str]] = []
        results_by_idx: dict[int, dict] = {}

        for idx, (tc, parsed, label) in enumerate(parsed_calls):
            name = tc["name"]
            tool = tools_by_name.get(name)
            if parsed is None:
                results_by_idx[idx] = self._tool_record(
                    tc, None, Result("Invalid JSON arguments for tool call.", is_error=True),
                    status="failed", step=step,
                )
                continue
            if tool is None:
                avail = ", ".join(sorted(tools_by_name)) or "none"
                results_by_idx[idx] = self._tool_record(
                    tc, None,
                    Result(f"The tool {name!r} is not available in this call. Available: {avail}.",
                           is_error=True),
                    status="failed", step=step,
                )
                continue
            try:
                tools_mod.validate_args(tool, parsed)
            except ToolError as exc:
                results_by_idx[idx] = self._tool_record(
                    tc, tool, Result(str(exc), is_error=True), status="failed", step=step
                )
                continue
            jobs.append((idx, tc, tool, parsed, label))

        # Group consecutive safe read-only / web_search non-sandbox calls for parallel execution
        i = 0
        while i < len(jobs):
            if turn.cancel_event.is_set() or self.ended:
                for idx, tc, tool, _, _ in jobs[i:]:
                    results_by_idx[idx] = self._tool_record(
                        tc, tool, Result("Cancelled by user.", is_error=True),
                        status="failed", step=step,
                    )
                break

            idx, tc, tool, args, label = jobs[i]
            group = [jobs[i]]
            if self._is_parallel_safe(tool):
                while i + len(group) < len(jobs) and len(group) < READ_PARALLEL:
                    nxt = jobs[i + len(group)]
                    if not self._is_parallel_safe(nxt[2]):
                        break
                    group.append(nxt)

            allowed = []
            for g_idx, g_tc, g_tool, g_args, g_label in group:
                verdict, note = self._permit_call_tool(turn, g_tc, g_tool, g_args, g_label, settings)
                if verdict == "allow":
                    allowed.append((g_idx, g_tc, g_tool, g_args))
                elif verdict == "deny":
                    results_by_idx[g_idx] = self._tool_record(
                        g_tc, g_tool, Result(note, is_error=True), status="denied", step=step
                    )
                else:
                    results_by_idx[g_idx] = self._tool_record(
                        g_tc, g_tool, Result("Cancelled.", is_error=True), status="failed", step=step
                    )

            if len(allowed) > 1:
                with ThreadPoolExecutor(max_workers=READ_PARALLEL) as pool:
                    futs = [
                        (g_idx, pool.submit(self._run_one_tool, conv, turn, step, g_tc, g_tool, g_args))
                        for g_idx, g_tc, g_tool, g_args in allowed
                    ]
                    for g_idx, fut in futs:
                        results_by_idx[g_idx] = fut.result()
            elif len(allowed) == 1:
                g_idx, g_tc, g_tool, g_args = allowed[0]
                results_by_idx[g_idx] = self._run_one_tool(conv, turn, step, g_tc, g_tool, g_args)

            i += len(group)

        return [results_by_idx[i] for i in range(len(parsed_calls))]

    @staticmethod
    def _is_parallel_safe(tool) -> bool:
        return (not tool.sandbox) and (tool.risk == "read" or tool.name == "web_search")

    def _permit_call_tool(
        self,
        turn: _TurnState,
        tc: dict,
        tool,
        args: dict,
        label: str,
        settings: dict,
    ) -> tuple[str, str]:
        verdict, _by = self.svc._decide(self.conversation_id, tool, args, settings)
        if verdict == "allow":
            return "allow", ""
        if verdict == "deny":
            return "deny", "A permission rule denies this call."
        if turn.cancel_event.is_set() or self.ended:
            return "cancel", ""

        # Ask inline over WebSocket and wait for permission.reply
        wait = {"event": threading.Event(), "decision": None}
        with self.lock:
            self._pending_perms[tc["id"]] = wait
        self._send_json({
            "type": "permission.request",
            "epoch": turn.wire_epoch,
            "id": tc["id"],
            "name": tool.name,
            "summary": label,
            "risk": tool.risk,
        })
        try:
            wait["event"].wait(timeout=PERMISSION_TIMEOUT_S)
        finally:
            with self.lock:
                self._pending_perms.pop(tc["id"], None)

        if turn.cancel_event.is_set() or self.ended:
            return "cancel", ""
        if wait["decision"] == "allow":
            return "allow", ""
        return "deny", "The user denied this call."

    def _run_one_tool(self, conv, turn: _TurnState, step: int, tc: dict, tool, args: dict) -> dict:
        started_iso = iso(now_ms())
        part_stub = {"id": tc["id"], "name": tool.name, "input": tc["arguments"]}
        run_shim = _CallToolRun(conv, turn.id, turn.cancel_event)
        run_shim.session = self
        run_shim.client_location = lambda: self._location(turn)
        ctx = _CallToolCtx(self.svc, run_shim, part_stub)
        try:
            res = tool.executor(ctx, args)
        except (ToolError, PathError, Unavailable, egress.Refused) as exc:
            res = Result(str(exc), is_error=True)
        except tools_mod.ChangedError:
            res = Result("The file changed meanwhile; read it again.", is_error=True)
        except FileNotFoundError:
            res = Result("No such file.", is_error=True)
        except Exception as exc:                                    # noqa: BLE001
            self.svc.log(f"[call] tool {tool.name} failed: {type(exc).__name__}")
            res = Result(f"The tool failed ({type(exc).__name__}).", is_error=True)
        status = "failed" if res.is_error else "done"
        return self._tool_record(tc, tool, res, status=status, step=step, started_at=started_iso,
                                 ctx=ctx)

    @staticmethod
    def _tool_record(
        tc: dict,
        tool,
        res: Result,
        *,
        status: str,
        step: int,
        started_at: str | None = None,
        ctx: _CallToolCtx | None = None,
    ) -> dict:
        content = res.content or ""
        model_text = (
            tools_mod.for_model(ctx, tc["id"], content)
            if ctx is not None and len(content) > tools_mod.MODEL_LIMIT_CHARS
            else content
        )
        if res.private_location:
            content = location.REDACTED
        ui_text, truncated = tools_mod.for_ui(content)
        ended_iso = iso(now_ms())
        part = {
            "type": "tool_call",
            "id": tc["id"],
            "name": tc["name"],
            "source": tool.source if tool is not None else {"kind": "builtin"},
            "risk": tool.risk if tool is not None else None,
            "input": tc["arguments"],
            "output": {
                "content": ui_text,
                "is_error": bool(res.is_error),
                "bytes": len(content.encode("utf-8")),
                "truncated": truncated,
            },
            "status": status,
            "started_at": started_at or ended_iso,
            "ended_at": ended_iso,
            "permission": None,
            "pane": res.pane,
            "step": step,
        }
        first_line = next((ln.strip() for ln in content.splitlines() if ln.strip()), "")
        summary = first_line[:240] if first_line else status
        return {
            "id": tc["id"],
            "name": tc["name"],
            "status": status,
            "summary": summary,
            "model_content": model_text or "(no output)",
            "part": part,
        }

    # ------------------------------------------------------------------ concurrent TTS worker
    def _speak_task(self, line):
        if bridge := self.duplex:
            # The notifier holds both the task and call locks. Keep socket I/O off them.
            threading.Thread(target=bridge.speak_update, args=(line,), daemon=True).start()
            return
        # A cancellable TTS clause without a model request or a synthetic chat turn.
        self.epoch += 1
        turn = _TurnContext(epoch=self.epoch, commit_id=None, model=self.model,
                            tts_model=self.tts_model, voice=self.voice, tts_available=self.tts_available,
                            thinking=False, tools_enabled=False, text="", pcm=b"", frames=[],
                            include_video=False)
        turn.notification = True
        turn.speech_backend = self.model_meta.get("speech_backend", (self.node, turn.tts_model))
        turn.stream_pcm = self.model_meta.get("speech_streaming") is not False
        self._inflight_turns[self.epoch] = turn
        self._enqueue_tts(turn, line)
        self._tts_queue.put((self.epoch, "done", (turn, turn.tts_done_event)))

    def _enqueue_tts(self, turn: _TurnContext, clause: str) -> None:
        if clause and turn.telemetry["first_clause_ready_ms"] is None:
            turn.mark("first_clause_ready_ms")
            turn.telemetry.update(first_clause_words=_spoken_units(clause), first_clause_chars=len(clause))
        if (
            not turn.tts_available
            or not clause
            or turn.cancel_event.is_set()
            or turn.tts_aborted
            or self.ended
        ):
            return
        self._ensure_tts_worker()
        turn.tts_queued = True
        turn.mark("tts_enqueued_ms")
        self._tts_queue.put((turn.wire_epoch, "clause", (turn, clause)))

    def _tts_loop(self) -> None:
        while True:
            item = self._tts_queue.get()
            epoch, kind, payload = item
            if kind == "stop":
                return
            if kind == "done":
                if isinstance(payload, tuple) and len(payload) == 2:
                    done_turn, done_ev = payload
                else:
                    done_turn, done_ev = self._active_turn, payload
                emit_end = False
                with self.lock:
                    same = (
                        self.epoch == epoch
                        and not self.ended
                        and done_turn is not None
                        and done_turn.wire_epoch == epoch
                        and not done_turn.tts_aborted
                        and done_turn.tts_started
                        and not done_turn.tts_ended
                    )
                    if same:
                        done_turn.tts_ended = True
                        if done_turn.tts_audio_s > 0:
                            done_turn.tts_rtf = round(
                                done_turn.tts_synth_s / done_turn.tts_audio_s, 3
                            )
                        emit_end = True
                if emit_end and done_turn is not None:
                    self._send_json({
                        "type": "tts.end",
                        "epoch": epoch,
                        "ttfa_ms": done_turn.ttfa_ms,
                        "rtf": done_turn.tts_rtf,
                    })
                if getattr(done_turn, "notification", False):
                    with self.lock:
                        self._inflight_turns.pop(epoch, None)
                    self._emit_state("listening", epoch)
                done_ev.set()
                continue
            if kind != "clause":
                continue

            turn, clause = payload
            with self.lock:
                stale = (
                    self.epoch != epoch
                    or turn.cancel_event.is_set()
                    or turn.tts_aborted
                    or self.ended
                )
            if stale:
                continue

            speech_text = _prepare_tts_clause(clause)
            if not speech_text:
                continue
            body: dict = {
                "model": turn.tts_model,
                "input": speech_text,
                "response_format": "wav",
            }
            if turn.voice:
                body["voice"] = turn.voice

            def _on_tts_open(conn) -> None:
                with turn.lock:
                    turn.tts_conn = conn
                    should_shut = (
                        self.epoch != epoch
                        or turn.cancel_event.is_set()
                        or turn.tts_aborted
                        or self.ended
                    )
                if should_shut:
                    engine_mod.shut(conn)

            t0 = time.monotonic()
            if turn.first_speech_request is None:
                turn.first_speech_request = t0
            received_pcm = False
            stream = None
            try:
                headers = {"x-session-id": render.session_id(self.conversation_id)}
                if turn.stream_pcm and turn.speech_backend not in self._wav_only:
                    try:
                        stream = self.svc.engine.speech(
                            dict(body, response_format="pcm", stream=True),
                            headers=headers, opened=_on_tts_open,
                        )
                    except engine_mod.EngineError as exc:
                        detail = f"{exc} {exc.code or ''} {exc.kind or ''}".lower()
                        unsupported = (exc.status == 400 and "voice" not in detail and
                                       re.search(r"(?<![a-z])(?:format|stream(?:ing)?|pcm(?:16)?)(?![a-z])", detail))
                        if exc.status not in (415, 501) and not unsupported:
                            raise
                        self._wav_only.add(turn.speech_backend)
                if stream is None:
                    if turn.cancel_event.is_set() or turn.tts_aborted or self.epoch != epoch or self.ended:
                        continue
                    stream = self.svc.engine.speech(body, headers=headers, opened=_on_tts_open)
                with turn.lock:
                    turn.tts_stream = stream
                    should_close = (
                        self.epoch != epoch
                        or turn.cancel_event.is_set()
                        or turn.tts_aborted
                        or self.ended
                    )
                if should_close:
                    stream.close()
                    continue

                raw, sr = _parse_tts_content_type(stream.content_type, getattr(stream, "sample_rate", None))
                if raw:
                    chunks = raw_pcm16_chunks(stream.iter_chunks(sr * TTS_CHUNK_MS // 1000 * 2), sr)
                else:
                    # Some providers ignore response_format. Consume this WAV
                    # directly without replaying or billing for the clause twice.
                    if stream.content_type.lower().split(";")[0].strip() != "application/octet-stream":
                        self._wav_only.add(turn.speech_backend)
                    chunks = wav_stream_to_pcm16(stream.iter_chunks(4096))

                for sr, pcm in chunks:
                    with self.lock:
                        if self.epoch != epoch or turn.cancel_event.is_set() or turn.tts_aborted or self.ended:
                            break
                    if not pcm:
                        continue
                    if not received_pcm:
                        received_pcm = True
                        received_at = time.monotonic()
                        turn.telemetry["clauses_synthesized"] += 1
                        if not turn.tts_started:
                            turn.mark("first_pcm_received_ms", received_at)
                            turn.telemetry["first_tts_synth_ms"] = int(
                                (received_at - turn.first_speech_request) * 1000)
                    if not turn.tts_started:
                        turn.tts_started = True
                        turn.ttfa_ms = int((time.monotonic() - turn.started_mono) * 1000)
                        self._send_json({"type": "tts.start", "epoch": epoch, "sample_rate": sr})
                    if not turn.speaking_emitted:
                        with self.lock:
                            cur_state = self.state
                        if cur_state != "tool_running":
                            turn.speaking_emitted = True
                            self._emit_state("speaking", epoch)
                    turn.tts_audio_s += len(pcm) / (sr * 2.0)
                    for piece in slice_pcm16_chunks(pcm, sr, chunk_ms=TTS_CHUNK_MS):
                        with self.lock:
                            if (
                                self.epoch != epoch
                                or turn.cancel_event.is_set()
                                or turn.tts_aborted
                                or self.ended
                            ):
                                stream.close()
                                break
                        ws = self.ws
                        if ws is None or not ws.send_tts_audio(epoch, sr, piece):
                            break
                        turn.mark("first_pcm_sent_ms")
                turn.tts_synth_s += time.monotonic() - t0
                if turn.tts_audio_s > 0:
                    turn.tts_rtf = round(turn.tts_synth_s / turn.tts_audio_s, 3)
            except engine_mod.EngineError as exc:
                if self.epoch != epoch or turn.cancel_event.is_set() or turn.tts_aborted or self.ended:
                    continue
                if exc.status in (404, 405, 501):
                    # TTS route not supported on this backend: mark unavailable for subsequent turns
                    self.svc.log(
                        f"[call] {self.id} TTS unavailable (HTTP {exc.status}); continuing text-only"
                    )
                    self._tts_available = False
                self.svc.log(f"[call] {self.id} speech HTTP {exc.status}")
                msg = "Speech is unavailable. You can read the reply in the transcript."
                turn.tts_error = msg
                self._abort_turn_tts(turn, bump_epoch=True, signal_done=False)
                try:
                    self._send_json({
                        "type": "turn.error",
                        **turn.wire_identity(),
                        "code": "tts_error",
                        "message": msg[:300],
                    })
                finally:
                    turn.tts_done_event.set()
            except ValueError as exc:
                if self.epoch == epoch and not turn.cancel_event.is_set() and not turn.tts_aborted and not self.ended:
                    self.svc.log(f"[call] {self.id} TTS rejected non-audio payload: {exc}")
                    msg = "Speech playback failed. You can read the reply in the transcript."
                    turn.tts_error = msg
                    self._abort_turn_tts(turn, bump_epoch=True, signal_done=False)
                    try:
                        self._send_json({
                            "type": "turn.error",
                            **turn.wire_identity(),
                            "code": "tts_invalid_audio",
                            "message": msg[:300],
                        })
                    finally:
                        turn.tts_done_event.set()
            except Exception as exc:                                # noqa: BLE001
                if self.epoch == epoch and not turn.cancel_event.is_set() and not turn.tts_aborted and not self.ended:
                    self.svc.log(f"[call] {self.id} speech stream failed: {type(exc).__name__}")
                    msg = "Speech was interrupted. You can read the reply in the transcript."
                    turn.tts_error = msg
                    self._abort_turn_tts(turn, bump_epoch=True, signal_done=False)
                    try:
                        self._send_json({
                            "type": "turn.error",
                            **turn.wire_identity(),
                            "code": "tts_error",
                            "message": msg,
                        })
                    finally:
                        turn.tts_done_event.set()
            finally:
                if stream is not None:
                    stream.close()
                with turn.lock:
                    if turn.tts_stream is stream:
                        turn.tts_stream = None
                    turn.tts_conn = None


# ---------------------------------------------------------------------- CallManager
class CallManager:
    """Owns all live call sessions across chatd (at most 1 active call per conversation)."""

    def __init__(self, svc) -> None:
        self.svc = svc
        self.lock = threading.RLock()
        self._lock = self.lock
        self.tasks = CallTasks(svc)
        self.memory = CallMemory(svc)
        self.by_id: dict[str, CallSession] = {}
        self.by_conv: dict[str, CallSession] = {}

    def capabilities(self, cached_models: list[dict] | None = None) -> dict:
        raw = cached_models if cached_models is not None else self.svc.engine.models()
        metas = [inspect_model_modalities(m) for m in raw if isinstance(m, dict) and m.get("id")]
        ordered = _prefer_loaded(metas)
        omni_metas = _prefer_loaded([m for m in metas if m["is_omni"]])
        omni = [m["id"] for m in omni_metas]
        tts_any = any(m["tts_available"] for m in metas)
        default_model = omni[0] if omni else (ordered[0]["id"] if ordered else None)
        return {
            "enabled": bool(metas),
            "protocol_version": PROTOCOL_VERSION,
            "omni_models": omni,
            "default_model": default_model,
            "tts_available": bool(tts_any),
            "thinking_available": True,
            "tools_available": True,
        }

    def _admission(self, requested, current):
        if requested is not None and not isinstance(requested, str):
            from chatd.service import ApiError
            raise ApiError(400, "bad_request", "model must be a string")
        raw = self.svc.engine.models()
        chosen, speech, speech_loaded = select_call_model(raw, requested, current)
        result = self.svc.call_availability(chosen, speech, speech_loaded)
        if result["ready"] and "vision" in result:
            # Fresh route evidence supersedes discovery hints, including after cold boot.
            chosen.update(loaded=True, audio_in=True, vision=result["vision"], tts_available=True)
            inputs = ["text", "audio"] + (["image"] if result["vision"] else [])
            chosen["modalities"].update(input=inputs, audio_in=True, vision=result["vision"], tts=True)
            speech_loaded = True
        return chosen, speech, speech_loaded, result

    def catalog(self, meta, speech, defaults=None):
        defaults = defaults or self.svc.omni_settings()
        status, doc = self.svc.engine.voices(speech)
        if status == 200 and isinstance(doc, dict) and isinstance(doc.get("voices"), list):
            meta["voices"] = doc["voices"]
            meta["default_voice"] = doc.get("default_voice") or meta.get("default_voice")
        ids = [v.get("id") if isinstance(v, dict) else v for v in meta["voices"] or []]
        saved = defaults["default_voice"]
        if defaults.get("voice_scope") != list(meta["speech_backend"]) or saved not in ids:
            saved = "default"
        if ids and meta.get("default_voice") not in ids:
            meta["default_voice"] = next((v.get("id") for v in meta["voices"]
                                          if isinstance(v, dict) and v.get("default")), None)
        meta["voice"] = saved if saved != "default" else meta.get("default_voice") or "default"
        return {k: meta[k] for k in ("voice", "voices", "default_voice", "speech_streaming")}

    def readiness(self, cid: str, requested: str | None) -> dict:
        self.svc.conv(cid)
        defaults = self.svc.omni_settings()
        meta, speech, _, result = self._admission(requested or defaults["default_model"],
                                                  self.svc.settings_of(cid).get("model"))
        if result["ready"]:
            self.catalog(meta, speech, defaults)
        return {"model": meta["id"], "status": "ready" if result["ready"] else "waiting",
                "availability": result, "voice": meta.get("voice") or meta.get("default_voice") or "default",
                "voices": meta["voices"], "speech_streaming": meta["speech_streaming"]}

    def start(self, cid: str, body: dict | None = None) -> dict:
        from chatd.service import ApiError

        body = body or {}
        self.svc.conv(cid)  # verify conversation exists and is not deleted
        settings = self.svc.settings_of(cid)

        replace = body.get("replace", True)
        mode = str(body.get("mode") or "video").strip().lower()
        if mode not in ("video", "audio"):
            raise ApiError(400, "bad_request", "mode must be 'video' or 'audio'")

        # Resolve model metadata outside the ownership lock (avoids holding lock over HTTP)
        defaults = self.svc.omni_settings()
        chosen, tts_model, tts_ok, result = self._admission(
            body.get("model") or defaults["default_model"], settings.get("model"))
        if not result["ready"]:
            return {"status": "waiting", "model": chosen["id"], "availability": result}
        self.catalog(chosen, tts_model, defaults)
        thinking = bool(defaults["thinking_default"] if body.get("thinking") is None else body["thinking"])
        tools_enabled = bool(body["tools_enabled"]) if "tools_enabled" in body else bool(
            body.get("tools", defaults["tools_default"])
        )
        video_enabled = bool(body.get("video_enabled", mode == "video" and defaults["camera_default"]))
        speak_tool_cues = bool(body.get("speak_tool_cues", True))
        voice = str(body.get("voice", chosen["voice"]) or "").strip() or None

        from chatd.service import OMNI_MODES
        preferences = {k: body.get(k, defaults[k]) for k in (
            *OMNI_MODES, "preferred_mic_id", "preferred_speaker_id", "approximate",
            "background_model", "delegation_enabled")}
        background = preferences["background_model"]
        if not isinstance(preferences["delegation_enabled"], bool) or (
                background is not None and (not isinstance(background, str) or
                                            not background.isprintable() or len(background) > 512)):
            raise ApiError(400, "bad_request", "Invalid delegation settings")
        for key, choices in OMNI_MODES.items():
            if preferences[key] not in choices:
                raise ApiError(400, "bad_request", f"Invalid {key}")
        session = CallSession(
            self,
            cid,
            model_meta=chosen,
            tts_model=tts_model,
            tts_available=tts_ok,
            mode=mode,
            voice=voice,
            thinking=thinking,
            tools_enabled=tools_enabled,
            video_enabled=video_enabled,
            speak_tool_cues=speak_tool_cues,
        )
        session.preferences = preferences
        call_duplex.negotiate(session)

        # Atomically check active call and reserve/replace ownership under CallManager._lock
        old_session: CallSession | None = None
        with self._lock:
            existing = self.by_conv.get(cid)
            if existing is not None and not existing.ended:
                if replace is False:
                    raise ApiError(409, "call_active", "a call is already active on this conversation")
                old_session = existing
            self.svc.store.run(
                "INSERT INTO call_sessions (id, conversation_id, model, status, started, mode, "
                "voice, thinking, tools_enabled) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    session.id,
                    cid,
                    session.model,
                    session.status,
                    session.started_ms,
                    session.mode,
                    session.voice,
                    1 if session.thinking else 0,
                    1 if session.tools_enabled else 0,
                ),
            )
            self.by_id[session.id] = session
            self.by_conv[cid] = session

        if old_session is not None:
            old_session.end(reason="replaced")

        session._arm_unattached_timer()
        self.svc.log(f"[call] {session.id} started conv={cid} model={session.model} mode={mode}")
        return dict(session.view(), availability=result)

    def get(self, cid: str, call_id: str) -> dict:
        from chatd.service import ApiError

        self.svc.conv(cid)
        with self._lock:
            sess = self.by_id.get(call_id)
        if sess is not None and sess.conversation_id == cid:
            return sess.view()
        row = self.svc.store.one(
            "SELECT * FROM call_sessions WHERE id = ? AND conversation_id = ?",
            (call_id, cid),
        )
        if row is None:
            raise ApiError(404, "not_found", "no such call session")
        turns = self.svc.store.all(
            "SELECT * FROM call_turns WHERE call_id = ? ORDER BY started",
            (call_id,),
        )
        raw_stats = json.loads(row["stats"]) if row["stats"] else None
        stats_d = raw_stats if isinstance(raw_stats, dict) else {}
        model_id = row["model"] or ""
        model_meta = inspect_model_modalities({"id": model_id})
        max_epoch = max((int(r["epoch"]) for r in turns), default=0)
        epoch = int(stats_d.get("epoch", max_epoch))
        modalities = stats_d.get("modalities") or model_meta.get("modalities")
        return {
            "call_id": row["id"],
            "conversation_id": row["conversation_id"],
            "ws_path": f"/v1/chat-app/conversations/{cid}/calls/{call_id}/ws",
            "model": model_id,
            "node": stats_d.get("node") if "node" in stats_d else model_meta.get("node"),
            "status": row["status"],
            "state": "ended" if row["status"] in ("ended", "interrupted") else "listening",
            "epoch": epoch,
            "mode": row["mode"],
            "turn_pace": stats_d.get("turn_pace", "balanced"),
            "duplex_sensitivity": stats_d.get("duplex_sensitivity", "balanced"),
            "voice": row["voice"],
            "thinking": bool(row["thinking"]),
            "tools_enabled": bool(row["tools_enabled"]),
            "video_enabled": bool(stats_d.get("video_enabled", row["mode"] != "audio")),
            "speak_tool_cues": bool(stats_d.get("speak_tool_cues", True)),
            "tts_available": bool(stats_d.get("tts_available", model_meta.get("tts_available", False))),
            "audio_in": bool(stats_d.get("audio_in", model_meta.get("audio_in", False))),
            "modalities": modalities,
            "available_tools": [],
            "protocol_version": PROTOCOL_VERSION,
            "started_at": iso(row["started"]),
            "ended_at": iso(row["ended"]),
            "stats": {**stats_d, **_turn_totals(turns)},
            "turns": [_turn_row_view(r) for r in turns],
        }

    def patch(self, cid: str, call_id: str, body: dict) -> dict:
        from chatd.service import ApiError, OMNI_MODES

        self.svc.conv(cid)
        with self.lock:
            session = self.by_id.get(call_id)
        if session is None or session.conversation_id != cid or session.ended:
            raise ApiError(404, "not_found", "no active call session")
        for key, value in body.items():
            if key not in _LIVE_MODES or value not in OMNI_MODES[key]:
                raise ApiError(400, "bad_request", f"Invalid {key}")
        session._update_settings(body)
        return session.view()

    def end(self, cid: str, call_id: str, *, keep_tasks=False) -> dict:
        from chatd.service import ApiError

        self.svc.conv(cid)
        with self.lock:
            sess = self.by_id.get(call_id)
        if sess is not None and sess.conversation_id == cid:
            return sess.end(reason="ended", keep_tasks=keep_tasks)
        row = self.svc.store.one(
            "SELECT * FROM call_sessions WHERE id = ? AND conversation_id = ?",
            (call_id, cid),
        )
        if row is None:
            raise ApiError(404, "not_found", "no such call session")
        if row["status"] != "ended":
            self.svc.store.run(
                "UPDATE call_sessions SET status = 'ended', ended = ? WHERE id = ?",
                (now_ms(), call_id),
            )
        return self.get(cid, call_id)

    def cancel(self, cid: str, call_id: str) -> dict:
        from chatd.service import ApiError

        self.svc.conv(cid)
        with self.lock:
            sess = self.by_id.get(call_id)
        if sess is None or sess.conversation_id != cid:
            raise ApiError(404, "not_found", "no active call session")
        epoch = sess.cancel_turn()
        return {"call_id": call_id, "epoch": epoch, "state": sess.state}

    def ws(self, handler, cid: str, call_id: str) -> None:
        from chatd.service import ApiError

        self.svc.conv(cid)
        with self.lock:
            sess = self.by_id.get(call_id)
        if sess is None or sess.conversation_id != cid or sess.ended:
            raise ApiError(404, "not_found", "no active call session")
        if not ws_accept(handler):
            raise ApiError(400, "bad_request", "a WebSocket upgrade is expected")
        call_ws = CallWs(WsConn(handler), sock=getattr(handler, "connection", None),
                         audio_current=lambda epoch: epoch == sess.epoch and not sess.ended)
        sess.serve_ws(call_ws)

    def _unregister(self, session: CallSession) -> None:
        with self.lock:
            if self.by_id.get(session.id) is session:
                self.by_id.pop(session.id, None)
            if self.by_conv.get(session.conversation_id) is session:
                self.by_conv.pop(session.conversation_id, None)

    def end_for_conversation(self, cid: str, *, reason: str = "conversation_deleted") -> None:
        with self.lock:
            sess = self.by_conv.get(cid)
        if sess is not None and not sess.ended:
            sess.end(reason=reason)
        self.tasks.stop(cid)

    def shutdown(self) -> None:
        self.memory.shutdown()
        with self.lock:
            sessions = list(self.by_id.values())
        for sess in sessions:
            try:
                sess.end(reason="shutdown")
            except Exception:                                       # noqa: BLE001
                pass
        self.tasks.stop()


def _turn_row_view(r) -> dict:
    return {
        "turn_id": r["id"],
        "call_id": r["call_id"],
        "epoch": int(r["epoch"]),
        "user_message_id": r["user_message_id"],
        "assistant_message_id": r["assistant_message_id"],
        "started_at": iso(r["started"]),
        "ended_at": iso(r["ended"]),
        "status": r["status"],
        "ttfa_ms": r["ttfa_ms"],
        "tts_rtf": r["tts_rtf"],
        "tool_calls_count": int(r["tool_calls_count"] or 0),
        "interrupted": bool(r["interrupted"]),
        "stats": json.loads(r["stats"]) if r["stats"] else None,
    }
