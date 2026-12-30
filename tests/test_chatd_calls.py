"""Tests for Workstream 2 Backend: live video + voice calls with real-time thinking,
concurrent streaming TTS, mid-call tool calling with spoken cues, instant barge-in cancellation,
20-turn sliding multimodal window limits, SQLite V9 migration, and chat_forward CSWSH/principal
hardening.

CPU only, standard library + pytest; nothing touches a real engine.
"""

from __future__ import annotations

import base64
import http.client
import io
import json
import math
import random
import os
import queue
import shutil
import socket
import sqlite3
import struct
import tempfile
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

from chatd_util import KEY, Chat

from chatd.call_speech import (
    ClauseChunker,
    _spoken_units,
    analyze_pcm16,
    normalize_quiet_pcm16,
    parse_wav_header,
    pcm16_to_wav,
    spoken_tool_cue,
    wav_stream_to_pcm16,
)
from chatd.call_wire import (
    BIN_MIC_AUDIO,
    BIN_TTS_AUDIO,
    BIN_VIDEO_FRAME,
    MAX_AUDIO_FRAME_BYTES,
    MAX_VIDEO_FRAME_BYTES,
    PROTOCOL_VERSION,
    decode_client_binary,
    decode_server_binary,
    encode_mic_audio,
    encode_tts_audio,
    encode_video_frame,
    slice_pcm16_chunks,
)
from chatd.calls import (
    CallSession,
    _prepare_tts_clause,
    enforce_multimodal_limits,
    inspect_model_modalities,
    select_call_model,
)
from chatd.engine import Engine
from chatd.service import Service
from chatd.store import MIGRATIONS, Store, StoreError
from chatd.terminals import WsConn
from chatd.call_wire import CallWs
from tandemapp import chat_forward


