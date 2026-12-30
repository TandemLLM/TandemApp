"""A native realtime session owned by one call WS. Media stays binary end to end."""
from __future__ import annotations

import http.client
import json
import queue
import struct
import threading
from urllib.parse import urlencode

from chatd import location, tools
from chatd.call_wire import MAX_VIDEO_FRAME_BYTES
from chatd.ids import iso, now_ms
from chatd.k8s import WebSocket
from proxy.realtime import connect

# Native headers are little-endian, unlike the turn-based v2 headers.
_UNIT = struct.Struct("<BIIII")
_TTS = struct.Struct("<BII")
_SPEAK_THRESHOLDS = {"responsive": 0.45, "balanced": 0.60, "patient": 0.72}
_FALLBACK = "Full-duplex is unavailable on this backend. Continuing in turn-based mode."


def _json(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()


def _text(value):
    return value.encode()[:8191].decode(errors="ignore")


def negotiate(call):
    if (call.preferences.get("call_mode") == "full_duplex"
            and not call.model_meta.get("realtime_duplex")):
        call.preferences.update(call_mode="turn_based", mode_notice=_FALLBACK)


def configure(call, settings=None):
    """Negotiate on attach and on live mode/model changes, before announcing readiness."""
    patch = settings or {}
    prefs = call.preferences
    if patch.get("aec_mode") in ("auto", "on", "off"):
        prefs["aec_mode"] = patch["aec_mode"]
    mode = patch.get("call_mode", prefs.get("call_mode", "turn_based"))
    if mode not in ("turn_based", "full_duplex"):
        mode = prefs.get("call_mode", "turn_based")
    old = call.duplex
    restart = settings is None or "model" in patch or (mode == "full_duplex") != bool(old)
    if restart:
        call.duplex = None
        if old:
            old.close()
        if old or mode == "full_duplex":
            call.cancel_turn(emit_listening=False)
            with call.lock:
                call._mic_buf.clear()
                call._video_ring.clear()
                call.state = "listening"
    try:
        if mode == "full_duplex":
            if not call.model_meta.get("realtime_duplex"):
                raise OSError("Not supported")
            if restart:
                call.duplex = DuplexBridge(call)
            if restart or patch.keys() & {"thinking", "tools", "voice", "duplex_sensitivity"}:
                call.duplex.update()
            prefs.pop("mode_notice", None)
        elif "call_mode" in patch:
            prefs.pop("mode_notice", None)
        prefs["call_mode"] = mode
    except (OSError, ValueError, http.client.HTTPException):
        failed, call.duplex = call.duplex, None
        if failed:
            failed.close()
        prefs.update(call_mode="turn_based", mode_notice=_FALLBACK)
    with call.lock:
        call.manager.memory.notify_activity(call)
    if call.ended:
        if call.duplex:
            call.duplex.close()
        return
    if not call.duplex:
        call._ensure_tts_worker()
    if settings is None:
        return  # serve_ws announces readiness and starts the receiver after the initial state.
    switched = restart and bool(old or mode == "full_duplex")
    call._announce_ready(restart_duplex=switched, epoch=call.epoch)
    if call.duplex and restart:
        call.duplex.start()


class DuplexBridge:
    def __init__(self, call):
        self.call = call
        engine = call.svc.engine
        path = engine.prefix + "/v1/realtime"
        if engine.prefix.endswith("/chat-engine"):
            path += "?" + urlencode({"model": call.model})
        # Reuse chatd's stdlib RFC 6455 client for masking, fragmentation and serialized writes.
        self.ws = WebSocket(connect(engine._conn(12), path, engine._headers()), "")
        self._upstream_epoch = None
        self._interrupt_seq = None
        self.seq = 0
        self.cancel = threading.Event()
        self.jobs = queue.Queue(maxsize=16)
        self.advertised = set()
        # Serialize the receiver, tool results and hangup without holding the call
        # lock across conversation/SQLite writes.
        self._turn_lock = threading.Lock()
        self._turn = None
        self._turn_text = ""
        self._turn_parts = []
        self._turn_calls = []

    def start(self):
        for run in (self._read, self._tools):
            threading.Thread(target=run, daemon=True).start()

    def close(self):
        self.cancel.set()
        self.ws.close()
        with self._turn_lock:
            self._finish_turn(interrupted=True)

    def _active(self):
        return self.call.duplex is self and not self.call.ended and not self.ws.closed

    def _available(self, settings):
        c = self.call
        if not c.tools_enabled or c.model_meta.get("tools") is False:
            return []
        if hasattr(c, "_voice_tools"):
            return c._voice_tools(settings, c._model_info())
        return c.svc.tools_for(dict(settings, _call=True), c._model_info(), c.conversation_id)

    def update(self):
        from chatd.calls import _compact_call_schema, _voice_system_prompt
        c = self.call
        self._cancel_tools()
        settings = c.svc.settings_of(c.conversation_id)
        schemas, names = [], []
        size = 2
        for tool in self._available(settings):
            schema = _compact_call_schema(tool.openai())
            cost = len(_json(schema)) + 1
            if size + cost < 16384:
                schemas.append(schema)
                names.append(tool.name)
                size += cost
        self.advertised = set(names)
        prompt_text = getattr(c.svc, "prompt_text", None)
        prompt = prompt_text(settings["prompt_id"]) if prompt_text and settings.get("prompt_id") else None
        system = _voice_system_prompt(has_video=bool(c.model_meta.get("vision")), has_audio=True,
                                      tools_enabled=c.tools_enabled, tool_names=names, base_prompt=prompt)
        threshold = _SPEAK_THRESHOLDS[c.preferences.get("duplex_sensitivity", "balanced")]
        self.ws.send(1, _json(dict(type="session.update", voice=c._voice_info()["voice"],
                                   system_prompt=_text(system), tools=schemas, thinking=c.thinking,
                                   p_speak_threshold=threshold, max_unit_tokens=24)))

    def _send(self, opcode, data):
        try:
            self.ws.send(opcode, data)
        except OSError:
            self._fallback()

    def speak_update(self, line):
        if self._active():
            self.control(dict(type="duplex.text_inject",
                              text=f"Background task update: {line} Briefly tell the user this result now."))

    def unit(self, data):
        c = self.call
        if len(data) >= _UNIT.size:
            tag, seq, flags, pcm, jpeg = _UNIT.unpack_from(data)
            if (tag == 17 and seq > self.seq and flags <= 7 and pcm == 32000
                    and jpeg <= MAX_VIDEO_FRAME_BYTES and bool(flags & 2) == bool(jpeg)
                    and len(data) == _UNIT.size + pcm + jpeg
                    and (not jpeg or (c.video_enabled and c.model_meta.get("vision")
                                      and jpeg >= 12 and data[32017:32019] == b"\xff\xd8"))):
                self.seq = seq
                self._send(2, data)
                return
        c._send_json({"type": "duplex.error", "message": "Invalid realtime media unit."})

    def _cancel_tools(self):
        with self.call.lock:
            self.cancel.set()
            self.cancel = threading.Event()
            for wait in self.call._pending_perms.values():
                wait["event"].set()

    def begin_interrupt(self):
        # Called under the call lock with the local epoch bump. Until the
        # listening acknowledgement, in-flight PCM still belongs to the old turn.
        self._interrupt_seq = self.seq

    def interrupt(self, reason):
        self._cancel_tools()
        with self._turn_lock:
            self._finish_turn(interrupted=True)
        self._send(1, _json(dict(type="duplex.interrupt",
                                 reason="barge_in" if reason == "barge_in" else "user_interrupt")))

    def control(self, obj):
        kind = obj.get("type")
        if kind == "duplex.interrupt":
            self.call.cancel_turn(origin=obj.get("reason"))
        elif kind == "duplex.reset":
            self._cancel_tools()
            with self._turn_lock:
                self._finish_turn(interrupted=True)
            self._send(1, _json({"type": kind}))
        elif kind == "duplex.text_inject" and isinstance(obj.get("text"), str) and obj["text"].strip():
            self._send(1, _json(dict(type=kind, text=_text(obj["text"]))))

    def _fallback(self):
        c = self.call
        with c.lock:
            if c.duplex is not self or c.ended:
                return
            c.duplex = None
            c.preferences.update(call_mode="turn_based", mode_notice=_FALLBACK)
        self.close()
        c.cancel_turn(emit_listening=False)
        configure(c, {})
        c._emit_state("listening", c.epoch)

    def _read(self):
        try:
            while self._active():
                frames = self.ws.read(0.1)
                if frames is None:
                    break
                for opcode, data in frames:
                    if not self._active() or opcode == 8:
                        return
                    if opcode == 9:
                        self.ws.send(10, data)
                    elif opcode == 2:
                        self.audio(data)
                    elif opcode == 1:
                        self.event(json.loads(data))
        except (OSError, ValueError, queue.Full):
            pass
        finally:
            self._fallback()

    def audio(self, data):
        if len(data) <= _TTS.size or (len(data) - _TTS.size) % 2:
            return
        kind, epoch, rate = _TTS.unpack_from(data)
        c = self.call
        if kind != 3 or rate != 24000:
            return
        with c.lock:
            if self._interrupt_seq is not None or epoch != self._upstream_epoch:
                return
            browser, local = c.ws, c.epoch
        if browser:
            if epoch != local:
                data = _TTS.pack(kind, local, rate) + memoryview(data)[_TTS.size:]
            browser.ws.send(2, data, lock_timeout=browser.WRITE_LOCK_TIMEOUT_S,
                            still_current=lambda: (self._active() and local == c.epoch
                                                   and epoch == self._upstream_epoch
                                                   and self._interrupt_seq is None))

    def _current_turn(self):
        if self._turn is None:
            from chatd.calls import _TurnContext
            c = self.call
            self._turn = _TurnContext(epoch=c.epoch, commit_id=None, model=c.model, tts_model=c.tts_model,
                                      voice=c.voice, tts_available=True, thinking=c.thinking,
                                      tools_enabled=c.tools_enabled, text="", pcm=b"", frames=[], include_video=False)
        return self._turn

    def _flush_text(self):
        # A tool result ends a step. Keep subsequent speech after that result in chat history.
        if text := self._turn_text.strip():
            self._turn_parts.append(dict(type="text", text=text, step=len(self._turn_calls) + 1))
        self._turn_text = ""

    def _finish_turn(self, *, interrupted=False):
        """Publish a complete pair once, including when close races the last state."""
        self._flush_text()
        turn, self._turn = self._turn, None
        parts, self._turn_parts = self._turn_parts, []
        calls, self._turn_calls = self._turn_calls, []
        if not parts:
            return
        if hasattr(turn, "location_numbers"):
            parts, calls = location.redact([parts, calls], turn.location_numbers)
        text = " ".join(p["text"] for p in parts if p["type"] == "text")
        c = self.call
        svc = c.svc
        status = "interrupted" if interrupted else "completed"
        reply_id = None
        try:
            conv = svc.conv(c.conversation_id)
            with conv.lock:
                with svc.store.tx() as db:
                    head = svc._row(conv.id)["head_id"]
                    user = svc._insert_message(conv.id, head, "user",
                                               [dict(type="text", text="[Voice turn]")], "done")
                    reply = svc._insert_message(conv.id, user["id"], "assistant", parts,
                                                "stopped" if interrupted else "done")
                    db.execute(
                        "INSERT INTO call_turns (id, call_id, conversation_id, epoch, user_message_id, "
                        "assistant_message_id, started, ended, status, tool_calls_count, interrupted) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (turn.id, c.id, conv.id, turn.epoch, user["id"], reply["id"],
                         turn.started_ms, now_ms(), status, len(calls), int(interrupted)))
                reply_id = reply["id"]
                branch, messages = svc._branch(conv, reply_id)
                children = svc._children(messages)
                for message in (user, reply):
                    svc.emit(conv, dict(type="message.created", message=svc._wire_message(message, children)))
                svc.summary_changed(conv, status=svc._status(conv, branch), updated_at=iso(reply["created"]))
        except Exception as exc:
            # A failed write must never prevent hangup or tear down realtime audio.
            svc.log(f"[call] duplex turn persistence failed: {type(exc).__name__}")
        c._send_json(dict(type="turn.done", **turn.wire_identity(), status=status if reply_id else "error",
                          assistant_message_id=reply_id, text=text, reasoning="", tool_calls=calls,
                          interrupted=interrupted, ttfa_ms=None, tts_rtf=None))

    def event(self, event):
        if not isinstance(event, dict):
            return
        c = self.call
        kind = event.get("type")
        is_delta = kind in ("duplex.text.delta", "duplex.thinking.delta")
        if kind == "session.ready":
            event = dict(event, type="duplex.state", state="listening")
        elif not is_delta and kind not in ("duplex.tool_call", "duplex.state", "duplex.unit_done",
                                           "duplex.context_limit", "duplex.error"):
            return
        delta = event.get("delta", event.get("text")) if is_delta else ""
        if not isinstance(delta, str):
            return
        # Thinking follows the same generation as speech but stays out of the transcript.
        spoken = kind == "duplex.text.delta" and bool(delta)
        state = "speaking" if spoken else event.get("state")
        with c.lock:
            epoch = event.get("gen_epoch", self._upstream_epoch)
            if not self._active() or (epoch is not None and (type(epoch) is not int or epoch < 0)):
                return
            if self._interrupt_seq is not None and (is_delta or kind == "duplex.tool_call"):
                return
            finished = c.state == "speaking" and state in ("listening", "paused")
            if kind == "session.ready":
                if self._upstream_epoch is not None:
                    c.epoch += 1  # Session reset or new voice.
                    self._interrupt_seq = None
                    finished = True
                self._upstream_epoch = epoch
            elif epoch is not None:
                if self._upstream_epoch is not None and epoch < self._upstream_epoch:
                    return
                if is_delta or kind in ("duplex.state", "duplex.unit_done"):
                    if (self._upstream_epoch is not None and epoch > self._upstream_epoch
                            and self._interrupt_seq is None and c.state == "speaking"):
                        # A new generation can start without an intervening listening decision.
                        c.epoch += 1
                        finished = True
                    self._upstream_epoch = epoch
                    # Older engines may acknowledge consecutive interrupts with
                    # the same epoch. Never predict it from the local counter.
                    # A unit submitted after the interrupt also proves the
                    # engine has processed the ordered control frame.
                    seq = event.get("unit_seq")
                    if self._interrupt_seq is not None and (
                        (kind == "duplex.state" and state in ("listening", "paused"))
                        or (type(seq) is int and seq > self._interrupt_seq)
                    ):
                        self._interrupt_seq = None
            if "gen_epoch" in event:
                event = dict(event, gen_epoch=c.epoch)
            cancel = self.cancel
            if state in ("listening", "speaking", "tool_call", "paused"):
                c.state = state
        with self._turn_lock:
            if cancel.is_set() or not self._active():
                return
            if finished:
                self._finish_turn()
            if spoken:
                self._current_turn()
                if self._turn_text.endswith((".", "!", "?")) and delta[0].isalnum():
                    self._turn_text += " "
                self._turn_text += delta
        c._send_json(event)
        if kind == "duplex.tool_call":
            self.jobs.put_nowait((event, cancel))

    def _tools(self):
        # Serialize prompts since the call UI can show one permission at a time.
        while self._active():
            try:
                event, cancel = self.jobs.get(timeout=0.5)
            except queue.Empty:
                continue
            if cancel.is_set() or not self._active():
                continue
            try:
                self._tool(event, cancel)
            except Exception:
                self._fallback()
                return

    def _tool(self, event, cancel):
        from chatd.calls import _CALL_ID_RE
        c = self.call
        name, cid = event.get("name"), event.get("call_id")
        if not isinstance(name, str) or not isinstance(cid, str) or not _CALL_ID_RE.fullmatch(cid):
            raise ValueError("Invalid tool request")
        args = event.get("arguments", {})
        raw = args if isinstance(args, str) else json.dumps(args)
        try:
            parsed = tools.parse_args(raw)
            label = tools.summary(name, parsed)
        except tools.ToolError:
            parsed, label = None, name
        tc = dict(id=cid, name=name, arguments=raw)
        settings = c.svc.settings_of(c.conversation_id)
        allowed = {t.name: t for t in self._available(settings) if t.name in self.advertised}
        with self._turn_lock:
            if cancel.is_set() or not self._active():
                return
            turn = self._current_turn()
            turn.cancel_event = cancel
            step = len(self._turn_calls) + 1
        c._send_json(dict(type="tool.call", epoch=turn.epoch, call_id=cid, name=name,
                          arguments=raw, label=label))
        result, = c._execute_tool_calls(conv=c.svc.conv(c.conversation_id), turn=turn, step=step,
                                        parsed_calls=[(tc, parsed, label)], tools_by_name=allowed,
                                        settings=settings)
        summary = dict(call_id=cid, name=name, status=result["status"], summary=result["summary"])
        with self._turn_lock:
            if cancel.is_set() or not self._active():
                return
            self._current_turn()
            self._flush_text()
            self._turn_parts.append(result["part"])
            self._turn_calls.append(summary)
        c._send_json(dict(type="tool.result", epoch=turn.epoch, **summary))
        self._send(1, _json(dict(type="duplex.tool_result", call_id=cid, name=name,
                                 content=_text(result["model_content"]))))