# ------------------------------------------------------------------ RFC 6455 test WS client
class _TestWsClient:
    """Minimal RFC 6455 client for loopback call WS tests (masked client frames)."""

    def __init__(self, port: int, path: str, headers: dict | None = None):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=15)
        self.sock.settimeout(15)
        h = {
            "Host": f"127.0.0.1:{port}",
            "Upgrade": "websocket",
            "Connection": "Upgrade",
            "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
            "Sec-WebSocket-Version": "13",
            "X-Tandem-Forward": KEY,
        }
        if headers:
            h.update(headers)
        req = f"GET {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in h.items()) + "\r\n"
        self.sock.sendall(req.encode("latin-1"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("closed during handshake")
            buf += chunk
        head, _, extra = buf.partition(b"\r\n\r\n")
        assert head.startswith(b"HTTP/1.1 101"), head
        self._buf = bytearray(extra)

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError("ws closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask = b"\x12\x34\x56\x78"
        n = len(payload)
        head = bytearray([0x80 | opcode])
        if n < 126:
            head.append(0x80 | n)
        elif n < 65536:
            head.append(0x80 | 126)
            head.extend(struct.pack("!H", n))
        else:
            head.append(0x80 | 127)
            head.extend(struct.pack("!Q", n))
        head.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(head) + masked)

    def send_json(self, obj: dict) -> None:
        self._send_frame(0x1, json.dumps(obj).encode("utf-8"))

    def send_binary(self, data: bytes) -> None:
        self._send_frame(0x2, data)

    def recv_frame(self, timeout: float = 10.0) -> tuple[int, bytes] | None:
        self.sock.settimeout(timeout)
        try:
            while True:
                h = self._read_exact(2)
                op = h[0] & 0x0F
                masked = h[1] & 0x80
                n = h[1] & 0x7F
                if n == 126:
                    n = struct.unpack("!H", self._read_exact(2))[0]
                elif n == 127:
                    n = struct.unpack("!Q", self._read_exact(8))[0]
                mask = self._read_exact(4) if masked else b""
                payload = self._read_exact(n) if n else b""
                if masked:
                    payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
                if op == 0x8:
                    return None
                if op == 0x9:
                    self._send_frame(0xA, payload)
                    continue
                if op == 0xA:
                    continue
                return op, payload
        except (EOFError, TimeoutError, socket.timeout, OSError):
            return None

    def collect_until(self, pred, timeout: float = 15.0) -> tuple[list[dict], list[tuple[int, dict]]]:
        """Collect `(json_events, binary_frames)` until `pred(json_ev)` returns True."""
        events: list[dict] = []
        binaries: list[tuple[int, dict]] = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            rem = max(0.05, deadline - time.monotonic())
            fr = self.recv_frame(timeout=rem)
            if fr is None:
                break
            op, payload = fr
            if op == 0x1:
                ev = json.loads(payload.decode("utf-8"))
                events.append(ev)
                if pred(ev):
                    return events, binaries
            elif op == 0x2:
                binaries.append(decode_server_binary(payload))
        raise AssertionError(
            f"timed out collecting WS frames; got events={[e.get('type') for e in events]}"
        )

    def close(self) -> None:
        try:
            self._send_frame(0x8, struct.pack("!H", 1000))
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


# ------------------------------------------------------------------ Mock multimodal + TTS engine
def _mic_pcm(samples=3200, amplitude=4096):
    """16 kHz square wave with deterministic RMS and peak for synthetic speech turns."""
    period = struct.pack("<h", amplitude) * 40 + struct.pack("<h", -amplitude) * 40
    return (period * ((samples + 79) // 80))[:samples * 2]


def _make_streaming_wav(pcm_bytes: bytes, sample_rate: int = 24000, *, extended: bool = False) -> bytes:
    """Build a WAV with streaming 0xFFFFFFFF sizes (and optional LIST/JUNK chunks)."""
    if extended:
        fmt_body = struct.pack("<HHIIHHH", 1, 1, sample_rate, sample_rate * 2, 2, 16, 0)
        junk = b"JUNK" + struct.pack("<I", 6) + b"abcdef"
        hdr = (
            b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVE"
            + b"fmt " + struct.pack("<I", len(fmt_body)) + fmt_body
            + junk
            + b"data" + struct.pack("<I", 0xFFFFFFFF)
        )
        return hdr + pcm_bytes
    hdr = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 0xFFFFFFFF, b"WAVE", b"fmt ", 16, 1, 1, sample_rate, sample_rate * 2, 2, 16,
        b"data", 0xFFFFFFFF,
    )
    return hdr + pcm_bytes


class _MockOmniEngine:
    """Loopback HTTP server mocking `/v1/models`, `/v1/chat/completions` (SSE), and
    `/v1/audio/speech` (streamed WAV) with barge-in abort tracking."""

    def __init__(self, models: list[dict] | None = None):
        self.models = models or [
            {
                "id": "text-only-llm",
                "owned_by": "local",
                "input_modalities": ["text"],
                "output_modalities": ["text"],
                "tandem": {
                    "backend": "engine",
                    "node": "node-a",
                    "capabilities": {
                        "thinking": True, "tools": True, "vision": False,
                        "audio_in": False, "audio_out": False, "tts": False,
                    },
                },
            },
            {
                "id": "minicpm-o-4.5",
                "owned_by": "local",
                "input_modalities": ["text", "image", "audio"],
                "output_modalities": ["text", "audio"],
                "tandem": {
                    "backend": "engine",
                    "node": "node-omni",
                    "capabilities": {
                        "thinking": True, "tools": True, "vision": True,
                        "audio_in": True, "audio_out": True, "tts": True,
                    },
                },
            },
        ]
        for model in self.models:
            model.setdefault("tandem", {}).setdefault("loaded", True)
        self.capabilities = None
        self.chat_requests: list[dict] = []
        self.speech_requests: list[dict] = []
        self.chat_aborts = 0
        self.speech_aborts = 0
        self.chat_handler = None    # fn(body, send_sse_chunk) -> None
        self.speech_handler = None  # fn(body, write_chunk) -> None
        self.speech_status = 200
        self.speech_content_type = "audio/wav"
        self._lock = threading.Lock()
        self.srv = None
        self.port = 0

    def start(self) -> str:
        eng = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _read_json(self) -> dict:
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b"{}"
                return json.loads(raw.decode("utf-8"))

            def _send_json(self, code: int, obj: dict) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/v1/capabilities" and eng.capabilities is not None:
                    return self._send_json(200, eng.capabilities)
                if self.path.startswith("/v1/models"):
                    return self._send_json(200, {"object": "list", "data": eng.models})
                if self.path == "/health":
                    return self._send_json(200, {"status": "ok", "max_len": 65536})
                return self._send_json(404, {"error": {"message": "not found"}})

            def do_POST(self):
                if self.path == "/v1/chat/completions":
                    body = self._read_json()
                    with eng._lock:
                        eng.chat_requests.append(body)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True

                    def send_chunk(obj):
                        line = (
                            b"data: [DONE]\n\n"
                            if obj == "[DONE]"
                            else f"data: {json.dumps(obj)}\n\n".encode("utf-8")
                        )
                        self.wfile.write(line)
                        self.wfile.flush()

                    try:
                        if eng.chat_handler is not None:
                            eng.chat_handler(body, send_chunk)
                        else:
                            send_chunk({"choices": [{"delta": {
                                "reasoning_content": "Let me think briefly. "
                            }}]})
                            send_chunk({"choices": [{"delta": {
                                "content": "Hello there, I can hear you and see your desk clearly today."
                            }}]})
                            send_chunk({"choices": [{"delta": {}, "finish_reason": "stop"}]})
                            send_chunk("[DONE]")
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        with eng._lock:
                            eng.chat_aborts += 1
                    return

                if self.path == "/v1/audio/speech":
                    body = self._read_json()
                    with eng._lock:
                        eng.speech_requests.append(body)
                    self.send_response(eng.speech_status)
                    self.send_header("Content-Type", eng.speech_content_type)
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True

                    def write_bytes(b: bytes):
                        self.wfile.write(b)
                        self.wfile.flush()

                    try:
                        if eng.speech_handler is not None:
                            eng.speech_handler(body, write_bytes)
                        else:
                            # 120 ms of 24 kHz mono PCM16
                            pcm = struct.pack("<2880h", *[(i * 7) % 1000 for i in range(2880)])
                            wav = _make_streaming_wav(pcm, sample_rate=24000, extended=True)
                            for off in range(0, len(wav), 513):
                                write_bytes(wav[off:off + 513])
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        with eng._lock:
                            eng.speech_aborts += 1
                    return

                return self._send_json(404, {"error": {"message": "not found"}})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        if self.srv is not None:
            self.srv.shutdown()
            self.srv.server_close()


# ================================================================== 1. SQLite V8 -> V9 migration
def test_v8_to_v9_migration_and_idempotency():
    d = tempfile.mkdtemp(prefix="chatd-v9-")
    path = os.path.join(d, "chat.sqlite3")
    try:
        v8_migs = {k: v for k, v in MIGRATIONS.items() if k <= 8}
        s8 = Store(path, migrations=v8_migs)
        assert s8.schema_version == 8
        s8.run(
            "INSERT INTO conversations (id, title, created, updated, settings, ui) "
            "VALUES ('c1', 'Voice chat', 100, 100, '{}', '{}')"
        )
        s8.db.close()

        # Migrate V8 -> V9
        s9 = Store(path)
        assert s9.migrated == [9]
        assert s9.schema_version == 9
        s9.run(
            "INSERT INTO call_sessions (id, conversation_id, model, status, started) "
            "VALUES ('cs1', 'c1', 'minicpm-o-4.5', 'active', 1000)"
        )
        row = s9.one("SELECT mode, thinking, tools_enabled FROM call_sessions WHERE id = 'cs1'")
        assert tuple(row) == ("video", 1, 1)
        s9.run(
            "INSERT INTO call_turns (id, call_id, conversation_id, epoch, started, status) "
            "VALUES ('ct1', 'cs1', 'c1', 1, 1010, 'completed')"
        )
        trow = s9.one("SELECT tool_calls_count, interrupted FROM call_turns WHERE id = 'ct1'")
        assert tuple(trow) == (0, 0)
        indexes = {
            r[0] for r in s9.all("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        assert "call_sessions_conv" in indexes
        assert "call_turns_call" in indexes
        s9.db.close()

        # Re-open is idempotent
        s9_again = Store(path)
        assert s9_again.migrated == []
        assert s9_again.schema_version == 9
        s9_again.db.close()

        # Downgrade to V8 is refused
        try:
            Store(path, migrations=v8_migs)
            raise AssertionError("expected StoreError on downgrade")
        except StoreError as exc:
            assert "newer than this chatd" in str(exc)
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ================================================================== 2. ClauseChunker & WAV helpers
def test_prepare_tts_clause_preserves_terminal_punctuation():
    for text in ("Done.", "Stop!", "Ready?", "你好。", "是吗？", "好！", "Wait…",
                 "(Finished.)", "「完了。」"):
        assert _prepare_tts_clause(f"  {text}\n") == text


def test_prepare_tts_clause_strips_quotes_before_completing_sentence():
    assert _prepare_tts_clause("Das ist „SCENE 9: FOREST STRIPE“") == "Das ist Scene 9, Forest Stripe."
    for text in ('“Ready?”', '„Ready?“', '‚Ready?‘', '‘Ready?’', '«Ready?»', '"Ready?"'):
        assert _prepare_tts_clause(text) == "Ready?"


def test_prepare_tts_clause_normalizes_headings_but_keeps_times_and_acronyms():
    assert _prepare_tts_clause("„SCENE 9: FOREST STRIPE“") == "Scene 9, Forest Stripe."
    assert _prepare_tts_clause("GOLD :  ARCH:12:30  GPU DGX API!") == "Gold, Arch, 12:30 GPU DGX API!"
    assert _prepare_tts_clause("12:30") == "12:30."
    assert _prepare_tts_clause("AI OK USB URL CPU TTS VAD PCM") == "AI OK USB URL CPU TTS VAD PCM."


def test_prepare_tts_clause_completes_fragments():
    for suffix in ("", ":", ",", ";", "-", "—", "–", "  —", ", —"):
        assert _prepare_tts_clause(f"  Some options{suffix}  ") == "Some options."
    assert _prepare_tts_clause("你好") == "你好。"
    assert _prepare_tts_clause("続き、") == "続き。"
    assert _prepare_tts_clause("안녕,") == "안녕。"
    assert _prepare_tts_clause("  —  ") == ""
    assert _prepare_tts_clause("  ") == ""


def test_clause_chunker_fast_first_clause_and_filtering():
    ch = ClauseChunker()
    emitted: list[str] = []

    # Feed incremental stream with <think>, bold markdown, comma boundary at 8 words, code block, URL
    stream = (
        "<think>internal chain of thought should never be spoken</think>"
        "**Hello there**, I can see your desk clearly, and there is a blue coffee mug on it. "
        "Here is some code:\n```python\ndef secret():\n    return 12345\n```\n"
        "You can read [the guide](https://docs.python.org/3/library/os.html) or check "
        "https://example.org/status/live for details about Dr. Smith's version 3.14 release. "
        "Let me know if you want to explore anything else on the screen right now."
    )
    for i in range(0, len(stream), 5):
        emitted.extend(ch.feed(stream[i:i + 5]))
    emitted.extend(ch.flush())

    assert len(emitted) >= 2, emitted
    first_words = emitted[0].split()
    assert 6 <= len(first_words) <= 14, emitted[0]
    joined = " ".join(emitted)
    assert "internal chain of thought" not in joined
    assert "def secret" not in joined
    assert "12345" not in joined
    assert "**" not in joined
    assert "```" not in joined
    assert "the guide" in joined
    assert "example.org" in joined
    assert "https://" not in joined
    assert "Dr. Smith's" in joined and "3.14" in joined


def test_clause_chunker_hard_flush_without_punctuation():
    ch = ClauseChunker()
    text = " ".join(f"word{i}" for i in range(22)) + " "
    out = ch.feed(text)
    assert len(out) == 1
    assert len(out[0].split()) == 10
    assert ch.flush() == [" ".join(text.split()[10:])]
    ch = ClauseChunker()
    clauses = ch.feed("word " * 34 + "last. ")
    assert [len(c.split()) for c in clauses] == [10, 22]
    assert ch.flush() == ["word word last."]


def test_clause_chunker_pass_6_turn_1():
    expected = [
        "Ich sehe einen grünen Hintergrund mit einem weißen Quadrat und vier kleinen Quadraten unten.",
        "Der Text oben in Anführungszeichen ist „SCENE 9: FOREST STRIPE“.",
    ]
    text = " ".join(expected)
    for width in (1, 5, len(text)):
        ch = ClauseChunker()
        clauses = [c for i in range(0, len(text), width) for c in ch.feed(text[i:i + width])]
        assert clauses + ch.flush() == expected


def test_clause_chunker_pass_6_turn_3():
    expected = [
        "Ich empfehle das Restaurant „Trattoria Portofino“ in Berlin Mitte",
        "und sehe oben „SCENE 9: FOREST STRIPE“.",
    ]
    text = " ".join(expected)
    for width in (1, 5, len(text)):
        ch = ClauseChunker()
        clauses = [c for i in range(0, len(text), width) for c in ch.feed(text[i:i + width])]
        assert clauses + ch.flush() == expected


def test_clause_chunker_immediate_first_sentence():
    for first, second in (("I can see it.", "It looks good."), ("Das sieht gut aus!", "Weiter so."),
                          ("Hörst du mich?", "Ich höre dich.")):
        ch = ClauseChunker()
        assert ch.feed(first[:-1]) == []
        assert ch.feed(first[-1]) == [first]
        assert ch.feed(" " + second) + ch.flush() == [second]
    ch = ClauseChunker()
    assert ch.feed("The value is 3.") == []
    assert ch.feed("14 today.") == ["The value is 3.14 today."]


def test_clause_chunker_protects_quotes_and_short_labels():
    for left, right in ("„“", "“”", "«»", '""'):
        ch = ClauseChunker()
        prefix = f"The heading reads {left}Look! Here, now; SCENE 9: FOREST STRIPE"
        assert ch.feed(prefix + " ") == []
        assert ch.feed("END" + right + ".") == [prefix + " END" + right + "."]
    ch = ClauseChunker()
    assert ch.feed("Der Titel lautet „Wie geht es dir?“") == []
    assert ch.feed(".") == ["Der Titel lautet „Wie geht es dir?“."]
    ch = ClauseChunker()
    assert ch.feed("Here is the heading: SCENE 9: FOREST STRIPE.") == [
        "Here is the heading: SCENE 9: FOREST STRIPE."]
    label = "Here are the details you asked me for:"
    ch = ClauseChunker()
    assert ch.feed(label) == []
    assert ch.feed(" next") == [label]
    assert ClauseChunker().feed(label + "next.") == [label + "next."]


def test_clause_chunker_dangling_limit_waits_then_backs_off():
    ch = ClauseChunker()
    assert ch.feed("one " * 9 + "AND ") == []
    assert ch.feed("two three four five, more") == ["one " * 9 + "AND two three four five,"]
    assert ch.flush() == ["more"]
    ch = ClauseChunker()
    assert ch.feed("one " * 7 + "mit einem WEISSEN Quadrat ohne weitere Worte ") == [
        ("one " * 7).strip()]
    assert ch.flush() == ["mit einem WEISSEN Quadrat ohne weitere Worte"]
    ch = ClauseChunker()
    assert ch.feed("We can start. ") == ["We can start."]
    assert ch.feed("word " * 21 + "with ") == []
    assert ch.feed("a short ending, next") == ["word " * 21 + "with a short ending,"]
    ch = ClauseChunker()
    assert ch.feed("one " * 9 + "and «one more short label» next") == [
        "one " * 9 + "and «one more short label»"]
    ch = ClauseChunker()
    assert ch.feed("one " * 6 + "in einem sehr weißen Quadrat und vier kleinen Quadraten unten.") == [
        "one " * 6 + "in einem sehr weißen Quadrat"]


def test_clause_chunker_quote_limit_counts_only_quoted_units():
    ch = ClauseChunker()
    prefix = "The long label reads „" + "word " * 24
    assert ch.feed(prefix) == []
    clauses = ch.feed("more ")
    assert clauses  # A runaway quote must not block speech indefinitely.
    clauses += ch.feed("end“. ") + ch.flush()
    assert " ".join(clauses) == prefix + "more end“."
    assert clauses[-1].endswith("end“.")


def test_short_greeting_streams_without_trailing_space():
    ch = ClauseChunker()
    assert ch.feed("Hallo! Wie geht es") == []
    assert ch.feed(" dir?") == ["Hallo! Wie geht es dir?"]
    assert ch.flush() == []
    assert ClauseChunker().feed("Hallo! Wie geht es dir?") == ["Hallo! Wie geht es dir?"]


def test_unspaced_chinese_streams_before_flush():
    text = "你好！我很好，谢谢你的关心。今天天气不错，我可以帮你看看画面里的内容。"
    for width in (1, 4, len(text)):
        ch = ClauseChunker()
        clauses = [c for i in range(0, len(text), width) for c in ch.feed(text[i:i + width])]
        assert clauses[0] == "你好！我很好，"
        assert len(clauses) >= 2
        assert "".join(clauses + ch.flush()) == text
    for punct in "。！？；：，、":
        ch = ClauseChunker()
        assert ch.feed("今天天气不错" + punct + "接着说") == ["今天天气不错" + punct]
        assert ch.flush() == ["接着说"]


def test_spoken_units_and_hard_splits_preserve_mixed_text():
    assert _spoken_units("Hallo! Wie geht es dir?") == 5
    assert _spoken_units("Use USB-C连接电脑。") == 4
    assert _spoken_units("カメラ画像，한글！") == 4
    for char in "中あア한𠀀":
        ch = ClauseChunker()
        assert ch.feed(char * 75) == [char * 20, char * 44]
        assert ch.flush() == [char * 11]
    ch = ClauseChunker()
    assert ch.feed("中" * 19 + "Supercal") == ["中" * 19]
    assert ch.feed("ifragilistic。") == []
    assert ch.flush() == ["Supercalifragilistic。"]
    ch = ClauseChunker()
    assert ch.feed("中" * 20) == []
    assert ch.feed("？！然后") == ["中" * 20 + "？！"]
    assert ch.flush() == ["然后"]


def test_latin_clauses_keep_words_and_decimals():
    ch = ClauseChunker()
    assert ch.feed("It costs 3.14 today, with more") == ["It costs 3.14 today,"]
    assert ch.flush() == ["with more"]
    assert ClauseChunker().feed("Hallo! Wie geht es dir?") == ["Hallo! Wie geht es dir?"]


def test_clause_chunker_strips_tool_call_tags_and_cues():
    ch = ClauseChunker()
    out = ch.feed("<tool_call>{\"name\":\"bash\"}</tool_call>Checking now for your latest numbers.")
    out += ch.flush()
    assert out == ["Checking now for your latest numbers."]
    assert spoken_tool_cue("web_search") == "Let me look that up."
    assert spoken_tool_cue("read_file") == "Let me check the files."
    assert spoken_tool_cue("bash") == "Let me run a quick check."
    assert spoken_tool_cue("mcp__calendar__list") == "Let me check that for you."
    assert spoken_tool_cue("custom_tool") == "One moment while I check that."


def test_pcm16_energy_and_quiet_gain():
    assert analyze_pcm16(b"") == dict(rms=0, peak=0, duration_ms=0, voiced_ms=0)
    silence = bytes(6400)
    assert normalize_quiet_pcm16(silence) == silence
    quiet = _mic_pcm(2880, 1024)
    assert analyze_pcm16(quiet + bytes(640)) == dict(
        rms=0.03125 * 0.9 ** 0.5, peak=0.03125, duration_ms=200, voiced_ms=180)
    assert analyze_pcm16(_mic_pcm(800), sample_rate=8000)["voiced_ms"] == 100
    assert analyze_pcm16(struct.pack("<h", -32768))["peak"] == 1
    assert normalize_quiet_pcm16(quiet) == _mic_pcm(2880, 10240)
    assert normalize_quiet_pcm16(quiet[:2559 * 2]) == quiet[:2559 * 2]
    assert normalize_quiet_pcm16(quiet, max_gain=2) == _mic_pcm(2880, 2048)
    clipped = normalize_quiet_pcm16(_mic_pcm(), max_gain=10, target_peak=2)
    assert struct.unpack_from("<h", clipped)[0] == 32767
    assert struct.unpack_from("<h", clipped, 80)[0] == -32768
    assert normalize_quiet_pcm16(_mic_pcm()) == _mic_pcm(amplitude=round(0.45 * 32768))
    for amplitude in (64, 380, 8192, 32000):
        clip = _mic_pcm(amplitude=amplitude)
        assert normalize_quiet_pcm16(clip) == clip


def test_pcm16_to_wav_and_streaming_wav_stripper():
    raw_pcm = struct.pack("<100h", *[i * 10 - 500 for i in range(100)])
    wav_bytes = pcm16_to_wav(raw_pcm, sample_rate=16000, channels=1)
    assert len(wav_bytes) == 44 + len(raw_pcm)
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 16000
        assert wf.readframes(100) == raw_pcm

    sr, ch, bps, off = parse_wav_header(wav_bytes)
    assert (sr, ch, bps, off) == (16000, 1, 16, 44)

    # Standard 44-byte WAV fed in awkward odd chunk sizes (3, 7, 11 bytes)
    odd_chunks = []
    pos = 0
    sizes = [3, 7, 11, 5, 13, 1, 9]
    idx = 0
    while pos < len(wav_bytes):
        step = sizes[idx % len(sizes)]
        odd_chunks.append(wav_bytes[pos:pos + step])
        pos += step
        idx += 1
    out_parts = list(wav_stream_to_pcm16(odd_chunks))
    assert all(sr == 16000 and len(p) % 2 == 0 for sr, p in out_parts)
    assert b"".join(p for _, p in out_parts) == raw_pcm

    # Extended non-44-byte WAV with JUNK chunk + streaming 0xFFFFFFFF sizes
    ext_wav = _make_streaming_wav(raw_pcm, sample_rate=24000, extended=True)
    ext_chunks = [ext_wav[i:i + 9] for i in range(0, len(ext_wav), 9)]
    ext_parts = list(wav_stream_to_pcm16(ext_chunks))
    assert all(sr == 24000 and len(p) % 2 == 0 for sr, p in ext_parts)
    assert b"".join(p for _, p in ext_parts) == raw_pcm


def test_binary_wire_framing_and_limits():
    pcm = b"\x01\x02" * 500
    f1 = encode_mic_audio(7, pcm)
    k1, p1 = decode_client_binary(f1)
    assert k1 == BIN_MIC_AUDIO and p1 == {"seq": 7, "pcm": pcm}

    jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 64 + b"\xff\xd9"
    f2 = encode_video_frame(9, 640, 480, jpeg)
    k2, p2 = decode_client_binary(f2)
    assert k2 == BIN_VIDEO_FRAME and p2 == {"seq": 9, "width": 640, "height": 480, "jpeg": jpeg}

    f3 = encode_tts_audio(3, 24000, pcm)
    k3, p3 = decode_server_binary(f3)
    assert k3 == BIN_TTS_AUDIO and p3 == {"epoch": 3, "sample_rate": 24000, "pcm": pcm}

    slices = list(slice_pcm16_chunks(b"\x00\x01" * 3000, 24000, chunk_ms=60))
    assert len(slices) >= 2 and all(len(s) % 2 == 0 for s in slices)
    assert sum(len(s) for s in slices) == 6000

    # Oversized binary frames rejected
    try:
        decode_client_binary(struct.pack("!BI", BIN_MIC_AUDIO, 1) + b"\x00" * (MAX_AUDIO_FRAME_BYTES + 2))
        raise AssertionError("expected ValueError for oversized mic frame")
    except ValueError:
        pass
    try:
        decode_client_binary(struct.pack("!BIHH", BIN_VIDEO_FRAME, 1, 640, 480) + b"\x00" * (MAX_VIDEO_FRAME_BYTES + 1))
        raise AssertionError("expected ValueError for oversized video frame")
    except ValueError:
        pass


# ================================================================== 3. Capabilities, /health & auto-select
def test_protocol_version_capabilities_and_omni_autoselect():
    eng = _MockOmniEngine()
    url = eng.start()
    c = Chat(engine_url=url)
    try:
        # /health has protocol_version=2 and X-Tandem-Chatd-Protocol: 2
        conn = http.client.HTTPConnection("127.0.0.1", c.port, timeout=10)
        conn.request("GET", "/health")
        r = conn.getresponse()
        body = json.loads(r.read())
        assert r.status == 200
        assert r.getheader("X-Tandem-Chatd-Protocol") == str(PROTOCOL_VERSION)
        assert body["protocol_version"] == PROTOCOL_VERSION
        conn.close()

        # /capabilities includes calls section + header + preserved modalities
        st, caps, hdrs = c.call("GET", "/capabilities")
        assert st == 200
        hdrs_low = {k.lower(): v for k, v in hdrs.items()}
        assert hdrs_low.get("x-tandem-chatd-protocol") == str(PROTOCOL_VERSION)
        assert caps["calls"]["enabled"] is True
        assert caps["calls"]["protocol_version"] == 2
        assert caps["calls"]["omni_models"] == ["minicpm-o-4.5"]
        assert caps["calls"]["default_model"] == "minicpm-o-4.5"
        assert caps["calls"]["tts_available"] is True
        assert caps["calls"]["thinking_available"] is True
        assert caps["calls"]["tools_available"] is True

        by_id = {m["id"]: m for m in caps["models"]}
        assert by_id["minicpm-o-4.5"]["capabilities"]["audio_in"] is True
        assert by_id["minicpm-o-4.5"]["capabilities"]["audio_out"] is True
        assert by_id["minicpm-o-4.5"]["capabilities"]["tts"] is True
        assert by_id["minicpm-o-4.5"]["input_modalities"] == ["text", "image", "audio"]
        assert by_id["minicpm-o-4.5"]["output_modalities"] == ["text", "audio"]

        # Conversation uses text-only-llm; starting a call auto-selects minicpm-o-4.5
        cid = c.new()
        st, call_info, _ = c.call("POST", f"/conversations/{cid}/calls", {})
        assert st == 201, call_info
        assert call_info["model"] == "minicpm-o-4.5"
        assert call_info["tts_available"] is True
        assert call_info["audio_in"] is True

        # Explicit model override is honored
        st, call2, _ = c.call("POST", f"/conversations/{cid}/calls", {"model": "text-only-llm"})
        assert st == 201
        assert call2["model"] == "text-only-llm"
        assert call2["audio_in"] is False

        # Fallback when no omni model exists reports tts_available=False accurately
        chosen, _tts_m, tts_ok = select_call_model([eng.models[0]], None, "text-only-llm")
        assert chosen["id"] == "text-only-llm" and tts_ok is False
    finally:
        c.close()
        eng.close()


# ================================================================== 4. Full live WS call + thinking + TTS
def test_live_call_thinking_content_and_streaming_tts():
    eng = _MockOmniEngine()
    url = eng.start()
    c = Chat(engine_url=url)
    try:
        cid = c.new()
        st, info, _ = c.call("POST", f"/conversations/{cid}/calls", {"thinking": True})
        assert st == 201
        ws = _TestWsClient(c.port, info["ws_path"])
        try:
            evs, _ = ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            ready = next(e for e in evs if e.get("type") == "session.ready")
            assert ready["model"] == "minicpm-o-4.5"
            assert ready["companion_id"] == info["companion_id"] == "shiba"
            assert ready["protocol_version"] == 2
            assert ready["thinking"] is True
            assert ready["tools_enabled"] is True

            # Ping / pong
            ws.send_json({"type": "ping", "t": 12345})
            pong_evs, _ = ws.collect_until(lambda e: e.get("type") == "pong")
            assert pong_evs[-1]["t"] == 12345

            # Stream mic PCM16 + video JPEG frame + commit
            mic_pcm = _mic_pcm(1600)
            fake_jpeg = b"\xff\xd8\xff\xe0MOCKJPEGDATA\xff\xd9"
            ws.send_binary(encode_mic_audio(1, mic_pcm))
            ws.send_binary(encode_video_frame(1, 320, 240, fake_jpeg))
            ws.send_json({"type": "input.commit", "include_video": True})

            turn_evs, turn_bins = ws.collect_until(
                lambda e: e.get("type") == "state" and e.get("state") == "listening"
            )
            types = [e["type"] for e in turn_evs]
            assert "turn.start" in types
            assert "thinking.delta" in types
            assert "assistant.delta" in types
            assert "tts.start" in types
            assert "tts.end" in types
            assert "turn.done" in types

            tstart = next(e for e in turn_evs if e["type"] == "turn.start")
            assert tstart["has_audio"] is True
            assert tstart["frames_attached"] == 1
            tdone = next(e for e in turn_evs if e["type"] == "turn.done")
            assert tdone["interrupted"] is False
            assert "see your desk clearly today." in tdone["text"]
            assert "Let me think briefly" in tdone["reasoning"]
            assert tdone["ttfa_ms"] is not None and tdone["ttfa_ms"] >= 0
            assert tdone["assistant_message_id"]

            # Verify binary 0x03 PCM16 TTS frames streamed at 24 kHz
            assert len(turn_bins) >= 1
            assert all(k == BIN_TTS_AUDIO for k, _ in turn_bins)
            assert all(p["epoch"] == tstart["epoch"] and p["sample_rate"] == 24000 for _, p in turn_bins)
            # Each clause gets a separate 2,880-sample mock WAV.
            assert [r["input"] for r in eng.speech_requests] == [
                "Hello there, I can hear you and see your desk.", "clearly today.",
            ]
            assert sum(len(p["pcm"]) for _, p in turn_bins) == 2 * 2880 * 2

            # Verify outgoing LLM payload carried valid input_audio WAV + JPEG image_url
            req = eng.chat_requests[-1]
            assert req["model"] == "minicpm-o-4.5"
            assert req["chat_template_kwargs"] == {"enable_thinking": True}
            user_msg = req["messages"][-1]
            assert user_msg["role"] == "user" and isinstance(user_msg["content"], list)
            audio_parts = [p for p in user_msg["content"] if p.get("type") == "input_audio"]
            img_parts = [p for p in user_msg["content"] if p.get("type") == "image_url"]
            assert len(audio_parts) == 1
            assert audio_parts[0]["input_audio"]["format"] == "wav"
            decoded_wav = base64.b64decode(audio_parts[0]["input_audio"]["data"])
            assert decoded_wav[:4] == b"RIFF" and decoded_wav[8:12] == b"WAVE"
            assert len(img_parts) == 1
            assert img_parts[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")

            # Verify durable persistence in messages + call_turns + GET /calls/{id}
            snap = c.snap(cid)
            assert len(snap["messages"]) == 2
            assert snap["messages"][0]["role"] == "user"
            assert snap["messages"][1]["id"] == tdone["assistant_message_id"]
            st, call_state, _ = c.call("GET", f"/conversations/{cid}/calls/{info['call_id']}")
            assert st == 200 and len(call_state["turns"]) == 1
            assert call_state["turns"][0]["status"] == "completed"
        finally:
            ws.close()
    finally:
        c.close()
        eng.close()


# ================================================================== 5. Mid-call tool calling + spoken cue
def test_live_call_mid_call_tool_execution_and_spoken_cue():
    eng = _MockOmniEngine()
    step_counter = {"n": 0}

    def scripted_chat(body, send):
        step_counter["n"] += 1
        has_tool_result = any(m.get("role") == "tool" for m in body.get("messages") or [])
        if not has_tool_result:
            # Step 1: thinking + silent tool call to read_file (real built-in tool!)
            send({"choices": [{"delta": {"reasoning_content": "I should read notes.txt to answer accurately."}}]})
            send({"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "tc_read_1", "type": "function",
                "function": {"name": "read_file", "arguments": "{\"path\":\"notes.txt\"}"},
            }]}}]})
            send({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
            send("[DONE]")
        else:
            tool_msg = next(m for m in reversed(body["messages"]) if m.get("role") == "tool")
            assert "quarterly target is 42" in tool_msg["content"]
            send({"choices": [{"delta": {
                "content": "According to your notes file, the quarterly target is 42 units."
            }}]})
            send({"choices": [{"delta": {}, "finish_reason": "stop"}]})
            send("[DONE]")

    eng.chat_handler = scripted_chat
    url = eng.start()
    c = Chat(engine_url=url)
    try:
        cid = c.new()
        c.svc.update_settings(cid, {"tools": ["read_file"]})
        # Write a real file into this conversation's workspace
        c.svc.workspace(cid).write("notes.txt", b"Project update: the quarterly target is 42 units.\n")

        st, info, _ = c.call("POST", f"/conversations/{cid}/calls", {"tools_enabled": True})
        assert st == 201
        ws = _TestWsClient(c.port, info["ws_path"])
        try:
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            ws.send_json({"type": "input.commit", "text": "What is our quarterly target in notes.txt?"})

            evs, bins = ws.collect_until(
                lambda e: e.get("type") == "state" and e.get("state") == "listening"
            )
            types = [e["type"] for e in evs]
            assert "tool.call" in types
            assert "tool.result" in types
            assert "tts.start" in types
            assert "turn.done" in types

            tcall = next(e for e in evs if e["type"] == "tool.call")
            assert tcall["name"] == "read_file" and tcall["call_id"] == "tc_read_1"
            tres = next(e for e in evs if e["type"] == "tool.result")
            assert tres["call_id"] == "tc_read_1" and tres["status"] == "done"
            assert "42" in tres["summary"]

            # Verify spoken continuity cue WAS synthesized to TTS alongside the final spoken answer!
            spoken_inputs = [r["input"] for r in eng.speech_requests]
            assert any("check the files" in s.lower() for s in spoken_inputs), spoken_inputs
            assert any("42 units" in s for s in spoken_inputs), spoken_inputs
            assert len(bins) >= 2

            tdone = next(e for e in evs if e["type"] == "turn.done")
            assert "42 units" in tdone["text"]
            assert len(tdone["tool_calls"]) == 1
            assert tdone["tool_calls"][0]["status"] == "done"

            # Verify durable transcript in messages + call_turns
            snap = c.snap(cid)
            asst = snap["messages"][-1]
            part_types = [p["type"] for p in asst["parts"]]
            assert "thinking" in part_types
            assert "tool_call" in part_types
            assert "text" in part_types
            st, call_state, _ = c.call("GET", f"/conversations/{cid}/calls/{info['call_id']}")
            assert call_state["turns"][0]["tool_calls_count"] == 1
        finally:
            ws.close()
    finally:
        c.close()
        eng.close()


# ================================================================== 6. Inline permission + live settings
def test_live_call_permission_reply_and_settings_toggle():
    eng = _MockOmniEngine()

    def scripted_chat(body, send):
        has_tool = any(m.get("role") == "tool" for m in body.get("messages") or [])
        if body.get("tools") and not has_tool:
            send({"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "tc_write_1", "type": "function",
                "function": {"name": "write_file", "arguments": "{\"path\":\"out.txt\",\"content\":\"hi\"}"},
            }]}}]})
            send({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
            send("[DONE]")
        elif has_tool:
            tool_msg = next(m for m in reversed(body["messages"]) if m.get("role") == "tool")
            msg = "Understood, I did not write the file." if "denied" in tool_msg["content"].lower() else "File written."
            send({"choices": [{"delta": {"content": msg}}]})
            send({"choices": [{"delta": {}, "finish_reason": "stop"}]})
            send("[DONE]")
        else:
            send({"choices": [{"delta": {"content": "Tools and thinking are now turned off."}}]})
            send({"choices": [{"delta": {}, "finish_reason": "stop"}]})
            send("[DONE]")

    eng.chat_handler = scripted_chat
    url = eng.start()
    c = Chat(engine_url=url)
    try:
        cid = c.new()
        c.svc.update_settings(cid, {"tools": ["write_file"]})
        # Require permission for write_file on this conversation
        c.ok("PUT", f"/conversations/{cid}/permission-mode", {"mode": "ask"})
        c.ok("PATCH", f"/tools/write_file", {"policy": "ask"})

        st, info, _ = c.call("POST", f"/conversations/{cid}/calls", {"speak_tool_cues": False})
        assert st == 201
        ws = _TestWsClient(c.port, info["ws_path"])
        try:
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            ws.send_json({"type": "input.commit", "text": "Write out.txt"})

            # Wait for inline permission.request and deny it
            evs1, _ = ws.collect_until(lambda e: e.get("type") == "permission.request")
            perm = evs1[-1]
            assert perm["id"] == "tc_write_1" and perm["name"] == "write_file"
            ws.send_json({"type": "permission.reply", "id": "tc_write_1", "decision": "deny"})

            evs2, _ = ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            tres = next(e for e in evs2 if e["type"] == "tool.result")
            assert tres["status"] == "denied"

            # Now toggle thinking=False and tools=False live mid-call
            ws.send_json({"type": "call.settings", "thinking": False, "tools": False})
            ws.collect_until(lambda e: e.get("type") == "session.ready")
            ws.send_json({"type": "input.commit", "text": "Say hello plainly"})
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")

            last_req = eng.chat_requests[-1]
            assert last_req.get("chat_template_kwargs") == {"enable_thinking": False}
            assert "tools" not in last_req
        finally:
            ws.close()
    finally:
        c.close()
        eng.close()


# ================================================================== 7. Instant barge-in cancellation
def test_live_call_barge_in_cancels_llm_and_tts_immediately():
    eng = _MockOmniEngine()
    llm_streaming = threading.Event()
    tts_streaming = threading.Event()
    turn_idx = {"n": 0}

    def slow_chat(body, send):
        turn_idx["n"] += 1
        if turn_idx["n"] == 1:
            # Emit first clause quickly so TTS starts, then stall streaming more tokens
            send({"choices": [{"delta": {
                "content": "This is the first long sentence that begins speaking immediately for barge in testing. "
            }}]})
            llm_streaming.set()
            for i in range(200):
                time.sleep(0.05)
                send({"choices": [{"delta": {"content": f"extra{i} "}}]})
            send({"choices": [{"delta": {}, "finish_reason": "stop"}]})
            send("[DONE]")
        else:
            send({"choices": [{"delta": {"content": "Got it, switching topic right away now."}}]})
            send({"choices": [{"delta": {}, "finish_reason": "stop"}]})
            send("[DONE]")

    def slow_speech(body, write_bytes):
        pcm = struct.pack("<2400h", *[100] * 2400)
        hdr = _make_streaming_wav(b"", sample_rate=24000)
        write_bytes(hdr)
        if turn_idx["n"] == 1:
            tts_streaming.set()
            for _ in range(100):
                write_bytes(pcm)
                time.sleep(0.05)
        else:
            write_bytes(pcm)

    eng.chat_handler = slow_chat
    eng.speech_handler = slow_speech
    url = eng.start()
    c = Chat(engine_url=url)
    try:
        cid = c.new()
        st, info, _ = c.call("POST", f"/conversations/{cid}/calls", {})
        assert st == 201
        ws = _TestWsClient(c.port, info["ws_path"])
        try:
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            ws.send_json({"type": "input.commit", "text": "Start talking slowly"})

            assert llm_streaming.wait(timeout=5.0)
            assert tts_streaming.wait(timeout=5.0)
            # Wait until client sees tts.start for epoch 1
            evs_before, _ = ws.collect_until(lambda e: e.get("type") == "tts.start")
            stale_epoch = evs_before[-1]["epoch"]
            assert stale_epoch == 1

            # Trigger immediate barge-in cancellation
            t0 = time.monotonic()
            ws.send_json({"type": "turn.cancel"})
            cancel_evs, _ = ws.collect_until(
                lambda e: e.get("type") == "turn.done" and e.get("epoch") == stale_epoch,
                timeout=5.0,
            )
            elapsed = time.monotonic() - t0
            assert elapsed < 2.0, f"barge-in took too long: {elapsed:.2f}s"
            assert any(
                e.get("type") == "state" and e.get("state") == "listening" and e.get("epoch") > stale_epoch
                for e in cancel_evs
            )
            tdone1 = next(e for e in cancel_evs if e.get("type") == "turn.done")
            assert tdone1["interrupted"] is True

            # Verify server sockets were actually aborted (no leak/hang)
            time.sleep(0.15)
            assert eng.chat_aborts >= 1 or eng.speech_aborts >= 1

            # Verify call_turns recorded interrupted=1
            st, state_obj, _ = c.call("GET", f"/conversations/{cid}/calls/{info['call_id']}")
            assert state_obj["turns"][0]["interrupted"] is True

            # Second turn works cleanly on the bumped epoch
            ws.send_json({"type": "input.commit", "text": "New topic now"})
            evs2, bins2 = ws.collect_until(
                lambda e: e.get("type") == "state" and e.get("state") == "listening"
            )
            tdone2 = next(e for e in evs2 if e.get("type") == "turn.done")
            assert tdone2["interrupted"] is False
            assert tdone2["epoch"] > stale_epoch
            assert "switching topic" in tdone2["text"]
            # No stale epoch audio mixed into turn 2
            assert all(p["epoch"] == tdone2["epoch"] for _, p in bins2)
        finally:
            ws.close()
    finally:
        c.close()
        eng.close()


# ================================================================== 8. 20-turn sliding window test
def test_20_turn_sliding_multimodal_window_never_exceeds_limits():
    eng = _MockOmniEngine()

    def fast_chat(body, send):
        send({"choices": [{"delta": {"content": "Acknowledged this turn cleanly and concisely now."}}]})
        send({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        send("[DONE]")

    eng.chat_handler = fast_chat
    url = eng.start()
    c = Chat(engine_url=url)
    try:
        cid = c.new()
        # Disable TTS only to keep 20 full turns super fast while testing full multimodal WS path
        st, info, _ = c.call("POST", f"/conversations/{cid}/calls", {"thinking": False, "tools": False})
        assert st == 201
        ws = _TestWsClient(c.port, info["ws_path"])
        try:
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            mic_pcm = _mic_pcm(400)
            for turn_no in range(1, 21):
                ws.send_binary(encode_mic_audio(turn_no, mic_pcm))
                # Send 2 distinct keyframes every single turn (40 frames over 20 turns!)
                ws.send_binary(encode_video_frame(turn_no * 2 - 1, 320, 240, f"\xff\xd8FRAME-{turn_no}-A\xff\xd9".encode("latin-1")))
                ws.send_binary(encode_video_frame(turn_no * 2, 320, 240, f"\xff\xd8FRAME-{turn_no}-B\xff\xd9".encode("latin-1")))
                ws.send_json({"type": "input.commit", "include_video": True})
                ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")

            assert len(eng.chat_requests) == 20
            for idx, req in enumerate(eng.chat_requests, start=1):
                msgs = req["messages"]
                total_images = 0
                total_audios = 0
                last_user_i = max(i for i, m in enumerate(msgs) if m.get("role") == "user")
                for i, m in enumerate(msgs):
                    content = m.get("content")
                    if not isinstance(content, list):
                        continue
                    for p in content:
                        if p.get("type") == "image_url":
                            assert i == last_user_i
                            total_images += 1
                        elif p.get("type") == "input_audio":
                            assert i == last_user_i, f"turn {idx}: historical input_audio leaked at msg {i}"
                            total_audios += 1
                assert total_images == 1, f"turn {idx}: expected only the current frame"
                assert total_audios == 1, f"turn {idx}: expected exactly 1 audio part, got {total_audios}"
        finally:
            ws.close()
    finally:
        c.close()
        eng.close()


def test_enforce_multimodal_limits_direct_invariant():
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": [
            {"type": "text", "text": "t1"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,1"}},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,2"}},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,3"}},
            {"type": "input_audio", "input_audio": {"data": "OLD", "format": "wav"}},
        ]},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": [
            {"type": "text", "text": "t2"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,4"}},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,5"}},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,6"}},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,7"}},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,8"}},
            {"type": "input_audio", "input_audio": {"data": "NEW1", "format": "wav"}},
            {"type": "input_audio", "input_audio": {"data": "NEW2", "format": "wav"}},
        ]},
    ]
    out = enforce_multimodal_limits(msgs, max_images=6, max_audios=1)
    imgs = [p["image_url"]["url"] for m in out if isinstance(m["content"], list)
            for p in m["content"] if p.get("type") == "image_url"]
    auds = [p["input_audio"]["data"] for m in out if isinstance(m["content"], list)
            for p in m["content"] if p.get("type") == "input_audio"]
    assert imgs == [f"data:image/jpeg;base64,{i}" for i in range(3, 9)]
    assert auds == ["NEW1"]


# ================================================================== 9. chat_forward CSWSH & principal
def test_chat_forward_cswsh_origin_check_and_principal_propagation():
    up = socket.socket()
    up.bind(("127.0.0.1", 0))
    up.listen(8)
    received_heads: list[bytes] = []

    def accept_loop():
        while True:
            try:
                s, _ = up.accept()
            except OSError:
                break
            head = b""
            while b"\r\n\r\n" not in head:
                d = s.recv(4096)
                if not d:
                    break
                head += d
            received_heads.append(head)
            if b"Upgrade: websocket" in head:
                s.sendall(
                    b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                    b"Connection: Upgrade\r\n\r\n"
                )
            else:
                s.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
            s.close()

    threading.Thread(target=accept_loop, daemon=True).start()

    os.environ["QSE_CHAT_FORWARD_KEY"] = KEY
    os.environ["QSE_CHAT_URL"] = f"http://127.0.0.1:{up.getsockname()[1]}"
    state = {"principal": None}

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        _status = None

        def log_message(self, *a):
            pass

        def _go(self, m):
            self._principal = state["principal"]
            if not chat_forward.route(self, m, None):
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def do_GET(self):
            self._go("GET")

        def do_POST(self):
            self._go("POST")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def raw_exchange(req_bytes: bytes) -> bytes:
        cl = socket.create_connection(("127.0.0.1", port), timeout=5)
        cl.sendall(req_bytes)
        out = b""
        while b"\r\n\r\n" not in out:
            d = cl.recv(4096)
            if not d:
                break
            out += d
        cl.close()
        return out

    try:
        # 1. Cross-site Sec-Fetch-Site on WS upgrade -> 403
        resp = raw_exchange(
            f"GET /v1/chat-app/conversations/c1/calls/k1/ws HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n"
            f"Sec-Fetch-Site: cross-site\r\n\r\n".encode()
        )
        assert resp.startswith(b"HTTP/1.1 403"), resp

        # 2. Mismatched Origin on WS upgrade -> 403 (CSWSH blocked)
        resp = raw_exchange(
            f"GET /v1/chat-app/conversations/c1/calls/k1/ws HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n"
            f"Origin: https://evil.example\r\n\r\n".encode()
        )
        assert resp.startswith(b"HTTP/1.1 403"), resp

        # 3. Null Origin on WS upgrade -> 403
        resp = raw_exchange(
            f"GET /v1/chat-app/conversations/c1/calls/k1/ws HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n"
            f"Origin: null\r\n\r\n".encode()
        )
        assert resp.startswith(b"HTTP/1.1 403"), resp

        # 4. Mismatched Origin on POST write -> 403
        resp = raw_exchange(
            f"POST /v1/chat-app/conversations HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\nOrigin: https://evil.example\r\n"
            f"Content-Length: 2\r\n\r\n{{}}".encode()
        )
        assert resp.startswith(b"HTTP/1.1 403"), resp
        assert len(received_heads) == 0

        # 5. Same-origin WS upgrade WITH authenticated principal propagates name & role
        state["principal"] = SimpleNamespace(name="operator-1", role="admin")
        resp = raw_exchange(
            f"GET /v1/chat-app/conversations/c1/calls/k1/ws HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n"
            f"Origin: http://127.0.0.1:{port}\r\nSec-Fetch-Site: same-origin\r\n"
            f"X-Tandem-Principal: forged\r\nX-Tandem-Principal-Role: forged\r\n\r\n".encode()
        )
        assert resp.startswith(b"HTTP/1.1 101"), resp
        head = received_heads[-1]
        assert b"X-Tandem-Principal: operator-1\r\n" in head, head
        assert b"X-Tandem-Principal-Role: admin\r\n" in head, head
        assert b"forged" not in head, head

        # 6. No principal falls back cleanly to X-Tandem-Principal: owner
        state["principal"] = None
        resp = raw_exchange(
            f"GET /v1/chat-app/conversations HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n\r\n".encode()
        )
        assert resp.startswith(b"HTTP/1.1 200"), resp
        head = received_heads[-1]
        assert b"X-Tandem-Principal: owner\r\n" in head, head
    finally:
        srv.shutdown()
        srv.server_close()
        up.close()


# ================================================================== 10. Lifecycle, REST cancel, SSE, inline <think>, web_search & purge
def test_live_call_rest_delete_replace_conflict_inline_think_and_sse():
    eng = _MockOmniEngine()

    def think_tag_chat(body, send):
        has_tool = any(m.get("role") == "tool" for m in body.get("messages") or [])
        if not has_tool:
            # Split <think> tag across small deltas, then trigger web_search
            for piece in ("<th", "ink>checking", " live weather</th", "ink>"):
                send({"choices": [{"delta": {"content": piece}}]})
            send({"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "tc_ws_1", "type": "function",
                "function": {"name": "web_search", "arguments": "{\"query\":\"Berlin weather\"}"},
            }]}}]})
            send({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
            send("[DONE]")
        else:
            tool_msg = next(m for m in reversed(body["messages"]) if m.get("role") == "tool")
            assert "Sunny 22C" in tool_msg["content"]
            send({"choices": [{"delta": {"content": "It is sunny and twenty two degrees in Berlin today."}}]})
            send({"choices": [{"delta": {}, "finish_reason": "stop"}]})
            send("[DONE]")

    eng.chat_handler = think_tag_chat
    url = eng.start()
    c = Chat(engine_url=url)
    try:
        cid = c.new()
        # Enable web_search with a local stubbed search runner
        c.svc.web_search_settings = lambda _s: {"provider": "duckduckgo", "max_results": 5}
        c.svc.run_web_search = lambda _cid, q, _mr=None: {
            "provider": "duckduckgo",
            "query": q,
            "results": [{"title": "Weather", "url": "https://weather.example/berlin",
                         "snippet": "Sunny 22C in Berlin right now"}],
        }

        sse = c.events(cid)
        sse.until(lambda f: f[1] == "current")

        st, info, _ = c.call("POST", f"/conversations/{cid}/calls", {})
        assert st == 201
        ws = _TestWsClient(c.port, info["ws_path"])
        try:
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")

            # replace=False returns 409 while WS is active
            st_c, err_c, _ = c.call("POST", f"/conversations/{cid}/calls", {"replace": False})
            assert st_c == 409 and err_c["error"]["type"] == "call_active"

            # Commit turn -> inline <think> routed to thinking.delta + web_search spoken cue + SSE updates
            ws.send_json({"type": "input.commit", "text": "What is the weather in Berlin?"})
            evs, _ = ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")

            think_text = "".join(e["text"] for e in evs if e.get("type") == "thinking.delta")
            asst_text = "".join(e["text"] for e in evs if e.get("type") == "assistant.delta")
            assert "checking live weather" in think_text
            assert "checking live weather" not in asst_text
            assert "<think>" not in asst_text
            spoken = [r["input"] for r in eng.speech_requests]
            assert any("look that up" in s.lower() for s in spoken), spoken
            assert all("checking live weather" not in s for s in spoken), spoken

            # Conversation SSE stream received live message.created events for both user & assistant
            sse_frames = sse.until(lambda f: f[1] == "message.created" and '"role":"assistant"' in f[2])
            assert any(f[1] == "message.created" and '"role":"user"' in f[2] for f in sse_frames)

            # REST cancel endpoint works and bumps epoch
            st_can, can_obj, _ = c.call("POST", f"/conversations/{cid}/calls/{info['call_id']}/cancel", {})
            assert st_can == 200 and can_obj["epoch"] >= 2

            # REST DELETE ends the call cleanly and closes the WS
            st_del, del_obj, _ = c.call("DELETE", f"/conversations/{cid}/calls/{info['call_id']}")
            assert st_del == 200 and del_obj["status"] == "ended" and del_obj["ended_at"]

            # Historical GET still returns durable session + turns from SQLite
            st_get, hist_obj, _ = c.call("GET", f"/conversations/{cid}/calls/{info['call_id']}")
            assert st_get == 200 and hist_obj["status"] == "ended" and len(hist_obj["turns"]) == 1
        finally:
            ws.close()
            sse.close()

        # Purging conversation cleans call_sessions and call_turns without FK error
        st_p, _, _ = c.call("DELETE", f"/conversations/{cid}?forever=1")
        assert st_p == 204
        assert c.svc.store.one("SELECT COUNT(*) FROM call_sessions WHERE conversation_id = ?", (cid,))[0] == 0
        assert c.svc.store.one("SELECT COUNT(*) FROM call_turns WHERE conversation_id = ?", (cid,))[0] == 0
    finally:
        c.close()
        eng.close()


# ================================================================== 11. Astra 6.3 P0 #1: Interrupted turn late finalization never rewinds head
def test_interrupted_turn_late_finalization_never_overwrites_newer_history():
    eng = _MockOmniEngine()
    turn1_started = threading.Event()
    turn1_cancelled_in_persist = threading.Event()
    allow_turn1_finalize = threading.Event()
    call_no = {"n": 0}

    def chat_handler(body, send):
        call_no["n"] += 1
        if call_no["n"] == 1:
            send({"choices": [{"delta": {"content": "Partial answer one"}}]})
            turn1_started.set()
            for _ in range(100):
                time.sleep(0.05)
                send({"choices": [{"delta": {"content": " more"}}]})
            send({"choices": [{"delta": {}, "finish_reason": "stop"}]})
            send("[DONE]")
        else:
            send({"choices": [{"delta": {"content": "Complete answer two right here."}}]})
            send({"choices": [{"delta": {}, "finish_reason": "stop"}]})
            send("[DONE]")

    eng.chat_handler = chat_handler
    url = eng.start()
    c = Chat(engine_url=url)
    try:
        cid = c.new()
        st, info, _ = c.call("POST", f"/conversations/{cid}/calls", {"thinking": False, "tools": False})
        assert st == 201
        sess = c.svc.calls.by_id[info["call_id"]]

        orig_persist = sess._persist_turn_assistant

        def delayed_persist(conv, turn, parts, msg_status, *, stats=None):
            if turn.epoch == 1:
                turn1_cancelled_in_persist.set()
                allow_turn1_finalize.wait(timeout=10.0)
            return orig_persist(conv, turn, parts, msg_status, stats=stats)

        sess._persist_turn_assistant = delayed_persist

        ws = _TestWsClient(c.port, info["ws_path"])
        try:
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")

            # Start Turn 1 and wait until it is mid-stream
            ws.send_json({"type": "input.commit", "text": "First question"})
            assert turn1_started.wait(timeout=5.0)

            # Interrupt Turn 1 -> its finalization blocks in delayed_persist
            ws.send_json({"type": "turn.cancel"})
            assert turn1_cancelled_in_persist.wait(timeout=5.0)

            # Run Turn 2 to full completion BEFORE Turn 1 finishes persisting!
            ws.send_json({"type": "input.commit", "text": "Second question"})
            evs2, _ = ws.collect_until(
                lambda e: e.get("type") == "turn.done" and e.get("epoch", 0) > 1
            )
            tdone2 = next(e for e in evs2 if e.get("type") == "turn.done" and e.get("epoch", 0) > 1)
            assert tdone2["interrupted"] is False
            assert "Complete answer two" in tdone2["text"]

            # Now allow Turn 1 to finalize LATE
            allow_turn1_finalize.set()
            ws.collect_until(lambda e: e.get("type") == "turn.done" and e.get("epoch") == 1)

            # Active branch MUST still end at Turn 2's assistant message and include Turn 2 Q&A!
            snap = c.snap(cid)
            assert snap["head_id"] == tdone2["assistant_message_id"]
            texts = [
                "".join(p.get("text", "") for p in m["parts"] if p.get("type") == "text")
                for m in snap["messages"]
            ]
            assert "Second question" in texts, texts
            assert any("Complete answer two" in t for t in texts), texts
            assert "First question" in texts, texts

            # Verify call_turns recorded turn 1 interrupted=True and turn 2 interrupted=False
            st_g, view, _ = c.call("GET", f"/conversations/{cid}/calls/{info['call_id']}")
            assert st_g == 200 and len(view["turns"]) == 2
            assert view["turns"][0]["interrupted"] is True
            assert view["turns"][1]["interrupted"] is False
        finally:
            allow_turn1_finalize.set()
            ws.close()
    finally:
        c.close()
        eng.close()


# ================================================================== 12. Astra 6.3 P0 #3: media.clear, clear_video, and frame seq deduplication
def test_media_clear_and_video_ring_deduplication_prevent_stale_leaks():
    eng = _MockOmniEngine()
    url = eng.start()
    c = Chat(engine_url=url)
    try:
        cid = c.new()
        st, info, _ = c.call("POST", f"/conversations/{cid}/calls", {"thinking": False, "tools": False})
        assert st == 201
        ws = _TestWsClient(c.port, info["ws_path"])
        try:
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")

            # 1. Buffer mic PCM, then clear audio -> next text turn must NOT leak audio
            ws.send_binary(encode_mic_audio(1, b"\x01\x02" * 800))
            ws.send_json({"type": "media.clear", "audio": True})
            ws.send_json({"type": "input.commit", "text": "Text only after mute", "include_video": False})
            evs1, _ = ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            t1 = next(e for e in evs1 if e.get("type") == "turn.start")
            assert t1["has_audio"] is False
            last_content = eng.chat_requests[-1]["messages"][-1]["content"]
            assert isinstance(last_content, str)

            # 2. Send one video frame (seq=10), commit turn 2 -> attaches 1 frame;
            #    commit turn 3 with NO new frames -> must NOT re-attach the frozen frame!
            ws.send_binary(encode_video_frame(10, 320, 240, b"\xff\xd8FRAME10\xff\xd9"))
            ws.send_json({"type": "input.commit", "text": "Describe frame 10", "include_video": True})
            evs2, _ = ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            t2 = next(e for e in evs2 if e.get("type") == "turn.start")
            assert t2["frames_attached"] == 1

            ws.send_json({"type": "input.commit", "text": "Followup without new frame", "include_video": True})
            evs3, _ = ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            t3 = next(e for e in evs3 if e.get("type") == "turn.start")
            assert t3["frames_attached"] == 0

            # 3. Buffer another video frame (seq=11), then disable video + clear_video + media.clear
            #    -> next turn must have ZERO image_url parts anywhere in messages (ring + prior keyframes cleared)
            ws.send_binary(encode_video_frame(11, 320, 240, b"\xff\xd8FRAME11\xff\xd9"))
            ws.send_json({"type": "call.settings", "video_enabled": False, "clear_video": True})
            ws.collect_until(lambda e: e.get("type") == "session.ready")
            ws.send_json({"type": "media.clear", "video": True})
            ws.send_json({"type": "input.commit", "text": "After stopping screen share"})
            evs4, _ = ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            t4 = next(e for e in evs4 if e.get("type") == "turn.start")
            assert t4["frames_attached"] == 0
            req4 = eng.chat_requests[-1]
            imgs_in_req4 = [
                p for m in req4["messages"] if isinstance(m.get("content"), list)
                for p in m["content"] if p.get("type") == "image_url"
            ]
            assert imgs_in_req4 == [], imgs_in_req4
        finally:
            ws.close()
    finally:
        c.close()
        eng.close()


# ================================================================== 13. Astra 6.3 P1: SpeechStream.close unblocks detached socket
def test_speech_stream_close_unblocks_detached_http_client_socket():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)
    port = srv.getsockname()[1]
    release_srv = threading.Event()

    def serve_one():
        conn, _ = srv.accept()
        try:
            buf = b""
            while b"\r\n\r\n" not in buf:
                d = conn.recv(4096)
                if not d:
                    break
                buf += d
            # Connection: close without Content-Length makes http.client detach conn.sock -> None!
            conn.sendall(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: audio/wav\r\n"
                b"Connection: close\r\n\r\n"
            )
            release_srv.wait(timeout=15.0)
        finally:
            conn.close()

    srv_t = threading.Thread(target=serve_one, daemon=True)
    srv_t.start()
    try:
        eng = Engine(f"http://127.0.0.1:{port}")
        stream = eng.speech({"model": "omni", "input": "hello"}, timeout=15.0)
        # Verify http.client truly detached conn.sock
        assert stream.conn.sock is None
        assert stream._sock is not None

        reading = threading.Event()
        done = threading.Event()

        def reader():
            reading.set()
            try:
                for _ in stream.iter_chunks(4096):
                    pass
            except Exception:                                       # noqa: BLE001
                pass
            finally:
                done.set()

        rt = threading.Thread(target=reader, daemon=True)
        rt.start()
        assert reading.wait(timeout=2.0)
        time.sleep(0.1)
        assert not done.is_set()

        t0 = time.monotonic()
        stream.close()
        assert done.wait(timeout=1.5), "SpeechStream.close() failed to unblock detached socket read"
        assert (time.monotonic() - t0) < 1.5
    finally:
        release_srv.set()
        srv.close()


# ================================================================== 14. Astra 6.3 P1: TTS timeout invalidates epoch & drains clauses
def test_tts_timeout_aborts_stream_drains_clauses_and_emits_error():
    eng = _MockOmniEngine()
    release_tts = threading.Event()

    def two_clause_chat(body, send):
        send({"choices": [{"delta": {
            "content": "First spoken clause is long enough to trigger immediate TTS synthesis right away. "
                       "Second spoken clause should stay queued and be discarded after timeout."
        }}]})
        send({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        send("[DONE]")

    def hanging_speech(body, write_bytes):
        pcm = struct.pack("<1200h", *[100] * 1200)
        write_bytes(_make_streaming_wav(pcm, sample_rate=24000))
        # Stall on the first clause until aborted or released
        release_tts.wait(timeout=15.0)

    eng.chat_handler = two_clause_chat
    eng.speech_handler = hanging_speech
    url = eng.start()
    c = Chat(engine_url=url)
    try:
        cid = c.new()
        st, info, _ = c.call("POST", f"/conversations/{cid}/calls", {"thinking": False, "tools": False})
        assert st == 201
        sess = c.svc.calls.by_id[info["call_id"]]
        sess.TTS_WAIT_TIMEOUT_S = 0.25

        ws = _TestWsClient(c.port, info["ws_path"])
        try:
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            t0 = time.monotonic()
            ws.send_json({"type": "input.commit", "text": "Trigger TTS timeout"})

            evs, _ = ws.collect_until(
                lambda e: e.get("type") == "state" and e.get("state") == "error",
                timeout=5.0,
            )
            assert (time.monotonic() - t0) < 3.0
            types = [e["type"] for e in evs]
            assert "tts.start" in types
            assert "tts.end" in types
            assert "turn.error" in types
            assert "turn.done" in types

            terr = next(e for e in evs if e["type"] == "turn.error")
            assert terr["code"] == "tts_timeout"
            assert next(e for e in evs if e["type"] == "turn.done")["status"] == "partial"
            state_err = next(e for e in evs if e["type"] == "state" and e["state"] == "error")
            assert state_err["epoch"] > 1  # epoch bumped to invalidate timed-out turn audio!

            # Second queued clause must NEVER have been sent to /v1/audio/speech
            time.sleep(0.15)
            assert len(eng.speech_requests) == 1
        finally:
            release_tts.set()
            ws.close()
    finally:
        release_tts.set()
        c.close()
        eng.close()


# ================================================================== 15. Astra 6.3 P1: JSON & trailing WAV LIST chunks never emit PCM
def test_non_audio_json_and_trailing_wav_list_chunks_never_emit_pcm():
    # 1. Direct wav_stream_to_pcm16 rejects JSON unless allow_raw_pcm=True
    try:
        list(wav_stream_to_pcm16([b'{"error":"backend unavailable"}']))
        raise AssertionError("expected ValueError on JSON bytes")
    except ValueError:
        pass

    # 2. Trailing LIST/INFO metadata after declared data_size MUST NOT be emitted as PCM
    raw_pcm = struct.pack("<100h", *[i * 11 - 500 for i in range(100)])
    wav_bytes = pcm16_to_wav(raw_pcm, sample_rate=24000, channels=1)
    list_body = b"INFOISFT\x08\x00\x00\x00Lavf60.0"
    trailing_list = b"LIST" + struct.pack("<I", len(list_body)) + list_body
    junk_chunk = b"JUNK" + struct.pack("<I", 8) + b"ZZZZZZZZ"
    combined = wav_bytes + trailing_list + junk_chunk

    # Split across awkward boundaries including mid-data and mid-LIST
    chunks = [combined[i:i + 17] for i in range(0, len(combined), 17)]
    parts = list(wav_stream_to_pcm16(chunks))
    emitted = b"".join(p for _, p in parts)
    assert emitted == raw_pcm, f"expected {len(raw_pcm)} bytes, got {len(emitted)}"

    # 3. End-to-end call WS: HTTP 200 JSON body from /v1/audio/speech produces ZERO 0x03 frames
    eng = _MockOmniEngine()
    eng.speech_content_type = "application/json; charset=utf-8"
    eng.speech_handler = lambda _body, write: write(b'{"error":"not audio at all"}')
    url = eng.start()
    c = Chat(engine_url=url)
    try:
        cid = c.new()
        st, info, _ = c.call("POST", f"/conversations/{cid}/calls", {"thinking": False, "tools": False})
        assert st == 201
        ws = _TestWsClient(c.port, info["ws_path"])
        try:
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            ws.send_json({"type": "input.commit", "text": "Say something with broken JSON TTS"})
            evs, bins = ws.collect_until(
                lambda e: e.get("type") == "state" and e.get("state") == "listening"
            )
            assert bins == [], f"expected zero binary TTS frames for JSON response, got {len(bins)}"
            assert any(
                e.get("type") == "turn.error" and e.get("code") == "tts_invalid_audio"
                for e in evs
            ), evs
        finally:
            ws.close()
    finally:
        c.close()
        eng.close()


# ================================================================== 16. Astra 6.3 P1: Truncated streams never dispatch tools + tool_step_limit
def test_truncated_stream_never_dispatches_tools_and_step_limit_errors():
    eng = _MockOmniEngine()
    mode = {"case": "length"}

    def chat_handler(body, send):
        if mode["case"] == "length":
            send({"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "tc_trunc_1", "type": "function",
                "function": {"name": "write_file", "arguments": "{\"path\":\"bad.txt\",\"content\":\"oops\"}"},
            }]}}]})
            send({"choices": [{"delta": {}, "finish_reason": "length"}]})
            send("[DONE]")
        elif mode["case"] == "eof":
            send({"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "tc_eof_1", "type": "function",
                "function": {"name": "write_file", "arguments": "{\"path\":\"bad2.txt\",\"content\":\"oops\"}"},
            }]}}]})
            # Premature EOF: neither finish_reason nor [DONE]
        elif mode["case"] == "loop":
            send({"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": f"tc_loop_{len(eng.chat_requests)}", "type": "function",
                "function": {"name": "read_file", "arguments": "{\"path\":\"notes.txt\"}"},
            }]}}]})
            send({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
            send("[DONE]")

    eng.chat_handler = chat_handler
    url = eng.start()
    c = Chat(engine_url=url)
    try:
        cid = c.new()
        c.svc.workspace(cid).write("notes.txt", b"hello\n")
        c.svc.update_settings(cid, {"tools": ["read_file", "write_file"]})
        # Allow write_file automatically so if it WERE dispatched, it would actually execute!
        c.ok("PUT", f"/conversations/{cid}/permission-mode", {"mode": "yolo"})

        st, info, _ = c.call("POST", f"/conversations/{cid}/calls", {"thinking": False, "tools_enabled": True})
        assert st == 201
        ws = _TestWsClient(c.port, info["ws_path"])
        try:
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")

            # Case A: finish_reason="length" -> MUST NOT invoke write_file
            mode["case"] = "length"
            ws.send_json({"type": "input.commit", "text": "Write file truncated"})
            evs_a, _ = ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "error")
            assert not any(e.get("type") == "tool.call" for e in evs_a)
            assert any(e.get("type") == "turn.error" and e.get("code") == "truncated_stream" for e in evs_a)
            assert not os.path.exists(os.path.join(c.svc.workspace(cid).root, "bad.txt"))

            # Case B: premature EOF without [DONE]/finish_reason -> MUST NOT invoke write_file
            mode["case"] = "eof"
            ws.send_json({"type": "input.commit", "text": "Write file eof"})
            evs_b, _ = ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "error")
            assert not any(e.get("type") == "tool.call" for e in evs_b)
            assert any(e.get("type") == "turn.error" and e.get("code") == "truncated_stream" for e in evs_b)
            assert not os.path.exists(os.path.join(c.svc.workspace(cid).root, "bad2.txt"))

            # Case C: MAX_CALL_TOOL_STEPS reached with pending tool calls -> emits tool_step_limit
            mode["case"] = "loop"
            ws.send_json({"type": "input.commit", "text": "Loop tools forever"})
            evs_c, _ = ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "error")
            assert any(e.get("type") == "turn.error" and e.get("code") == "tool_step_limit" for e in evs_c)
        finally:
            ws.close()
    finally:
        c.close()
        eng.close()


# ================================================================== 17. Astra 6.3 P1: CallWs.close never deadlocks on stalled writer
def test_call_ws_close_does_not_deadlock_on_stalled_writer():
    s1, s2 = socket.socketpair()
    try:
        handler = SimpleNamespace(
            rfile=s1.makefile("rb"),
            wfile=s1.makefile("wb"),
            connection=s1,
        )
        ws_conn = WsConn(handler)
        call_ws = CallWs(ws_conn)

        # Hold ws_conn.lock on another thread to simulate a writer blocked in kernel write()
        locked = threading.Event()
        release = threading.Event()

        def stall_writer():
            with ws_conn.lock:
                locked.set()
                release.wait(timeout=10.0)

        wt = threading.Thread(target=stall_writer, daemon=True)
        wt.start()
        assert locked.wait(timeout=2.0)

        t0 = time.monotonic()
        call_ws.close()
        elapsed = time.monotonic() - t0
        assert elapsed < 1.5, f"CallWs.close() deadlocked/stalled: {elapsed:.2f}s"
        assert call_ws.closed is True

        # Peer sees EOF immediately because socket was shut down directly
        s2.settimeout(1.0)
        assert s2.recv(16) == b""
        release.set()
        wt.join(timeout=2.0)
    finally:
        s1.close()
        s2.close()


# ================================================================== 18. Astra 6.3 P1: Lazy TTS worker, unattached timeout, displaced WS finally
def test_session_lazy_tts_unattached_expiry_and_displaced_ws_replacement():
    eng = _MockOmniEngine()
    url = eng.start()
    c = Chat(engine_url=url)
    orig_timeout = CallSession.UNATTACHED_TIMEOUT_S
    try:
        cid = c.new()

        # 1. Unattached session does NOT spawn TTS thread and auto-expires after UNATTACHED_TIMEOUT_S
        CallSession.UNATTACHED_TIMEOUT_S = 0.2
        st, info_unatt, _ = c.call("POST", f"/conversations/{cid}/calls", {})
        assert st == 201
        sess_unatt = c.svc.calls.by_id[info_unatt["call_id"]]
        assert sess_unatt._tts_thread is None
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and (
            not sess_unatt.ended or info_unatt["call_id"] in c.svc.calls.by_id
        ):
            time.sleep(0.05)
        assert sess_unatt.ended is True
        assert info_unatt["call_id"] not in c.svc.calls.by_id

        # 2. Displaced WS finally block MUST NOT tear down its replacement WS!
        CallSession.UNATTACHED_TIMEOUT_S = 60.0
        st, info, _ = c.call("POST", f"/conversations/{cid}/calls", {"thinking": False, "tools": False})
        assert st == 201
        ws1 = _TestWsClient(c.port, info["ws_path"])
        try:
            ws1.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")

            # Attach WS #2 to the same call -> displaces WS #1
            ws2 = _TestWsClient(c.port, info["ws_path"])
            try:
                ws2.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
                # Wait briefly for WS #1's serve_ws finally block to execute
                time.sleep(0.2)

                # Session MUST still be active and WS #2 MUST complete a turn cleanly!
                sess = c.svc.calls.by_id.get(info["call_id"])
                assert sess is not None and not sess.ended
                ws2.send_json({"type": "input.commit", "text": "Hello on replacement socket"})
                evs, _ = ws2.collect_until(
                    lambda e: e.get("type") == "state" and e.get("state") == "listening"
                )
                assert any(e.get("type") == "turn.done" and not e.get("interrupted") for e in evs)
            finally:
                ws2.close()
        finally:
            ws1.close()
    finally:
        CallSession.UNATTACHED_TIMEOUT_S = orig_timeout
        c.close()
        eng.close()


# ================================================================== 19. Astra 6.3 P1: Concurrent SQLite V8 -> V9 migration race
def test_concurrent_v8_to_v9_migration_succeeds_across_connections():
    d = tempfile.mkdtemp(prefix="chatd-v9-race-")
    path = os.path.join(d, "chat.sqlite3")
    try:
        v8_migs = {k: v for k, v in MIGRATIONS.items() if k <= 8}
        s8 = Store(path, migrations=v8_migs)
        assert s8.schema_version == 8
        s8.db.close()

        n_workers = 4
        barrier = threading.Barrier(n_workers)
        results: list[tuple[int, list[int]]] = []
        errors: list[Exception] = []
        rlock = threading.Lock()

        def open_store():
            try:
                barrier.wait(timeout=5.0)
                st = Store(path)
                try:
                    with rlock:
                        results.append((st.schema_version, list(st.migrated)))
                finally:
                    st.db.close()
            except Exception as exc:                                # noqa: BLE001
                with rlock:
                    errors.append(exc)

        threads = [threading.Thread(target=open_store) for _ in range(n_workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15.0)

        assert errors == [], f"concurrent migration failed: {errors!r}"
        assert len(results) == n_workers
        assert all(ver == 9 for ver, _ in results)
        # Exactly one connection actually applied migration 9; the others saw v9 cleanly
        assert sum(1 for _, migs in results if migs == [9]) == 1
        assert sum(1 for _, migs in results if migs == []) == n_workers - 1
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ================================================================== 20. Astra 6.3 P1: Explicit negative capabilities & loaded preference
def test_explicit_negative_capabilities_override_name_hint_and_prefer_loaded():
    meta = inspect_model_modalities({
        "id": "omni-text-only",
        "capabilities": {"audio_in": False, "tts": False},
    })
    assert meta["audio_in"] is False
    assert meta["audio_out"] is False
    assert meta["tts_available"] is False
    assert meta["is_omni"] is False
    assert meta["modalities"]["tts"] is False
    assert meta["modalities"]["audio_in"] is False

    chosen, _tts_m, tts_ok = select_call_model(
        [{"id": "omni-text-only", "capabilities": {"audio_in": False, "tts": False}}],
        None,
        None,
    )
    assert chosen["id"] == "omni-text-only"
    assert chosen["is_omni"] is False
    assert tts_ok is False

    # Prefer loaded omni model over unloaded omni model
    models = [
        {
            "id": "minicpm-o-unloaded",
            "tandem": {
                "loaded": False,
                "capabilities": {"vision": True, "audio_in": True, "audio_out": True, "tts": True},
            },
        },
        {
            "id": "minicpm-o-loaded",
            "tandem": {
                "loaded": True,
                "capabilities": {"vision": True, "audio_in": True, "audio_out": True, "tts": True},
            },
        },
    ]
    picked, tts_model, tts_avail = select_call_model(models, None, None)
    assert picked["id"] == "minicpm-o-loaded"
    assert tts_model == "minicpm-o-loaded"
    assert tts_avail is True


# ================================================================== 21. Astra 6.3 P2: Startup crash recovery & consistent historical GET /calls/{id}
def test_startup_crash_recovery_and_consistent_historical_call_view():
    eng = _MockOmniEngine()
    url = eng.start()
    d = tempfile.mkdtemp(prefix="chatd-call-recover-")
    try:
        svc1 = Service(d, engine_url=url, log=lambda *_: None)
        cid = svc1.create({})["id"]
        # Simulate crash leftovers: active + starting call_sessions, running call_turn, streaming message
        svc1.store.run(
            "INSERT INTO messages (id, conversation_id, parent_id, role, created, status, parts) "
            "VALUES ('m_asst_crash', ?, NULL, 'assistant', 1000, 'streaming', '[]')",
            (cid,),
        )
        svc1.store.run(
            "INSERT INTO call_sessions (id, conversation_id, model, status, started, mode, thinking, tools_enabled) "
            "VALUES ('cs_active', ?, 'minicpm-o-4.5', 'active', 1000, 'video', 1, 1)",
            (cid,),
        )
        svc1.store.run(
            "INSERT INTO call_sessions (id, conversation_id, model, status, started, mode, thinking, tools_enabled) "
            "VALUES ('cs_starting', ?, 'minicpm-o-4.5', 'starting', 1001, 'audio', 0, 0)",
            (cid,),
        )
        svc1.store.run(
            "INSERT INTO call_turns (id, call_id, conversation_id, epoch, assistant_message_id, started, status) "
            "VALUES ('ct_run', 'cs_active', ?, 2, 'm_asst_crash', 1005, 'running')",
            (cid,),
        )
        svc1.close()

        # Boot a fresh Service on the same data_dir -> startup recovery marks leftovers interrupted
        svc2 = Service(d, engine_url=url, log=lambda *_: None)
        try:
            r1 = svc2.store.one("SELECT status, ended FROM call_sessions WHERE id = 'cs_active'")
            r2 = svc2.store.one("SELECT status, ended FROM call_sessions WHERE id = 'cs_starting'")
            rt = svc2.store.one("SELECT status, interrupted, ended FROM call_turns WHERE id = 'ct_run'")
            rm = svc2.store.one("SELECT status FROM messages WHERE id = 'm_asst_crash'")
            assert r1["status"] == "interrupted" and r1["ended"] is not None
            assert r2["status"] == "interrupted" and r2["ended"] is not None
            assert rt["status"] == "interrupted" and rt["interrupted"] == 1 and rt["ended"] is not None
            assert rm["status"] == "interrupted"

            # Historical GET /calls/{call_id} MUST return all consistent fields!
            hist = svc2.calls.get(cid, "cs_active")
            for key in (
                "ws_path", "state", "epoch", "video_enabled", "speak_tool_cues",
                "tts_available", "audio_in", "modalities", "available_tools", "protocol_version",
            ):
                assert key in hist, f"missing consistent field {key!r} on historical call view"
            assert hist["state"] == "ended"
            assert hist["epoch"] == 2
            assert hist["protocol_version"] == PROTOCOL_VERSION
        finally:
            svc2.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)
        eng.close()


# ================================================================== 22. Round-2 P0 #1: Cancelled turn delayed BEFORE placeholder insertion
def test_cancelled_turn_delayed_before_placeholder_never_rewinds_head():
    eng = _MockOmniEngine()
    turn1_entered = threading.Event()
    release_turn1 = threading.Event()

    def chat_handler(body, send):
        send({"choices": [{"delta": {"content": "Turn two answer wins cleanly."}}]})
        send({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        send("[DONE]")

    eng.chat_handler = chat_handler
    url = eng.start()
    c = Chat(engine_url=url)
    try:
        cid = c.new()
        st, info, _ = c.call("POST", f"/conversations/{cid}/calls", {"thinking": False, "tools": False})
        assert st == 201
        sess = c.svc.calls.by_id[info["call_id"]]
        orig_begin = sess._begin_turn_messages

        def delayed_begin(conv, turn, user_display):
            if turn.epoch == 1:
                turn1_entered.set()
                release_turn1.wait(timeout=10.0)
            return orig_begin(conv, turn, user_display)

        sess._begin_turn_messages = delayed_begin

        ws = _TestWsClient(c.port, info["ws_path"])
        try:
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")

            # Turn 1 starts but blocks BEFORE placeholder insertion
            ws.send_json({"type": "input.commit", "text": "Delayed turn one"})
            assert turn1_entered.wait(timeout=5.0)

            # Cancel Turn 1 while it is still delayed before _begin_turn_messages
            ws.send_json({"type": "turn.cancel"})
            ws.collect_until(
                lambda e: e.get("type") == "state" and e.get("state") == "listening" and e.get("epoch", 0) >= 2
            )

            # Turn 2 runs to full completion before Turn 1 resumes
            ws.send_json({"type": "input.commit", "text": "Winning turn two"})
            evs2, _ = ws.collect_until(
                lambda e: e.get("type") == "state" and e.get("state") == "listening"
            )
            tdone2 = next(e for e in evs2 if e.get("type") == "turn.done" and e.get("epoch", 0) > 1)
            assert tdone2["interrupted"] is False
            assert "Turn two answer wins cleanly." in tdone2["text"]

            # Now resume cancelled Turn 1
            release_turn1.set()
            evs1, _ = ws.collect_until(
                lambda e: e.get("type") == "turn.done" and e.get("epoch") == 1,
                timeout=5.0,
            )
            tdone1 = next(e for e in evs1 if e.get("type") == "turn.done" and e.get("epoch") == 1)
            assert tdone1["interrupted"] is True
            assert tdone1["assistant_message_id"] is None

            # Active branch head MUST remain Turn 2's answer; Turn 1 must NOT have inserted rows
            snap = c.snap(cid)
            assert snap["head_id"] == tdone2["assistant_message_id"]
            texts = [
                "".join(p.get("text", "") for p in m["parts"] if p.get("type") == "text")
                for m in snap["messages"]
            ]
            assert "Winning turn two" in texts
            assert any("Turn two answer wins cleanly." in t for t in texts)
            assert "Delayed turn one" not in texts
            assert c.svc.store.one(
                "SELECT COUNT(*) FROM messages WHERE conversation_id = ? AND status = 'streaming'",
                (cid,),
            )[0] == 0
            st_g, view, _ = c.call("GET", f"/conversations/{cid}/calls/{info['call_id']}")
            assert st_g == 200 and len(view["turns"]) == 1
            assert view["turns"][0]["status"] == "completed"
        finally:
            release_turn1.set()
            ws.close()
    finally:
        c.close()
        eng.close()


# ================================================================== 23. Round-2 P0 #3: Delayed worker after media.clear cannot repopulate _recent_turn_frames
def test_delayed_worker_after_media_clear_cannot_repopulate_recent_turn_frames():
    eng = _MockOmniEngine()
    built_turn1 = threading.Event()
    allow_turn1_continue = threading.Event()
    url = eng.start()
    c = Chat(engine_url=url)
    try:
        cid = c.new()
        st, info, _ = c.call("POST", f"/conversations/{cid}/calls", {"thinking": False, "tools": False})
        assert st == 201
        sess = c.svc.calls.by_id[info["call_id"]]
        orig_build = sess._build_messages

        def delayed_build(branch_before, turn, *, settings, model_info, tool_names):
            res = orig_build(
                branch_before, turn, settings=settings, model_info=model_info, tool_names=tool_names
            )
            if turn.epoch == 1:
                built_turn1.set()
                allow_turn1_continue.wait(timeout=10.0)
            return res

        sess._build_messages = delayed_build

        ws = _TestWsClient(c.port, info["ws_path"])
        try:
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")

            # Send frame and commit Turn 1 -> blocks right before appending to _recent_turn_frames
            ws.send_binary(encode_video_frame(1, 320, 240, b"\xff\xd8SECRET_SCREEN\xff\xd9"))
            ws.send_json({"type": "input.commit", "text": "Look at screen", "include_video": True})
            assert built_turn1.wait(timeout=5.0)

            # Clear video while Turn 1 worker is delayed before _recent_turn_frames.append
            ws.send_json({"type": "media.clear", "video": True})
            # Wait briefly so WS thread processes media.clear before releasing worker
            ws.send_json({"type": "ping", "t": 99})
            ws.collect_until(lambda e: e.get("type") == "pong" and e.get("t") == 99)

            allow_turn1_continue.set()
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")

            # _recent_turn_frames MUST stay empty after Turn 1 finishes
            assert list(sess._recent_turn_frames) == []

            # Turn 2 with include_video=True MUST NOT receive the cleared frame as prior history
            ws.send_json({"type": "input.commit", "text": "Next turn after clear", "include_video": True})
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            req2 = eng.chat_requests[-1]
            imgs2 = [
                p for m in req2["messages"] if isinstance(m.get("content"), list)
                for p in m["content"] if p.get("type") == "image_url"
            ]
            assert imgs2 == [], imgs2
        finally:
            allow_turn1_continue.set()
            ws.close()
    finally:
        c.close()
        eng.close()


# ================================================================== 24. Round-2 P1 #6: TTS synthesis error bumps epoch, drains queue, persists partial
def test_tts_synthesis_error_bumps_epoch_drains_queue_and_persists_partial_turn():
    eng = _MockOmniEngine()
    eng.speech_status = 500
    eng.speech_content_type = "application/json"
    eng.speech_handler = lambda _body, write: write(b'{"error":{"message":"tts crashed"}}')

    def two_clause_chat(body, send):
        send({"choices": [{"delta": {
            "content": "First complete sentence triggers immediate TTS synthesis right away. "
                       "Second complete sentence is queued behind it and must be drained on error."
        }}]})
        send({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        send("[DONE]")

    eng.chat_handler = two_clause_chat
    url = eng.start()
    c = Chat(engine_url=url)
    try:
        cid = c.new()
        st, info, _ = c.call("POST", f"/conversations/{cid}/calls", {"thinking": False, "tools": False})
        assert st == 201
        ws = _TestWsClient(c.port, info["ws_path"])
        try:
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            ws.send_json({"type": "input.commit", "text": "Trigger TTS 500"})
            evs, bins = ws.collect_until(
                lambda e: e.get("type") == "state" and e.get("state") == "listening"
            )
            assert bins == []
            terr = next(e for e in evs if e.get("type") == "turn.error")
            assert terr["code"] == "tts_error"
            assert terr["epoch"] > 1  # epoch bumped!
            tdone = next(e for e in evs if e.get("type") == "turn.done")
            assert tdone.get("tts_error"), tdone
            assert tdone["status"] == "partial" and "tts crashed" not in json.dumps(evs)
            state_l = next(e for e in reversed(evs) if e.get("type") == "state" and e.get("state") == "listening")
            assert state_l["epoch"] > 1

            # Second queued clause must have been drained and never synthesized
            time.sleep(0.1)
            assert len(eng.speech_requests) == 1

            # Durable call_turns status must NOT be 'completed'; must be 'partial' with tts_error in stats
            st_g, view, _ = c.call("GET", f"/conversations/{cid}/calls/{info['call_id']}")
            assert st_g == 200 and len(view["turns"]) == 1
            assert view["turns"][0]["status"] == "partial"
            assert view["stats"]["turns_partial"] == 1 and view["stats"]["turns_completed"] == 0
            assert view["turns"][0]["stats"]["tts_error"]
        finally:
            ws.close()
    finally:
        c.close()
        eng.close()


# ================================================================== 25. Round-2 P1 #7: Zero-length WAV data chunk ignores trailing LIST metadata
def test_zero_length_wav_data_chunk_drops_trailing_list_metadata():
    zero_wav = pcm16_to_wav(b"", sample_rate=24000, channels=1)
    list_body = b"INFOISFT\x08\x00\x00\x00Lavf60.0"
    trailing_list = b"LIST" + struct.pack("<I", len(list_body)) + list_body
    junk = b"JUNK" + struct.pack("<I", 8) + b"METADATA"
    combined = zero_wav + trailing_list + junk

    chunks = [combined[i:i + 7] for i in range(0, len(combined), 7)]
    parts = list(wav_stream_to_pcm16(chunks))
    assert b"".join(p for _, p in parts) == b""


# ================================================================== 26. Round-2 P1 #8: Peer WS close & EOF unblock stalled writer without waiting on lock
def test_peer_ws_close_and_eof_unblock_stalled_writer_immediately():
    # Case A: Peer sends RFC 6455 close frame (0x8) while ws_conn.lock is held
    s1, s2 = socket.socketpair()
    try:
        handler = SimpleNamespace(rfile=s1.makefile("rb"), wfile=s1.makefile("wb"), connection=s1)
        ws_conn = WsConn(handler)
        call_ws = CallWs(ws_conn)

        locked = threading.Event()
        release = threading.Event()

        def hold_lock():
            with ws_conn.lock:
                locked.set()
                release.wait(timeout=10.0)

        wt = threading.Thread(target=hold_lock, daemon=True)
        wt.start()
        assert locked.wait(timeout=2.0)

        # Masked client close frame: FIN|0x8, MASK|2, mask=0x11223344, payload=1000
        mask = b"\x11\x22\x33\x44"
        raw_code = struct.pack("!H", 1000)
        masked_code = bytes(b ^ mask[i] for i, b in enumerate(raw_code))
        s2.sendall(bytes([0x88, 0x82]) + mask + masked_code)

        t0 = time.monotonic()
        res = call_ws.recv()
        elapsed = time.monotonic() - t0
        assert res is None
        assert elapsed < 0.5, f"peer close blocked behind stalled writer: {elapsed:.2f}s"
        assert ws_conn.closed is True

        # Socket was shut down immediately so peer sees EOF
        s2.settimeout(1.0)
        assert s2.recv(16) == b""
        release.set()
        wt.join(timeout=2.0)
    finally:
        s1.close()
        s2.close()

    # Case B: Peer closes socket (EOF) while ws_conn.lock is held
    s3, s4 = socket.socketpair()
    try:
        handler2 = SimpleNamespace(rfile=s3.makefile("rb"), wfile=s3.makefile("wb"), connection=s3)
        ws_conn2 = WsConn(handler2)
        call_ws2 = CallWs(ws_conn2)

        locked2 = threading.Event()
        release2 = threading.Event()

        def hold_lock2():
            with ws_conn2.lock:
                locked2.set()
                release2.wait(timeout=10.0)

        wt2 = threading.Thread(target=hold_lock2, daemon=True)
        wt2.start()
        assert locked2.wait(timeout=2.0)

        s4.shutdown(socket.SHUT_WR)
        t0 = time.monotonic()
        res2 = call_ws2.recv()
        elapsed2 = time.monotonic() - t0
        assert res2 is None
        assert elapsed2 < 0.5, f"peer EOF blocked behind stalled writer: {elapsed2:.2f}s"
        assert ws_conn2.closed is True
        s4.settimeout(1.0)
        assert s4.recv(16) == b""
        release2.set()
        wt2.join(timeout=2.0)
    finally:
        s3.close()
        s4.close()


# ================================================================== 27. Round-2 P1 #9: expected_ws atomic check, serve_ws setup crash, post-placeholder exception
def test_displaced_ws_expected_ws_setup_exception_and_turn_exception_cleanup():
    eng = _MockOmniEngine()
    url = eng.start()
    c = Chat(engine_url=url)
    try:
        cid = c.new()

        # A. Displaced-socket expected_ws atomic check never kills replacement WS
        st, info_a, _ = c.call("POST", f"/conversations/{cid}/calls", {"thinking": False, "tools": False})
        assert st == 201
        sess_a = c.svc.calls.by_id[info_a["call_id"]]
        ws1 = _TestWsClient(c.port, info_a["ws_path"])
        try:
            ws1.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            old_call_ws = sess_a._active_ws
            assert old_call_ws is not None
            ws2 = _TestWsClient(c.port, info_a["ws_path"])
            try:
                ws2.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
                assert sess_a._active_ws is not old_call_ws
                # Calling end(expected_ws=old_call_ws) MUST be an atomic no-op!
                sess_a.end(reason="ws_closed", expected_ws=old_call_ws)
                assert sess_a.ended is False
                assert info_a["call_id"] in c.svc.calls.by_id
                ws2.send_json({"type": "input.commit", "text": "Still alive after stale end()"})
                evs, _ = ws2.collect_until(
                    lambda e: e.get("type") == "state" and e.get("state") == "listening"
                )
                assert any(e.get("type") == "turn.done" and not e.get("interrupted") for e in evs)
            finally:
                ws2.close()
        finally:
            ws1.close()

        # Wait for ws2 close to finish ending sess_a
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and info_a["call_id"] in c.svc.calls.by_id:
            time.sleep(0.05)

        # B. Exception during serve_ws setup cleans up session & workers via outer finally
        st, info_b, _ = c.call("POST", f"/conversations/{cid}/calls", {"thinking": False, "tools": False})
        assert st == 201
        sess_b = c.svc.calls.by_id[info_b["call_id"]]

        def boom_ready():
            raise RuntimeError("setup explosion")

        sess_b._session_ready_payload = boom_ready
        ws_b = _TestWsClient(c.port, info_b["ws_path"])
        try:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and (
                not sess_b.ended or info_b["call_id"] in c.svc.calls.by_id
            ):
                time.sleep(0.05)
            assert sess_b.ended is True
            assert info_b["call_id"] not in c.svc.calls.by_id
            row_b = c.svc.store.one("SELECT status FROM call_sessions WHERE id = ?", (info_b["call_id"],))
            assert row_b["status"] == "ended"
        finally:
            ws_b.close()

        # C. Exception AFTER placeholder insertion (in _build_messages) finalizes placeholder & call_turns as error
        st, info_c, _ = c.call("POST", f"/conversations/{cid}/calls", {"thinking": False, "tools": False})
        assert st == 201
        sess_c = c.svc.calls.by_id[info_c["call_id"]]

        def boom_build(*_a, **_kw):
            raise RuntimeError("prompt builder crashed")

        sess_c._build_messages = boom_build
        ws_c = _TestWsClient(c.port, info_c["ws_path"])
        try:
            ws_c.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            ws_c.send_json({"type": "input.commit", "text": "Trigger post-placeholder crash"})
            evs_c, _ = ws_c.collect_until(
                lambda e: e.get("type") == "state" and e.get("state") == "error",
                timeout=5.0,
            )
            assert any(
                e.get("type") == "turn.error" and e.get("code") == "engine_error"
                and "prompt builder crashed" not in e.get("message", "")
                for e in evs_c
            ), evs_c
            tdone_c = next(e for e in evs_c if e.get("type") == "turn.done")
            asst_id = tdone_c["assistant_message_id"]
            assert asst_id is not None

            # Placeholder message MUST be finalized to 'error' (NOT stuck in 'streaming')!
            msg_row = c.svc.store.one("SELECT status FROM messages WHERE id = ?", (asst_id,))
            assert msg_row["status"] == "error"
            # call_turns MUST be finalized to 'error' (NOT stuck in 'running')!
            turn_row = c.svc.store.one(
                "SELECT status, ended FROM call_turns WHERE id = ?", (tdone_c["turn_id"],)
            )
            assert turn_row["status"] == "error" and turn_row["ended"] is not None
        finally:
            ws_c.close()
    finally:
        c.close()
        eng.close()


# ================================================================== 28. Round-2 P1 #10: Explicit negative vision/audio_in block image_url & input_audio
def test_explicit_negative_capabilities_block_image_and_audio_in_requests():
    models = [
        {
            "id": "strict-text-only",
            "owned_by": "local",
            "input_modalities": ["text"],
            "output_modalities": ["text"],
            "tandem": {
                "backend": "engine",
                "node": "node-a",
                "capabilities": {
                    "thinking": False, "tools": False, "vision": False,
                    "audio_in": False, "audio_out": False, "tts": False,
                },
            },
        },
        {
            "id": "omni-audio-no-vision",
            "owned_by": "local",
            "input_modalities": ["text", "audio"],
            "output_modalities": ["text", "audio"],
            "tandem": {
                "backend": "engine",
                "node": "node-audio",
                "capabilities": {
                    "thinking": False, "tools": False, "vision": False,
                    "audio_in": True, "audio_out": True, "tts": True,
                },
            },
        },
    ]
    eng = _MockOmniEngine(models=models)
    url = eng.start()
    c = Chat(engine_url=url)
    try:
        cid = c.new()

        # 1. Model with vision=False AND audio_in=False receives ZERO image_url & ZERO input_audio
        st, info, _ = c.call(
            "POST", f"/conversations/{cid}/calls",
            {"model": "strict-text-only", "thinking": False, "tools": False, "video_enabled": True},
        )
        assert st == 201
        ws = _TestWsClient(c.port, info["ws_path"])
        try:
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            ws.send_binary(encode_mic_audio(1, b"\x01\x02" * 800))
            ws.send_binary(encode_video_frame(1, 320, 240, b"\xff\xd8NO_VISION\xff\xd9"))
            ws.send_json({"type": "input.commit", "text": "Plain text fallback", "include_video": True})
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")

            req = eng.chat_requests[-1]
            imgs = [
                p for m in req["messages"] if isinstance(m.get("content"), list)
                for p in m["content"] if p.get("type") == "image_url"
            ]
            auds = [
                p for m in req["messages"] if isinstance(m.get("content"), list)
                for p in m["content"] if p.get("type") == "input_audio"
            ]
            assert imgs == [], f"expected zero image_url blocks for vision=False model, got {imgs}"
            assert auds == [], f"expected zero input_audio blocks for audio_in=False model, got {auds}"
        finally:
            ws.close()

        # 2. Audio-only omni model (vision=False, audio_in=True) receives input_audio but ZERO image_url
        st2, info2, _ = c.call(
            "POST", f"/conversations/{cid}/calls",
            {"model": "omni-audio-no-vision", "thinking": False, "tools": False, "video_enabled": True},
        )
        assert st2 == 201
        ws2 = _TestWsClient(c.port, info2["ws_path"])
        try:
            ws2.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            ws2.send_binary(encode_mic_audio(1, _mic_pcm(800)))
            ws2.send_binary(encode_video_frame(1, 320, 240, b"\xff\xd8NO_VISION_2\xff\xd9"))
            ws2.send_json({"type": "input.commit", "include_video": True})
            ws2.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")

            req2 = eng.chat_requests[-1]
            imgs2 = [
                p for m in req2["messages"] if isinstance(m.get("content"), list)
                for p in m["content"] if p.get("type") == "image_url"
            ]
            auds2 = [
                p for m in req2["messages"] if isinstance(m.get("content"), list)
                for p in m["content"] if p.get("type") == "input_audio"
            ]
            assert imgs2 == [], f"expected zero image_url blocks for vision=False omni model, got {imgs2}"
            assert len(auds2) == 1
        finally:
            ws2.close()
    finally:
        c.close()
        eng.close()


# ================================================================== 29. Round-3 P0: Cleared screen images stripped before dispatch & between tool steps
def test_media_clear_strips_images_before_dispatch_and_between_tool_steps():
    eng = _MockOmniEngine()
    calls = {"n": 0}

    def _handler(body, send):
        calls["n"] += 1
        if calls["n"] == 1:
            send({"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "call_r3_img",
                "type": "function",
                "function": {"name": "ask_tool", "arguments": "{}"},
            }]}, "finish_reason": "tool_calls"}]})
        else:
            send({"choices": [{"delta": {"content": "Done without stale image."}, "finish_reason": "stop"}]})

    eng.chat_handler = _handler
    url = eng.start()
    c = Chat(engine_url=url)
    try:
        cid = c.new()
        st, info, _ = c.call(
            "POST", f"/conversations/{cid}/calls",
            {"thinking": False, "tools": True, "video_enabled": True, "speak_tool_cues": False},
        )
        assert st == 201

        class _FakeTool:
            name = "ask_tool"
            description = "Ask tool"
            source = {}
            sandbox = False
            risk = "exec"
            @staticmethod
            def openai():
                return {"type": "function", "function": {"name": "ask_tool", "parameters": {"type": "object", "properties": {}}}}
            @staticmethod
            def executor(ctx, args):
                from chatd.tools import Result
                return Result("ok")

        c.svc.tools_for = lambda *a, **kw: [_FakeTool()]
        c.svc._decide = lambda *a, **kw: ("ask", "policy")

        ws = _TestWsClient(c.port, info["ws_path"])
        try:
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            ws.send_binary(encode_video_frame(1, 320, 240, b"\xff\xd8SECRET_SCREEN\xff\xd9"))
            ws.send_json({"type": "input.commit", "text": "Check screen", "include_video": True})

            evs1, _ = ws.collect_until(lambda e: e.get("type") == "permission.request")
            perm = next(e for e in evs1 if e.get("type") == "permission.request")

            # User stops screen sharing (clears video) WHILE awaiting permission!
            ws.send_json({"type": "media.clear", "video": True})
            time.sleep(0.05)

            ws.send_json({"type": "permission.reply", "id": perm["id"], "decision": "allow"})
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")

            assert len(eng.chat_requests) == 2
            req1_has_img = "image_url" in json.dumps(eng.chat_requests[0])
            req2_has_img = "image_url" in json.dumps(eng.chat_requests[1])
            assert req1_has_img is True
            assert req2_has_img is False, "Cleared screen image was retransmitted on step 2!"
        finally:
            ws.close()
    finally:
        c.close()
        eng.close()


# ================================================================== 30. Round-3 P1: TTS failure mid-turn keeps subsequent permission.request on active epoch
def test_tts_error_mid_turn_preserves_subsequent_tool_permission_epoch():
    eng = _MockOmniEngine()
    calls = {"n": 0}
    tts_done = threading.Event()

    def _handler(body, send):
        calls["n"] += 1
        if calls["n"] == 1:
            send({"choices": [{"delta": {"content": "Let me check that right away for you now. "}, "finish_reason": None}]})
            tts_done.wait(timeout=2.0)
            time.sleep(0.05)  # allow TTS HTTP 500 error event to fire before permission.request!
            send({"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "call_r3_perm",
                "type": "function",
                "function": {"name": "ask_tool2", "arguments": "{}"},
            }]}, "finish_reason": "tool_calls"}]})
        else:
            send({"choices": [{"delta": {"content": "All checked."}, "finish_reason": "stop"}]})

    eng.chat_handler = _handler
    eng.speech_status = 500
    orig_speech = eng.speech_handler
    def _speech_hook(body, write):
        tts_done.set()
    eng.speech_handler = _speech_hook
    url = eng.start()
    c = Chat(engine_url=url)
    try:
        cid = c.new()
        st, info, _ = c.call(
            "POST", f"/conversations/{cid}/calls",
            {"thinking": False, "tools": True, "video_enabled": False, "speak_tool_cues": True},
        )
        assert st == 201

        class _FakeTool2:
            name = "ask_tool2"
            description = "Ask tool 2"
            source = {}
            sandbox = False
            risk = "exec"
            @staticmethod
            def openai():
                return {"type": "function", "function": {"name": "ask_tool2", "parameters": {"type": "object", "properties": {}}}}
            @staticmethod
            def executor(ctx, args):
                from chatd.tools import Result
                return Result("checked")

        c.svc.tools_for = lambda *a, **kw: [_FakeTool2()]
        c.svc._decide = lambda *a, **kw: ("ask", "policy")

        ws = _TestWsClient(c.port, info["ws_path"])
        try:
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            ws.send_json({"type": "input.commit", "text": "Run gated tool"})

            evs, _ = ws.collect_until(lambda e: e.get("type") == "permission.request")
            perm = next(e for e in evs if e.get("type") == "permission.request")
            tts_errs = [e for e in evs if e.get("type") == "turn.error" and e.get("code") == "tts_error"]
            assert tts_errs, f"expected tts_error before permission.request, got {evs}"
            assert perm["epoch"] >= tts_errs[-1]["epoch"], (
                f"permission.request epoch {perm['epoch']} < turn.error epoch {tts_errs[-1]['epoch']}"
            )

            ws.send_json({"type": "permission.reply", "id": perm["id"], "decision": "allow"})
            evs2, _ = ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            all_evs = evs + evs2
            tdone = next(e for e in all_evs if e.get("type") == "turn.done")
            assert "All checked." in tdone["text"]
            assert any(e.get("type") == "tool.result" and e.get("status") == "done" for e in all_evs)
        finally:
            ws.close()
    finally:
        c.close()
        eng.close()


# ================================================================== 26. Stress-audit polish: invariant system prompt, post-tool speaking state, node label
def test_call_system_prompt_invariant_and_post_tool_speaking_state():
    eng = _MockOmniEngine()
    seen_sys: list[str] = []
    step_n = {"n": 0}

    def _handler(body, send):
        msgs = body.get("messages") or []
        if msgs and msgs[0].get("role") == "system":
            seen_sys.append(msgs[0].get("content") or "")
        step_n["n"] += 1
        if step_n["n"] == 1:
            # Step 1: tool call directly without spoken pre-tool text -> spoken continuity cue fires during tool_running
            send({"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "call_sp_1",
                "type": "function",
                "function": {"name": "quick_tool", "arguments": "{}"},
            }]}, "finish_reason": "tool_calls"}]})
        elif step_n["n"] == 2:
            # Step 2: thinking + final answer after tool_running
            send({"choices": [{"delta": {"reasoning_content": "Got tool output."}, "finish_reason": None}]})
            send({"choices": [{"delta": {"content": "The check succeeded cleanly."}, "finish_reason": "stop"}]})
        else:
            # Turn 2: video enabled + fresh frame -> system prompt must remain byte-identical!
            send({"choices": [{"delta": {"content": "I see the frame."}, "finish_reason": "stop"}]})

    eng.chat_handler = _handler
    url = eng.start()
    c = Chat(engine_url=url)
    try:
        cid = c.new()
        st, info, _ = c.call(
            "POST", f"/conversations/{cid}/calls",
            {"thinking": True, "tools": True, "video_enabled": False, "speak_tool_cues": True},
        )
        assert st == 201
        assert info["node"] == "node-omni"

        class _QuickTool:
            name = "quick_tool"
            description = "Quick tool"
            source = {}
            sandbox = False
            risk = "read"
            @staticmethod
            def openai():
                return {"type": "function", "function": {"name": "quick_tool", "parameters": {"type": "object", "properties": {}}}}
            @staticmethod
            def executor(ctx, args):
                from chatd.tools import Result
                time.sleep(0.08)
                return Result("ok-42")

        c.svc.tools_for = lambda *a, **kw: [_QuickTool()]
        c.svc._decide = lambda *a, **kw: ("allow", "policy")

        ws = _TestWsClient(c.port, info["ws_path"])
        try:
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")

            # Turn 1: text-only (no video frame, no audio) with tool + continuity cue + Step 2 thinking + spoken reply
            ws.send_json({"type": "input.commit", "text": "Run quick tool"})
            evs1, bin1 = ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")
            states1 = [e["state"] for e in evs1 if e.get("type") == "state"]
            assert "tool_running" in states1
            assert "thinking" in states1
            # Speaking MUST be emitted after Step 2 thinking even though continuity cue already triggered TTS during tool_running
            t_idx = len(states1) - 1 - states1[::-1].index("thinking")
            assert "speaking" in states1[t_idx:], f"expected speaking after Step 2 thinking, got {states1}"
            assert bin1, "expected TTS audio frames"

            # Turn 2: enable video + send a JPEG frame -> system prompt must stay identical for KV prefix cache reuse
            ws.send_json({"type": "session.config", "video_enabled": True})
            ws.send_binary(struct.pack("!BI", BIN_VIDEO_FRAME, 1) + b"\xff\xd8\xff\xe0" + b"\x00" * 32 + b"\xff\xd9")
            ws.send_json({"type": "input.commit", "text": "What do you see?"})
            ws.collect_until(lambda e: e.get("type") == "state" and e.get("state") == "listening")

            assert len(seen_sys) >= 3
            assert seen_sys[0] == seen_sys[-1], "system prompt must stay invariant across turns to preserve prefix cache"
        finally:
            ws.close()
    finally:
        c.close()
        eng.close()





def test_call_selection_never_invents_operational_readiness():
    other = {"id": "other-omni", "loaded": True}
    for cards in ([], [{"id": "selected-omni"}],
                  [{"id": "selected-omni", "tandem": {"loaded": False}}, other]):
        chosen, _, speech = select_call_model(cards, "selected-omni", None)
        assert chosen["id"] == "selected-omni"
        assert not chosen["loaded"] and not speech
    assert not inspect_model_modalities({"id": "minicpm-o-test"})["loaded"]
    for listing in (cards, [other]):
        chosen, _, _ = select_call_model(listing, None, "selected-omni")
        assert chosen["id"] == "selected-omni" and not chosen["loaded"]


def _in_process_call(tmp_path):
    """Use the production session, SQLite store and workers without a listening socket."""
    engine = Engine("http://localhost/chat-engine")
    model = "selected-omni"
    engine.models = lambda: [{"id": model, "loaded": True}, {"id": "other-omni", "loaded": True}]
    state = {"state": "ready", "ready": True, "vision": True, "node_id": "node-a",
             "reason": "model_ready", "can_wake": False, "retry_after_s": None}

    def get(path, timeout=3):
        if path.startswith("/v1/calls/readiness?"):
            return 200, dict(state)
        return 404, {}

    engine.get_json = get
    engine.facts = lambda: {}
    svc = Service(str(tmp_path), engine.base, engine=engine, titles=False)
    svc.sandboxes.available = lambda: False  # no local container runtime in the call fixture
    cid = svc.create({"settings": {"model": model}})["id"]
    return svc, cid, state


def test_call_cold_start_admission_and_recheck(tmp_path):
    svc, cid, state = _in_process_call(tmp_path)
    opts = {"model": "selected-omni", "tools_enabled": False}
    try:
        # Discovery keeps reporting loaded, even 120 seconds into a cold boot.
        for value in ("standby", "waking", "loading", "busy", "failed", "unavailable"):
            state.update(state=value, ready=False, can_wake=value == "standby", retry_after_s=5)
            assert svc.calls.readiness(cid, opts["model"])["availability"] == state
            assert svc.calls.start(cid, opts) == {
                "status": "waiting", "model": opts["model"], "availability": state}
            assert not svc.calls.by_id and not svc.store.all("SELECT * FROM call_sessions")
        state.update(state="ready", ready=True)
        started = svc.calls.start(cid, opts)
        session = svc.calls.by_id[started["call_id"]]
        events = []
        session._send_json = events.append
        state.update(state="loading", ready=False)
        session._update_settings({"model": "other-omni"})
        assert session.model == opts["model"]
        session._mic_buf.extend(b"\x00\x01")
        session._commit_input({"text": "never replay"})
        assert events[-1]["state"] == "error" and not session._mic_buf
        assert not svc.store.all("SELECT * FROM call_turns")
        assert session.end()["stats"]["turns_failed"] == 0
    finally:
        svc.close()


def test_call_two_connect_errors_reconcile_session_and_wire(tmp_path):
    from chatd.engine import EngineError

    svc, cid, state = _in_process_call(tmp_path)
    diagnostic = "[Errno 111] 203.0.113.1:8000"
    logs, events = [], []
    svc._log = logs.append

    def fail(*args, **kwargs):
        raise EngineError(502, diagnostic, True, code="connect_error")

    svc.engine.stream = fail
    try:
        view = svc.calls.start(cid, {"tools_enabled": False})
        session = svc.calls.by_id[view["call_id"]]
        session._send_json = events.append
        for _ in range(2):
            session._commit_input({"text": "test"})
            session._turn_thread.join(timeout=3)
            assert not session._turn_thread.is_alive()
        assert [e["status"] for e in events if e["type"] == "turn.done"] == ["error", "error"]
        assert [e["code"] for e in events if e["type"] == "turn.error"] == ["connect_error"] * 2
        assert diagnostic not in json.dumps(events) and any(diagnostic in line for line in logs)
        for result in (session.view(), session.end(), svc.calls.get(cid, session.id)):
            assert result["stats"]["turns_completed"] == 0 and result["stats"]["turns_failed"] == 2
            assert diagnostic not in json.dumps(result)
        stored = svc.store.one("SELECT stats FROM call_sessions WHERE id=?", (session.id,))
        assert json.loads(stored["stats"])["turns_failed"] == 2
        # A stale historical aggregate must never override finalized rows.
        svc.store.run("UPDATE call_sessions SET stats=? WHERE id=?", ('{"turns_completed":2}', session.id))
        assert svc.calls.get(cid, session.id)["stats"]["turns_completed"] == 0
    finally:
        svc.close()


def test_call_readiness_distinct_routes_and_unroutable_member(monkeypatch):
    from proxy import chatengine
    from proxy.health import Health
    from proxy.route import Route
    from proxy.service import Service as ProxyService

    svc = object.__new__(ProxyService)
    svc.cfg = SimpleNamespace(backend=lambda bid: {"id": bid, "enabled": True})
    svc.health = Health(svc)
    svc.health.docs["voice"] = {"data": [{"id": "speaker", "loaded": True}]}
    chat, speech = Route("vision", "listener", "call"), Route("voice", "speaker", "call")
    svc.resolve = lambda body, path: speech if path == "/v1/audio/speech" else chat
    seen = []
    voice_status = 503

    def fetch(service, backend, method, path, timeout):
        assert 0 < timeout <= 1.5
        voice = backend["id"] == "voice"
        seen.append((backend["id"], path))
        if path == "/v1/models":
            return 200, json.dumps({"data": [{"id": "speaker" if voice else "listener"}]}).encode()
        if voice and voice_status != 200:
            return voice_status, b'{}'
        return 200, json.dumps({"ready": True, "features": {"tts": voice, "audio_in": not voice,
                                                               "vision": not voice}}).encode()

    monkeypatch.setattr(chatengine, "call", fetch)
    assert svc.call_readiness("call", "call")["state"] == "unavailable"
    assert ("voice", "/v1/capabilities") in seen and not svc.health.docs["voice"]["data"][0]["loaded"]
    voice_status = 200
    assert svc.call_readiness("call", "call")["ready"]
    speech.routable = False
    assert svc.call_readiness("call", "call")["reason"] == "member_not_serving"


def test_call_gateway_http_wait_then_ready():
    from proxy_util import Proxy

    engine = _MockOmniEngine()
    engine.capabilities = {"version": "1.0", "ready": False, "reasons": ["weights_loading"]}
    url = engine.start()
    try:
        with Proxy() as px:
            px.svc.cfg.create_backend({"id": "local-voice", "kind": "tandemllm", "label": "Voice",
                                       "url": url + "/v1"})
            px.svc.health.check(px.svc.cfg.backend("local-voice"))
            from proxy import app, tokens
            key = app.STATE["accounts"].tokens.mint_service(
                tokens.CHATD_SERVICE, tokens.CHATD_SCOPES, memory_user=tokens.CHATD_LABEL)
            chat = Chat(engine_url=f"http://127.0.0.1:{px.port}/chat-engine", engine_key=key)
            try:
                cid = chat.new()
                path = f"/conversations/{cid}/calls"
                model = "minicpm-o-4.5"
                status, result, _ = chat.call("GET", path + "/readiness?model=" + model)
                assert status == 200 and result["availability"]["state"] == "loading", result
                status, result, _ = chat.call("POST", path, {"model": model})
                assert status == 202 and result["status"] == "waiting", result
                assert not chat.svc.store.all("SELECT * FROM call_sessions")
                assert not engine.chat_requests and not engine.speech_requests
                engine.capabilities.update(ready=True, reasons=[], features={
                    "audio_in": True, "tts": True, "vision": True})
                status, result, _ = chat.call("POST", path, {"model": model})
                assert status == 201 and result["availability"]["ready"] and result["model"] == model, result
                chat.call("DELETE", path + "/" + result["call_id"])
            finally:
                chat.close()
    finally:
        engine.close()


def test_end_before_worker_finalization_reconciles_interrupted(tmp_path):
    svc, cid, _ = _in_process_call(tmp_path)
    started, release = threading.Event(), threading.Event()

    def delayed_stream(*args, **kwargs):
        started.set()
        release.wait(5)
        raise ConnectionError("closed")

    svc.engine.stream = delayed_stream
    try:
        view = svc.calls.start(cid, {"tools_enabled": False})
        session = svc.calls.by_id[view["call_id"]]
        session._commit_input({"text": "test"})
        assert started.wait(3)
        session.end()
        release.set()
        session._turn_thread.join(timeout=3)
        stored = svc.store.one("SELECT stats FROM call_sessions WHERE id=?", (session.id,))
        assert json.loads(stored["stats"])["turns_interrupted"] == 1
        stats = svc.calls.get(cid, session.id)["stats"]
        assert stats["turns_interrupted"] == 1 and stats["turns_completed"] == stats["turns_failed"] == 0
        assert stats["latest_telemetry"]["cancel_origin"] == "client_close"
    finally:
        release.set()
        svc.close()


def _call_stream(chunks):
    def events():
        for text in chunks:
            yield "data", {"choices": [{"delta": {"content": text}}]}
        yield "data", {"choices": [{"delta": {}, "finish_reason": "stop"}]}
        yield "done", None
    return SimpleNamespace(events=events, close=lambda: None)


def test_quiet_mic_speech_is_boosted_but_room_noise_is_ignored(tmp_path):
    # Five syllables at 0.05x, with a brief peak and pauses between syllables.
    samples = [round(0.05 * (5400 if i % 3200 < 1600 else 0) * math.sin(math.pi * i / 40))
               for i in range(16000)]
    samples[20] = round(0.05 * 23600)
    speech = struct.pack("<16000h", *samples)
    rng = random.Random(42)
    noise = struct.pack("<16000h", *(rng.randint(-39, 39) for _ in samples))
    stats = analyze_pcm16(speech)
    assert 0.0040 < stats["rms"] < 0.0042 and 0.035 < stats["peak"] < 0.037
    assert stats["voiced_ms"] == 500
    room = analyze_pcm16(noise)
    assert 0.0006 < room["rms"] < 0.0008 and room["peak"] < 0.0013
    assert room["voiced_ms"] == 0 and normalize_quiet_pcm16(noise) == noise

    svc, cid, _ = _in_process_call(tmp_path)
    requests, events = [], []
    svc.engine.stream = lambda body, *a, **k: requests.append(json.loads(body)) or _call_stream(["OK"])
    svc.engine.post_json = lambda *a, **k: (503, None)
    try:
        session = svc.calls.by_id[svc.calls.start(cid, {})["call_id"]]
        session._send_json = events.append
        session._enqueue_tts = lambda *a: None
        session._handle_binary(encode_mic_audio(1, noise))
        session._commit_input({})
        assert events[-2]["type"] == "turn.ignored" and events[-2]["reason"] == "silence"
        assert not requests
        session._handle_binary(encode_mic_audio(2, speech))
        session._commit_input({})
        session._turn_thread.join(3)
        request, = requests
        audio = request["messages"][-1]["content"][0]["input_audio"]
        assert base64.b64decode(audio["data"])[44:] == struct.pack("<16000h", *(s * 10 for s in samples))
    finally:
        svc.close()


def test_voice_gate_and_audio_first_camera_context(tmp_path):
    svc, cid, _ = _in_process_call(tmp_path)
    requests, events = [], []
    svc.engine.stream = lambda body, *a, **k: requests.append(json.loads(body)) or _call_stream(["OK"])
    svc.engine.post_json = lambda *a, **k: (503, None)
    try:
        view = svc.calls.start(cid, {})
        session = svc.calls.by_id[view["call_id"]]
        session._send_json = events.append
        session._enqueue_tts = lambda *a: None
        for seq, pcm in enumerate((bytes(6400), _mic_pcm(2880, 768), _mic_pcm(3200, 30)), 1):
            session._handle_binary(encode_video_frame(seq, 1, 1, b"frame"))
            session._handle_binary(encode_mic_audio(seq, pcm))
            session._commit_input({"commit_id": str(seq)})
            assert events[-2:] == [
                dict(type="turn.ignored", reason="silence", epoch=view["epoch"], commit_id=str(seq)),
                dict(type="state", state="listening", epoch=view["epoch"])]
            assert not session._mic_buf and not session._video_ring and not session._active_turn
        # A long recording can meet the voiced duration floor while the total RMS is too low.
        session._mic_buf.extend(_mic_pcm(amplitude=512) + bytes(320000))
        session._commit_input({})
        assert events[-2] == dict(type="turn.ignored", reason="silence", epoch=view["epoch"])
        assert not requests and not svc._messages(cid) and not svc.store.all("SELECT * FROM call_turns")
        for seq in (4, 5):
            if seq == 4:
                session._handle_binary(encode_video_frame(seq, 1, 1, b"frame"))
            session._handle_binary(encode_mic_audio(seq, _mic_pcm(amplitude=1024)))
            session._commit_input({})
            session._turn_thread.join(3)
            assert not session._turn_thread.is_alive()
        first, second = [req["messages"] for req in requests]
        assert first[0] == second[0]
        prompt = first[0]["content"]
        assert "Never narrate" in prompt and "ask them to repeat" in prompt
        assert "Answer the user's spoken message directly." in prompt and "only if relevant" in prompt
        assert "call get_client_location first before searching the web" in prompt
        parts = first[-1]["content"]
        assert [p["type"] for p in parts] == ["input_audio", "image_url"]
        assert [p["type"] for p in second[-1]["content"]] == ["input_audio"]
        assert base64.b64decode(parts[0]["input_audio"]["data"])[44:] == _mic_pcm(amplitude=10240)
        telemetry = session.view()["stats"]["latest_telemetry"]
        assert telemetry["audio_peak"] == telemetry["audio_rms"] == round(0.03125, 4)
        assert telemetry["audio_voiced_ms"] == 200
        session._handle_binary(encode_mic_audio(6, bytes(6400)))
        session._commit_input({"text": "Text wins"})
        session._turn_thread.join(3)
        assert requests[-1]["messages"][-1]["content"][0]["text"] == "Text wins"
        session._handle_binary(encode_video_frame(7, 1, 1, b"frame"))
        session._commit_input({})
        session._turn_thread.join(3)
        cue, image = requests[-1]["messages"][-1]["content"]
        assert "live video frame" in cue["text"] and image["type"] == "image_url"
    finally:
        svc.close()


def test_live_call_tool_budget_and_explicit_selection(tmp_path):
    from chatd.tools import Tool

    svc, cid, _ = _in_process_call(tmp_path)
    try:
        svc.sandboxes.available = lambda: True
        settings = dict(svc.settings_of(cid), _call=True, mcp=["chosen"])
        settings["tools"] += ["bash", "render_page", "mcp__custom__lookup"]
        names = ["mcp__searx__web_search", "mcp__weather__forecast", "mcp__calendar__list",
                 "mcp__web__fetch", "mcp__location__lookup", "mcp__calendar__delete_event",
                 "mcp__git__search", "mcp__filesystem__search", "mcp__web__editFile",
                 "mcp__calendar__reserve_slot"]
        extras = [Tool(name, "", {}, risk="network") for name in names]
        extras.extend(Tool(f"mcp__search__lookup_{i}", "", {}) for i in range(20))
        extras.extend([Tool("mcp__custom__lookup", "", {}),
                       Tool("mcp__chosen__lookup", "", {}, source={"kind": "mcp", "id": "chosen"})])
        svc.mcp.tools_for = lambda *a: extras
        live = svc.tools_for(settings, {"tools": True}, cid)
        offered = {t.name for t in live}
        assert len(live) == 12
        assert {"get_client_location", "retrieve_memory", "web_search", "web_fetch",
                "mcp__custom__lookup", "mcp__chosen__lookup", *names[:5]} <= offered
        assert not offered.intersection({"bash", "write_file", "edit_file", "render_page", "todo_write",
                                         "delegate_task", *names[5:]})
        assert not svc.tools_for(settings, {"tools": False}, cid)
        ordinary = svc.tools_for(dict(settings, _call=False), {"tools": True}, cid)
        assert {"bash", "write_file", "edit_file"} <= {t.name for t in ordinary}
    finally:
        svc.close()


def test_live_call_search_runs_directly_with_delegation(tmp_path):
    svc, cid, _ = _in_process_call(tmp_path)
    requests = []

    def search():
        tc = {"id": "lookup", "index": 0, "type": "function", "function": {
            "name": "web_search", "arguments": '{"query":"weather"}'}}
        yield "data", {"choices": [{"delta": {"tool_calls": [tc]}, "finish_reason": "tool_calls"}]}
        yield "done", None

    def stream(body, *args, **kwargs):
        requests.append(json.loads(body))
        if len(requests) == 1:
            return SimpleNamespace(events=search, close=lambda: None)
        return _call_stream(["Sunny."])

    svc.engine.stream = stream
    svc.run_web_search = lambda _cid, query, limit: {
        "query": query, "provider": "duckduckgo", "results": [
            {"title": "Forecast", "url": "https://example.com/", "snippet": "Sunny today"}]}
    try:
        svc.patch_omni_settings(dict(background_model="other-omni", delegation_enabled=True))
        session = svc.calls.by_id[svc.calls.start(cid, {})["call_id"]]
        session._enqueue_tts = lambda *a: None
        session._commit_input({"text": "Check the weather"})
        session._turn_thread.join(3)
        first, followup = requests
        assert {"get_client_location", "web_search", "delegate_task"} <= {
            t["function"]["name"] for t in first["tools"]}
        prompt = first["messages"][0]["content"]
        assert "call get_client_location first" in prompt and "use web_search directly" in prompt
        assert "building websites" in prompt and "call delegate_task" in prompt
        assert "Sunny today" in followup["messages"][-1]["content"]
        assert first["model"] == followup["model"] == session.model and not session.jobs
    finally:
        svc.close()


def test_call_compact_tools_preserve_schema_and_permissions(tmp_path):
    from chatd.store import dumps

    svc, cid, _ = _in_process_call(tmp_path)
    events, requests = [], []
    params = {"type": "object", "required": ["description"], "properties": {
        "description": {"type": "string", "enum": ["One. Two.", "Three"]},
        "region": {"type": "array", "items": {"type": "string", "description": "Region. More detail."}},
    }, "additionalProperties": False, "default": {"description": "Keep. Exactly."}}
    schemas = [{"type": "function", "function": {
        "name": f"lookup_{i}", "description": "Look up a record. Extra details.\nMore examples.",
        "parameters": params,
    }} for i in range(41)]
    original = dumps(schemas)
    tools = [SimpleNamespace(name=s["function"]["name"], description="", risk="ask", source={},
                             openai=lambda s=s: s) for s in schemas]
    svc.tools_for = lambda *a: tools

    def stream(body, *args, **kwargs):
        requests.append(json.loads(body))
        return _call_stream([])

    svc.engine.stream = stream
    try:
        session = svc.calls.by_id[svc.calls.start(cid, {"tools": True, "thinking": False})["call_id"]]
        session._send_json = events.append
        session._commit_input({"text": "test"})
        session._turn_thread.join(timeout=3)
        done, = [e for e in events if e["type"] == "turn.done"]
        req, = requests
        assert req["chat_template_kwargs"] == {"enable_thinking": False}
        assert "reasoning_effort" not in req and "lookup_0" not in req["messages"][0]["content"]
        assert done["telemetry"]["tool_schema_count"] == len(req["tools"]) == 41
        assert done["telemetry"]["tool_schema_original_bytes"] == len(original.encode())
        assert done["telemetry"]["tool_schema_bytes"] == len(dumps(req["tools"]).encode()) < len(original.encode())
        assert dumps(schemas) == original and all(t.risk == "ask" for t in tools)
        expected = json.loads(original)
        for s in expected:
            s["function"]["description"] = "Look up a record."
            s["function"]["parameters"]["properties"]["region"]["items"]["description"] = "Region."
        assert req["tools"] == expected
    finally:
        svc.close()


def test_failed_and_interrupted_video_turns_never_store_frames(tmp_path, monkeypatch):
    from chatd import calls

    assert calls.MAX_PRIOR_TURN_FRAMES == 0 and calls.MAX_ACTIVE_TURN_FRAMES == 1
    # Exercise the completion guard even with capacity to retain a frame.
    monkeypatch.setattr(calls, "MAX_PRIOR_TURN_FRAMES", 2)
    svc, cid, _ = _in_process_call(tmp_path)
    events = []

    def fail(body, *args, **kwargs):
        raise RuntimeError("stream failed")

    def interrupt(body, *args, **kwargs):
        session.cancel_turn()
        return _call_stream([])

    try:
        session = svc.calls.by_id[svc.calls.start(cid, {"tools": False})["call_id"]]
        session._send_json = events.append
        for seq, handler in enumerate((fail, interrupt), 1):
            svc.engine.stream = handler
            session._handle_binary(encode_video_frame(seq, 1, 1, b"frame"))
            session._commit_input({"text": "test", "include_video": True})
            session._turn_thread.join(timeout=3)
            assert not session._recent_turn_frames
        done = [e for e in events if e["type"] == "turn.done"]
        assert [e["status"] for e in done] == ["error", "interrupted"]
        assert all(e["telemetry"]["current_images"] == 1 for e in done)
    finally:
        svc.close()


def test_call_turn_telemetry_on_wire_and_in_stats(tmp_path, monkeypatch):
    svc, cid, _ = _in_process_call(tmp_path)
    events, requests, spoken = [], [], []
    clock = SimpleNamespace(now=0.0)
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr("chatd.calls.time", clock)
    schema = {"type": "function", "function": {"name": "lookup", "description": "°C"}}
    tool = SimpleNamespace(name="lookup", description="", risk="read", source={}, openai=lambda: schema)
    svc.tools_for = lambda *a: [tool]
    answer = "A short answer."

    def stream(body, *args, **kwargs):
        requests.append(json.loads(body))

        def chunks():
            clock.now += 0.125
            yield "data", {"choices": [{"delta": {"reasoning_content": "check"}}], "usage": None}
            clock.now += 0.25
            yield "data", {"choices": [{"delta": {"content": answer}}]}
            finish = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
            if len(requests) == 1:
                yield "data", {**finish, "usage": {"cached_tokens": 0, "reasoning_tokens": 3}}
            else:
                yield "data", finish
                yield "data", {"choices": [], "usage": {
                    "prompt_tokens": 123, "completion_tokens": 10, "cached_tokens": 1,
                    "prompt_tokens_details": {"cached_tokens": 75},
                    "completion_tokens_details": {"reasoning_tokens": 0}, "queue_ms": 8,
                }, "timings": {"prompt_ms": 73.5, "note": "omitted"}}
            yield "done", None

        return SimpleNamespace(events=chunks, close=lambda: None)

    def speech(body, **kwargs):
        spoken.append(body["input"])
        clock.now += 0.5
        return SimpleNamespace(content_type="audio/wav", close=lambda: None,
                               iter_chunks=lambda _: iter([_make_streaming_wav(b"\x00\x00" * 480)]))

    def send_pcm(*args):
        clock.now += 0.125
        return True

    svc.engine.stream, svc.engine.speech = stream, speech
    try:
        session = svc.calls.by_id[svc.calls.start(cid, {"tools": True, "thinking": True})["call_id"]]
        session._send_json = events.append
        session.ws = SimpleNamespace(send_tts_audio=send_pcm, closed=False, close=lambda **kw: None)
        check = session._check_model

        def admission(*args):
            clock.now += 0.25
            return check(*args)

        session._check_model = admission
        for seq in (1, 2):
            session._handle_binary(encode_video_frame(seq, 1, 1, b"frame"))
            session._handle_binary(encode_mic_audio(seq, _mic_pcm(128)))
            session._commit_input({"commit_id": str(seq)})
            session._turn_thread.join(timeout=3)
            assert not session._turn_thread.is_alive()
        first, done = [e for e in events if e["type"] == "turn.done"]
        assert first["telemetry"]["cached_tokens"] == 0 and first["telemetry"]["reasoning_tokens"] == 3
        assert first["telemetry"]["prior_images"] == 0 and first["telemetry"]["prompt_tokens"] is None
        assert done["status"] == "completed" and done["ttfa_ms"] == 875 and done["ttft_ms"] == 375
        t = done["telemetry"]
        assert [t[k] for k in ("tools_resolved_ms", "engine_request_started_ms",
                               "first_reasoning_token_ms", "first_content_token_ms",
                               "first_clause_ready_ms", "tts_enqueued_ms", "first_pcm_received_ms",
                               "first_pcm_sent_ms", "turn_total_ms")] == [
                                   250, 250, 375, 625, 625, 625, 1125, 1250, 1250]
        assert t["first_tts_synth_ms"] == 500 and t["cancel_origin"] is None
        assert requests[-1]["stream_options"] == {"include_usage": True}
        assert requests[-1]["tools"] == [schema] and t["tool_schema_count"] == 1
        assert t["tool_schema_bytes"] == len(json.dumps([schema], ensure_ascii=False, separators=(",", ":")).encode())
        assert (t["current_images"], t["prior_images"], t["audio_bytes"]) == (1, 0, 256)
        assert requests[-1]["reasoning_effort"] == "low"
        assert any(m["role"] == "assistant" and m["content"] == answer for m in requests[-1]["messages"])
        assert spoken == [answer, answer] and t["clauses_synthesized"] == 1
        assert (t["first_clause_words"], t["first_clause_chars"]) == (3, len(answer))
        assert (t["prompt_tokens"], t["cached_tokens"], t["completion_tokens"], t["reasoning_tokens"]) == (123, 75, 10, 0)
        assert t["timings"] == {"queue_ms": 8, "prompt_ms": 73.5}
        view = session.view()
        assert view["stats"]["latest_telemetry"] == view["turns"][-1]["stats"]["telemetry"] == t
        assert view["stats"]["telemetry_summary"]["first_pcm_sent_ms"] == {"n": 2, "avg": 1250}
        session.end()
        stored = svc.store.one("SELECT stats FROM call_sessions WHERE id=?", (session.id,))
        assert json.loads(stored["stats"])["latest_telemetry"] == t
    finally:
        svc.close()


def test_call_telemetry_sums_requests_once_and_keeps_unreached_stages_null(tmp_path):
    svc, cid, _ = _in_process_call(tmp_path)
    events = []
    tool = {"index": 0, "id": "missing", "function": {"name": "unavailable", "arguments": "{}"}}
    steps = iter([
        [{"choices": [{"delta": {"content": "<think>checking</think>", "tool_calls": [tool]},
                       "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 25}},
         {"choices": [], "usage": {"prompt_tokens": 25, "cached_tokens": 10}}],
        [{"choices": [{"delta": {"content": "Done."}, "finish_reason": "stop"}],
          "usage": {"prompt_tokens": 50, "cached_tokens": 20, "timings": {"decode_ms": 3}}}],
    ])

    def stream(*args, **kwargs):
        data = next(steps)
        return SimpleNamespace(events=lambda: (("data", chunk) for chunk in data), close=lambda: None)

    svc.engine.stream = stream
    try:
        session = svc.calls.by_id[svc.calls.start(cid, {"tools": False, "speak_tool_cues": False})["call_id"]]
        session._send_json = events.append
        # A queued synthesis that never acquires the worker slot.
        session._ensure_tts_worker = lambda: None
        session.TTS_WAIT_TIMEOUT_S = 0
        session._commit_input({"text": "test"})
        session._turn_thread.join(timeout=3)
        done, = [e for e in events if e["type"] == "turn.done"]
        t = done["telemetry"]
        assert done["status"] == "partial" and t["cancel_origin"] == "timeout"
        assert (t["prompt_tokens"], t["cached_tokens"]) == (75, 30)
        assert t["step_timings"] == {"2": {"decode_ms": 3}}
        assert t["first_reasoning_token_ms"] <= t["first_content_token_ms"] <= t["tts_enqueued_ms"]
        assert t["first_pcm_received_ms"] is t["first_pcm_sent_ms"] is t["first_tts_synth_ms"] is None
        assert t["tool_schema_bytes"] == t["tool_schema_count"] == t["clauses_synthesized"] == 0
    finally:
        svc.close()


def test_commit_busy_preserves_voice_turn_and_rejects_only_duplicate(tmp_path):
    svc, cid, state = _in_process_call(tmp_path)
    entered, release = threading.Event(), threading.Event()
    events = []

    def prefill(*args, **kwargs):
        entered.set()
        release.wait(5)
        return _call_stream([])

    svc.engine.stream = prefill
    try:
        session = svc.calls.by_id[svc.calls.start(cid, {"tools": False})["call_id"]]
        session._send_json = events.append
        session._handle_binary(encode_mic_audio(1, _mic_pcm(1600)))
        session._commit_input({"commit_id": "first"})
        assert entered.wait(3)
        turn, worker = session._active_turn, session._turn_thread
        assert events[0]["type"] == "turn.start" and events[0]["commit_id"] == "first"
        assert events[0]["turn_id"] == turn.id and events[0]["has_audio"]
        # A duplicate must not even perform a readiness check that could fail the call.
        state.update(state="loading", ready=False)
        session._handle_binary(encode_mic_audio(2, _mic_pcm(1600)))
        session._handle_text(b'{"type":"input.commit","commit_id":"duplicate"}')
        assert events[-1]["type"] == "turn.error" and events[-1]["code"] == "turn_busy"
        assert events[-1]["commit_id"] == "duplicate" and not session._mic_buf
        assert session._active_turn is turn and session.epoch == turn.epoch
        assert not turn.cancel_event.is_set() and session._turn_thread is worker
        release.set()
        worker.join(timeout=3)
        assert not worker.is_alive()
        done, = [e for e in events if e["type"] == "turn.done"]
        assert done["turn_id"] == turn.id and done["status"] == "completed"
        assert session.view()["stats"]["turns_completed"] == 1
        session._commit_input({"commit_id": "cold", "text": "later"})
        assert events[-2]["code"] == "loading" and events[-2]["commit_id"] == "cold"
        state.update(state="ready", ready=True)
        session._commit_input({"commit_id": "empty"})
        assert events[-1]["code"] == "empty_input" and events[-1]["commit_id"] == "empty"

        def discovery_failure():
            raise ConnectionError("internal discovery failure")

        svc.engine.models = discovery_failure
        session._commit_input({"commit_id": "unreachable", "text": "later"})
        assert events[-2]["code"] == "connect_error" and events[-2]["commit_id"] == "unreachable"
        assert "internal discovery failure" not in json.dumps(events)
    finally:
        release.set()
        svc.close()


def test_explicit_interrupt_text_and_cancel_stop_active_turns(tmp_path):
    svc, cid, _ = _in_process_call(tmp_path)
    entered, release = threading.Event(), threading.Event()
    events, workers = [], []

    def prefill(*args, **kwargs):
        entered.set()
        release.wait(8)
        return _call_stream([])

    svc.engine.stream = prefill
    try:
        session = svc.calls.by_id[svc.calls.start(cid, {"tools": False})["call_id"]]
        session._send_json = events.append
        session._commit_input({"text": "initial"})
        for replacement in ({"interrupt": True, "commit_id": "voice"},
                            {"text": "nudge", "commit_id": "text"}, None):
            assert entered.wait(3)
            entered.clear()
            turn = session._active_turn
            workers.append(session._turn_thread)
            assert not turn.cancel_event.is_set()
            if replacement is None:
                session._handle_text(b'{"type":"turn.cancel"}')
            else:
                if replacement.get("interrupt"):
                    session._handle_binary(encode_mic_audio(1, _mic_pcm(1600)))
                session._commit_input(replacement)
                assert session._active_turn is not turn
            assert turn.cancel_event.is_set() and session.epoch > turn.epoch
        release.set()
        for worker in workers:
            worker.join(timeout=3)
            assert not worker.is_alive()
        starts = [e for e in events if e["type"] == "turn.start"]
        assert [e.get("commit_id") for e in starts] == [None, "voice", "text"]
        assert [e["has_audio"] for e in starts] == [False, True, False]
        assert not any(e["type"] == "turn.error" for e in events)
        assert session.view()["stats"]["turns_interrupted"] == 3
        by_commit = {e.get("commit_id"): e["telemetry"] for e in events if e["type"] == "turn.done"}
        assert {k: t["cancel_origin"] for k, t in by_commit.items()} == {
            None: "barge_in", "voice": "new_turn", "text": "user_interrupt"}
        assert session.view()["stats"]["latest_telemetry"] == by_commit["text"]
        for t in by_commit.values():
            assert t["engine_request_started_ms"] is not None
            assert t["first_content_token_ms"] is t["first_pcm_sent_ms"] is t["first_tts_synth_ms"] is None
            assert t["clauses_synthesized"] == 0
    finally:
        release.set()
        svc.close()


def test_commit_worker_setup_failure_always_terminates(tmp_path, monkeypatch):
    svc, cid, _ = _in_process_call(tmp_path)

    def fail(*args, **kwargs):
        raise RuntimeError("internal setup diagnostic")

    try:
        session = svc.calls.by_id[svc.calls.start(cid, {"tools": False})["call_id"]]
        for target, name in ((svc, "conv"), (session, "_begin_turn_messages"), (svc, "_title_from")):
            events = []
            session._send_json = events.append
            with monkeypatch.context() as patch:
                patch.setattr(target, name, fail)
                session._commit_input({"commit_id": name, "text": "start"})
                session._turn_thread.join(timeout=3)
                assert not session._turn_thread.is_alive()
            assert [e["type"] for e in events] == ["turn.error", "turn.done", "state"]
            error, done, state = events
            assert error["commit_id"] == done["commit_id"] == name
            assert error["turn_id"] == done["turn_id"] and error["epoch"] == done["epoch"]
            assert error["code"] == "engine_error" and done["status"] == state["state"] == "error"
            assert "internal setup diagnostic" not in json.dumps(events)
            assert session._active_turn is None and not session._inflight_turns
            assert not svc.store.all("SELECT id FROM call_turns WHERE status='running'")
            assert not svc.store.all("SELECT id FROM messages WHERE status='streaming'")
        assert session.view()["stats"]["turns_failed"] == 1  # only the last created a row
    finally:
        svc.close()


def test_turn_speech_snapshot_and_stable_epoch_on_abort(tmp_path):
    svc, cid, _ = _in_process_call(tmp_path)
    events, requests = [], []
    first_clause, resume = threading.Event(), threading.Event()

    def clauses():
        yield "A sufficiently long first sentence to trigger immediate synthesis. "
        first_clause.wait(3)
        resume.wait(5)
        yield "A sufficiently long second sentence to test the voice snapshot. "

    def speech(body, **kwargs):
        requests.append(body)
        if len(requests) == 2:
            raise ValueError("invalid speech")
        first_clause.set()
        return SimpleNamespace(content_type="audio/wav", close=lambda: None,
                               iter_chunks=lambda _: iter([_make_streaming_wav(b"\x00\x00" * 480)]))

    svc.engine.stream = lambda *a, **kw: _call_stream(clauses())
    svc.engine.speech = speech
    try:
        view = svc.calls.start(cid, {"tools": False, "voice": "voice-1", "model": "selected-omni"})
        session = svc.calls.by_id[view["call_id"]]
        session._send_json = events.append
        session._commit_input({"text": "two clauses", "commit_id": "speech"})
        assert first_clause.wait(3)
        turn = session._active_turn
        session._update_settings({"voice": "voice-2", "model": "other-omni"})
        assert session.voice == "voice-2" and session.tts_model == "other-omni"
        resume.set()
        session._turn_thread.join(timeout=5)
        assert not session._turn_thread.is_alive()
        assert [(r["model"], r["voice"]) for r in requests] == [("selected-omni", "voice-1")] * 2
        start, error, done = [e for e in events if e["type"].startswith("turn.")]
        stored, = session.view()["turns"]
        assert start["turn_id"] == error["turn_id"] == done["turn_id"] == stored["turn_id"] == turn.id
        assert start["commit_id"] == error["commit_id"] == done["commit_id"] == "speech"
        assert start["epoch"] == stored["epoch"] == turn.epoch < error["epoch"] == done["epoch"]
        assert error["code"] == "tts_invalid_audio" and done["status"] == stored["status"] == "partial"
        assert not session._inflight_turns
    finally:
        resume.set()
        svc.close()


def test_selected_speech_backend_metadata():
    meta, model, loaded = select_call_model([
        {"id": "listener", "loaded": True, "capabilities": {"audio_in": True, "tts": False}},
        {"id": "speaker", "tandem": {
            "loaded": True, "voices": ["en_default"], "default_voice": "en_default",
            "capabilities": {"tts": True, "speech_streaming": True,
                             "speech_formats": ["wav", "pcm", "pcm_stream"]}}},
    ], "listener", None)
    assert loaded and model == "speaker" and meta["speech_streaming"] is True
    assert meta["voices"] == ["en_default"] and meta["default_voice"] == "en_default"
    assert meta["speech_formats"] == ["wav", "pcm", "pcm_stream"]


def test_native_pcm_before_http_eof_and_barge_in(tmp_path):
    """Real HTTPResponse, call worker and WebSocket frames over connected socket pairs."""
    for interrupt in (False, True):
        svc, cid, _ = _in_process_call(tmp_path / str(interrupt))
        upstream, peer = socket.socketpair()
        writer, reader = socket.socketpair()
        peer.settimeout(3)
        conn = http.client.HTTPConnection("localhost")
        conn.sock = upstream
        svc.engine._conn = lambda _: conn
        svc.engine.stream = lambda *a, **kw: _call_stream(["Short answer."])
        events = []
        client = _TestWsClient.__new__(_TestWsClient)
        client.sock, client._buf = reader, bytearray()
        try:
            view = svc.calls.start(cid, {"tools": False, "voice": "en_default"})
            session = svc.calls.by_id[view["call_id"]]
            session._send_json = events.append
            session.ws = CallWs(WsConn(SimpleNamespace(
                rfile=None, wfile=writer.makefile("wb", buffering=0), connection=writer)))
            session._commit_input({"text": "test speech"})
            with peer.makefile("rb") as req:
                assert req.readline().startswith(b"POST /chat-engine/v1/audio/speech ")
                headers = http.client.parse_headers(req)
                body = json.loads(req.read(int(headers["Content-Length"])))
            assert body["stream"] is True and body["response_format"] == "pcm"
            assert body["voice"] == "en_default"
            rate = 24000 if interrupt else 16000
            extra = b"" if interrupt else b"X-Tandem-Sample-Rate: 16000\r\n"
            peer.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"
                         b"Content-Type: audio/pcm; rate=24000; channels=1; format=s16le\r\n"
                         + extra + b"Connection: close\r\n\r\n1\r\nR\r\n4\r\nIFFa\r\n")
            op, data = client.recv_frame(timeout=2)
            kind, frame = decode_server_binary(data)
            assert op == 2 and kind == BIN_TTS_AUDIO and frame["pcm"] == b"RIFF"
            assert frame["sample_rate"] == rate
            turn = session._active_turn
            assert frame["epoch"] == turn.epoch and turn.ttfa_ms is not None
            assert all(turn.telemetry[k] is not None for k in (
                "first_pcm_received_ms", "first_tts_synth_ms", "first_pcm_sent_ms"))
            assert not any(e["type"] == "turn.done" for e in events)
            if interrupt:
                session.cancel_turn()
                peer.settimeout(0.5)
                assert peer.recv(1) == b""
                assert session.epoch > frame["epoch"]
                assert client.recv_frame(timeout=0.1) is None
            else:
                tail = bytes(range(255)) * 17
                peer.sendall(f"{len(tail):x}\r\n".encode() + tail + b"\r\n0\r\n\r\n")
                received = bytearray()
                while len(received) < len(tail) + 1:
                    op, data = client.recv_frame(timeout=2)
                    kind, frame = decode_server_binary(data)
                    assert kind == BIN_TTS_AUDIO and frame["epoch"] == turn.epoch
                    assert 0 < len(frame["pcm"]) <= rate * 60 // 1000 * 2
                    assert len(frame["pcm"]) % 2 == 0
                    received += frame["pcm"]
                assert received == b"a" + tail
            session._turn_thread.join(timeout=3)
            assert not session._turn_thread.is_alive()
        finally:
            svc.close()
            for sock in (upstream, peer, writer, reader):
                sock.close()


def test_pcm_negotiation_and_wav_fallback_per_backend(tmp_path):
    from chatd.engine import EngineError

    for status in (400, 415, 501, 200):
        svc, cid, _ = _in_process_call(tmp_path / str(status))
        requests, audio, events = [], [], []
        svc.engine.stream = lambda *a, **kw: _call_stream(["Short answer."])

        def speech(body, **kwargs):
            requests.append(body)
            if body.get("stream") and status != 200:
                raise EngineError(status, "unsupported format", False)
            return SimpleNamespace(content_type="audio/wav", close=lambda: None,
                                   iter_chunks=lambda _: iter([pcm16_to_wav(b"abcd", sample_rate=16000)]))

        svc.engine.speech = speech
        try:
            view = svc.calls.start(cid, {"tools": False, "voice": "en_default"})
            session = svc.calls.by_id[view["call_id"]]
            session._send_json = events.append
            session.ws = SimpleNamespace(closed=False, close=lambda **kw: None,
                                         send_tts_audio=lambda *args: audio.append(args) or True)
            for i in range(3):
                if i == 2:
                    session._update_settings({"model": "other-omni"})
                session._commit_input({"text": "test speech"})
                session._turn_thread.join(timeout=3)
                assert not session._turn_thread.is_alive()
            assert not [e for e in events if e["type"] == "turn.error"]
            assert [(sr, pcm) for _, sr, pcm in audio] == [(16000, b"abcd")] * 3
            expected = ["pcm", "wav", "pcm"] if status == 200 else ["pcm", "wav", "wav", "pcm", "wav"]
            assert [r["response_format"] for r in requests] == expected
            assert all(r["voice"] == "en_default" and
                       bool(r.get("stream")) == (r["response_format"] == "pcm") for r in requests)
        finally:
            svc.close()


def test_pcm_waiting_for_websocket_writer_drops_stale_epoch(monkeypatch):
    writer = io.BytesIO()
    conn = WsConn(SimpleNamespace(rfile=None, wfile=writer))
    epoch = [1]
    ws = CallWs(conn, audio_current=lambda value: value == epoch[0])

    def writable_after_interrupt(*args):
        epoch[0] += 1
        return True

    monkeypatch.setattr("chatd.terminals._sock_writable", writable_after_interrupt)
    assert not ws.send_tts_audio(1, 24000, b"ab")
    assert not writer.getvalue()


def test_voice_error_does_not_disable_streaming(tmp_path):
    from chatd.engine import EngineError

    svc, cid, _ = _in_process_call(tmp_path)
    requests = []
    svc.engine.stream = lambda *a, **kw: _call_stream(["Short answer."])

    def speech(body, **kwargs):
        requests.append(body)
        if body["voice"] == "stale":
            raise EngineError(400, "unknown voice or invalid voice data", False)
        return SimpleNamespace(content_type="audio/pcm", close=lambda: None,
                               iter_chunks=lambda _: iter([b"abcd"]))

    svc.engine.speech = speech
    try:
        session = svc.calls.by_id[svc.calls.start(cid, {"tools": False})["call_id"]]
        for voice in ("stale", "valid"):
            session._update_settings({"voice": voice})
            session._commit_input({"text": "test"})
            session._turn_thread.join(timeout=3)
            assert not session._wav_only
        assert [(r["voice"], r["response_format"]) for r in requests] == [
            ("stale", "pcm"), ("valid", "pcm")]
    finally:
        svc.close()


def test_companion_admission_with_legacy_settings_and_per_call_override(tmp_path):
    svc, cid, _ = _in_process_call(tmp_path)
    try:
        svc.store.run("INSERT OR REPLACE INTO meta VALUES ('omni_settings', ?)",
                      (json.dumps({"turn_pace": "patient"}),))
        view = svc.calls.start(cid, {})
        assert view["companion_id"] == "shiba" and view["turn_pace"] == "patient"
        for choice in ("shiba", "kitten", "off", "owl"):
            assert svc.patch_omni_settings({"companion_id": choice})["companion_id"] == choice
        view = svc.calls.start(cid, {"companion_id": "off"})
        session = svc.calls.by_id[view["call_id"]]
        assert view["companion_id"] == session._session_ready_payload()["companion_id"] == "off"
        assert svc.omni_settings()["companion_id"] == "owl"
    finally:
        svc.close()


def test_omni_settings_registry_preview_and_call_defaults(tmp_path):
    eng = _MockOmniEngine()
    url = eng.start()
    c = Chat(engine_url=url, data=str(tmp_path))
    try:
        defaults = c.ok("GET", "/omni/settings")
        assert defaults["location_mode"] == "off" and defaults["thinking_default"] is False
        assert defaults["turn_pace"] == defaults["duplex_sensitivity"] == "balanced"
        assert defaults["companion_id"] == "shiba"
        for patch in ({"location_mode": "on"}, {"camera_default": "no"}, {"unknown": True},
                      {"companion_id": "wolf"}, {"companion_id": None},
                      {"turn_pace": "responsive"}, {"duplex_sensitivity": "fast"}):
            assert c.call("PATCH", "/omni/settings", patch)[0] == 400
        prefs = {"default_model": "minicpm-o-4.5", "default_voice": "custom", "input_mode": "ptt",
                 "turn_pace": "fast", "duplex_sensitivity": "responsive", "companion_id": "fox",
                 "interruption_mode": "headphones", "thinking_default": False, "camera_default": False,
                 "tools_default": False, "location_mode": "ask", "preferred_mic_id": "input"}
        c.ok("PATCH", "/omni/settings", prefs)
        c.close()
        c = Chat(engine_url=url, data=str(tmp_path))
        saved = c.ok("GET", "/omni/settings")
        assert prefs.items() <= saved.items()
        catalog = [{"id": "en_default", "builtin": True}, {"id": "custom", "builtin": False}]

        def registry(model, method="GET", body=None, voice_id=None):
            assert model == prefs["default_model"]
            if method == "POST":
                return 201, body
            if method == "DELETE":
                return 200, {"deleted": voice_id}
            return 200, {"voices": catalog, "default_voice": "en_default"}

        c.svc.engine.voices = registry
        assert c.ok("GET", "/omni/voices")["voices"] == catalog
        assert c.call("POST", "/omni/voices", {"id": "custom"})[:2] == (201, {"id": "custom"})
        st, audio, h = c.call("POST", "/omni/voices/preview", {"voice": "custom"})
        assert st == 200 and h["Content-Type"] == "audio/wav" and audio.startswith(b"RIFF")
        assert eng.speech_requests[-1]["voice"] == "custom"
        path = f"/conversations/{c.new()}/calls"
        ready = c.ok("GET", path + "/readiness")
        assert c.call("POST", path, {"companion_id": "wolf"})[0] == 400
        view = c.call("POST", path, {})[1]
        session = c.svc.calls.by_id[view["call_id"]]
        assert view["companion_id"] == session._session_ready_payload()["companion_id"] == "fox"
        for data in (ready, view, session._session_ready_payload()):
            assert data["voice"] == "custom" and data["voices"] == catalog
            assert "speech_streaming" in data
        assert not view["thinking"] and not view["tools_enabled"] and not view["video_enabled"]
        assert view["input_mode"] == "ptt" and view["interruption_mode"] == "headphones"
        assert view["turn_pace"] == "fast" and view["duplex_sensitivity"] == "responsive"
        path += "/" + view["call_id"]
        assert c.call("PATCH", path, {"turn_pace": "invalid"})[0] == 400
        patch = {"turn_pace": "patient", "duplex_sensitivity": "balanced"}
        assert patch.items() <= c.ok("PATCH", path, patch).items()
        assert patch.items() <= c.ok("GET", path).items()
        assert patch.items() <= session._session_ready_payload().items()
        session.end()
        assert patch.items() <= c.ok("GET", path).items()
        assert c.call("PATCH", path, patch)[0] == 404
        c.ok("PATCH", "/omni/settings", {"thinking_default": True})
        calls = path.rsplit("/", 1)[0]
        assert c.call("POST", calls, {"thinking": None})[1]["thinking"] is True
        assert c.call("POST", calls, {"thinking": False})[1]["thinking"] is False
        assert c.ok("DELETE", "/omni/voices/custom")["deleted"] == "custom"
        assert c.ok("GET", "/omni/settings")["default_voice"] == "default"
    finally:
        c.close()
        eng.close()


def test_location_opt_in_cache_prefix_redaction_and_revocation(tmp_path, monkeypatch):
    from chatd import location, tools
    from chatd.calls import CallSession

    lookups = []
    monkeypatch.setattr(location, "_cache", {})
    monkeypatch.setattr(location, "_last", -10)
    monkeypatch.setattr(location, "_lookup", lambda *cell: lookups.append(cell) or {"label": "Central"})
    point = {"lat": 23.123456, "lon": -12.987654, "timezone": "UTC"}
    svc, cid, _ = _in_process_call(tmp_path)
    requests = []
    svc.engine.stream = lambda body, headers, **kw: requests.append(
        (json.loads(body), headers)) or _call_stream([])
    try:
        session = svc.calls.by_id[svc.calls.start(cid, {})["call_id"]]
        turn = SimpleNamespace(cancel_event=threading.Event())
        tool = tools.BY_NAME["get_client_location"]
        ctx = SimpleNamespace(run=SimpleNamespace(client_location=lambda: session._location(turn)))
        assert tool.risk == "read"
        session._location_reply({"location": point})
        assert json.loads(tool.executor(ctx, {}).content) == location.DISABLED
        for mode in ("off", "call", "off"):
            session._update_settings({"location_mode": mode})
            if mode == "call":
                session._location_reply({"location": point})
                result = tool.executor(ctx, {})
                assert json.loads(result.content)["label"] == "Central"
                rec = CallSession._tool_record({"id": "one", "name": tool.name, "arguments": "{}"},
                                               tool, result, status="done", step=1)
                assert "23.123" not in json.dumps(rec["part"]) + rec["summary"]
                assert "Central" in rec["model_content"]
            session._commit_input({"text": "near me"})
            session._turn_thread.join(timeout=4)
        assert len(lookups) == 1
        assert session._fix is None
        first, shared, last = (r[0] for r in requests)
        assert first["messages"][0] == shared["messages"][0] == last["messages"][0]
        assert first["tools"] == shared["tools"] == last["tools"]
        assert "[Location: Central (~23.123, -12.988)]" in shared["messages"][-1]["content"]
        assert requests[1][1]["X-Tandem-Memory"] == "read"
        assert "23.123" not in json.dumps(last) + json.dumps(svc._messages(cid))
        assert not location.fix({"lat": float("nan"), "lon": 0})
        monkeypatch.setattr(location, "_last", -10)
        monkeypatch.setattr(location, "_lookup", lambda *args: (_ for _ in ()).throw(OSError()))
        assert location.describe(location.fix({**point, "lat": 10}))["timezone"] == "UTC"
    finally:
        svc.close()


def test_location_ask_is_one_shot_and_ignores_late_reply(tmp_path, monkeypatch):
    from chatd import location
    monkeypatch.setattr(location, "reverse", lambda point: {})
    svc, cid, _ = _in_process_call(tmp_path)
    try:
        session = svc.calls.by_id[svc.calls.start(cid, {"location_mode": "ask"})["call_id"]]
        session.ws = SimpleNamespace(closed=False, close=lambda **kw: None)
        turn = SimpleNamespace(cancel_event=threading.Event())
        pending = []
        def reply(msg):
            if msg["type"] == "location.request":
                pending.append(msg["id"])
                session._handle_text(json.dumps({"type": "location.reply", "id": msg["id"],
                                                 "location": {"lat": 1, "lon": 2}}).encode())
        session._send_json = reply
        for _ in range(2):
            assert session._location(turn)["available"] and not session._fix
        assert len(set(pending)) == 2
        session._update_settings({"location_mode": "off"})
        session._location_reply({"id": pending[-1], "location": {"lat": 1, "lon": 2}})
        assert session._location(turn) == location.DISABLED and not session._fix
    finally:
        svc.close()


def test_text_location_current_turn_only_and_ask_tool(monkeypatch):
    from chatd import location
    monkeypatch.setattr(location, "reverse", lambda point: {"label": "Central"})
    c = Chat()
    try:
        for mode in ("off", "ask", "call"):
            cid = c.new()
            c.ok("PATCH", "/omni/settings", {"share_chat_location": True, "location_mode": mode})
            c.ok("POST", f"/conversations/{cid}/messages", {
                "text": 'FAKE_CALLS [{"name":"get_client_location","arguments":{}}]',
                "client_msg_id": mode, "location": {"lat": 23.12349, "lon": -12.9878}})
            snapshot = c.wait_idle(cid)
            messages = c.last_body()["messages"]
            assert messages[-1]["role"] == "tool", messages[-1]
            assert ("23.123" in messages[-1]["content"]) == (mode != "off")
            user = next(m for m in messages if m["role"] == "user")
            assert ("[Location: Central" in str(user)) == (mode == "call")
            assert "23.123" not in json.dumps(snapshot) + str(c.lines)
            c.send(cid, "follow up")
            c.wait_idle(cid)
            assert "23.123" not in json.dumps(c.last_body())
    finally:
        c.close()


def test_voice_is_bound_to_speech_destination_and_snapshotted_per_turn(tmp_path):
    svc, cid, state = _in_process_call(tmp_path)
    state.update(speech_backend="first", speech_streaming=True)
    svc.engine.voices = lambda *a: (200, {"voices": ["main", "custom"], "default_voice": "main"})
    voices = []
    opened, proceed = threading.Event(), threading.Event()

    def stream(*args, **kwargs):
        opened.set()
        assert proceed.wait(3)
        return _call_stream(["One sentence."])

    def speech(body, **kwargs):
        voices.append(body["voice"])
        return SimpleNamespace(content_type="audio/pcm", close=lambda: None,
                               iter_chunks=lambda _: iter([b"abcd"]))

    svc.engine.stream, svc.engine.speech = stream, speech
    try:
        svc.patch_omni_settings({"default_voice": "custom"})
        assert svc.calls.readiness(cid, None)["voice"] == "custom"
        state.update(speech_backend="second")
        assert svc.calls.readiness(cid, None)["voice"] == "main"
        state.update(speech_backend="first")
        view = svc.calls.start(cid, {"tools": False})
        assert view["voice"] == "custom" and view["speech_streaming"]
        session = svc.calls.by_id[view["call_id"]]
        session._commit_input({"text": "first"})
        assert opened.wait(3)
        session._update_settings({"voice": "main"})
        proceed.set()
        session._turn_thread.join(timeout=3)
        session._commit_input({"text": "second"})
        session._turn_thread.join(timeout=3)
        assert voices == ["custom", "main"]
    finally:
        proceed.set()
        svc.close()


def test_location_tool_over_call_wire_and_redacted_echo(tmp_path, monkeypatch):
    from chatd import location
    monkeypatch.setattr(location, "reverse", lambda point: {"label": "Central"})
    svc, cid, _ = _in_process_call(tmp_path)
    requests, events = [], []

    def stream(body, headers, **kwargs):
        requests.append((json.loads(body), headers))
        if len(requests) == 1:
            tool = {"index": 0, "id": "where", "type": "function",
                    "function": {"name": "get_client_location", "arguments": "{}"}}
            return SimpleNamespace(close=lambda: None, events=lambda: iter([
                ("data", {"choices": [{"delta": {"tool_calls": [tool]}, "finish_reason": "tool_calls"}]}),
                ("done", None)]))
        return _call_stream(["23.", "120, -12.98 and 3.14159."])

    svc.engine.stream = stream
    svc.engine.speech = lambda *a, **kw: SimpleNamespace(
        content_type="audio/pcm", close=lambda: None, iter_chunks=lambda _: iter([b"abcd"]))
    try:
        session = svc.calls.by_id[svc.calls.start(cid, {"location_mode": "ask"})["call_id"]]
        session.ws = SimpleNamespace(closed=False, close=lambda **kw: None, send_tts_audio=lambda *a: True)

        def reply(msg):
            events.append(msg)
            if msg["type"] == "location.request":
                session._location_reply({"id": msg["id"], "status": "granted",
                                         "location": {"lat": 23.12, "lon": -12.98}})

        session._send_json = reply
        session._commit_input({"text": "near me"})
        session._turn_thread.join(timeout=4)
        assert len(requests) == 2 and not session._fix
        assert "23.12" not in str(requests[0])
        assert json.loads(requests[1][0]["messages"][-1]["content"])["label"] == "Central"
        assert requests[1][1]["X-Tandem-Private-Location"] == "1"
        assert not any(e["type"] == "permission.request" for e in events)
        saved = json.dumps(svc._messages(cid))
        assert "23.12" not in saved and "-12.98" not in saved
        assert location.REDACTED in saved and "3.14159" in saved
    finally:
        svc.close()


def test_reverse_lookup_uses_coarse_cell_and_expires_after_fifteen_minutes(monkeypatch):
    from chatd import location
    now = [1000.]
    requests = []

    def request(url, **opts):
        requests.append((url, opts))
        return 200, "application/json", json.dumps({"address": {
            "suburb": "Harbour", "borough": "West", "town": "Test City", "country": "Test"
        }}).encode()

    monkeypatch.setattr(location, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(location, "_cache", {})
    monkeypatch.setattr(location, "_last", -10.)
    monkeypatch.setattr(location.egress, "request", request)
    point = {"lat": 12.341, "lon": 0.001}
    place = location.reverse(point)
    assert place["label"] == "Harbour, West, Test City, Test"
    url, options = requests[0]
    assert "12.341" not in url and "0.001" not in url
    assert options["timeout"] == 2.5 and options["redirects"] == 0
    now[0] += 899
    assert location.reverse(dict(point, lat=12.342)) == place and len(requests) == 1
    now[0] += 1
    assert location.reverse(point) == place and len(requests) == 2
