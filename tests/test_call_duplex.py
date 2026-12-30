"""Call WS v2 -> chatd -> controller -> native realtime, with a scripted engine."""
from __future__ import annotations

import json
import queue
import struct
import threading
from contextlib import contextmanager, closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock, patch

from proxy_util import Proxy, api_key, run
from chatd_util import Chat
from chatd.call_duplex import DuplexBridge
from chatd.call_tasks import Job
from chatd.calls import inspect_model_modalities
from chatd.terminals import WsConn, ws_accept
from proxy import app, authz, tokens
from test_chatd_calls import _TestWsClient, _in_process_call

AUDIO = struct.pack("<BIIhh", 3, 1, 24000, 217, -14)
JPEG = b"\xff\xd8" + bytes(8) + b"\xff\xd9"
UNIT = struct.pack("<BIIII", 17, 1, 2, 32000, len(JPEG)) + bytes(32000) + JPEG
UPGRADE = {"Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13",
           "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="}


@contextmanager
def _gateway():
    received = queue.Queue()
    caps = {"ready": True, "features": {"vision": True, "audio_in": True, "tts": True}}
    card = {"id": "voice", "tandem": {"loaded": True, "realtime_duplex": True,
                                       "capabilities": caps["features"]}}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            path = self.path.partition("?")[0]
            if path == "/v1/realtime":
                assert not self.headers.get("Authorization")
                assert ws_accept(self)
                ws = WsConn(self)
                epoch = 1
                while msg := ws.recv():
                    op, data = msg
                    if op == 2:
                        received.put(data)
                        if epoch > 1:
                            ws.binary(AUDIO)  # Delayed old PCM must never be relabelled.
                            ws.text(json.dumps(dict(type="duplex.state", state="speaking", gen_epoch=epoch)))
                            ws.text(json.dumps(dict(type="duplex.text.delta", delta="OK", gen_epoch=epoch)))
                        ws.binary(struct.pack("<BI", 3, epoch) + AUDIO[5:])
                        ws.text(json.dumps(dict(type="duplex.unit_done", gen_epoch=epoch, kv_pos=91,
                                                kv_max=256, prefill_ms=20, first_pcm_ms=42)))
                        continue
                    event = json.loads(data)
                    received.put(event)
                    if event["type"] == "session.update":
                        ws.text('{"type":"session.ready","gen_epoch":1}')
                    if event["type"] == "duplex.text_inject":
                        name = event["text"]
                        ws.text(json.dumps(dict(type="duplex.tool_call", call_id="request-" + name,
                                                name=name, arguments={"path": "notes.txt", **(
                                                    {"content": "new"} if name == "write_file" else {})})))
                    if event["type"] == "duplex.interrupt":
                        epoch = 2  # Reproduce the older engine coalescing both interrupts.
                        ws.binary(AUDIO)
                        ws.text('{"type":"duplex.state","state":"listening","gen_epoch":2,"p_speak":0.1}')
                return
            doc = {"/v1/models": {"data": [card]}, "/v1/capabilities": caps,
                   "/health": {"status": "ok"}, "/v1/audio/voices": {"voices": ["default"]}}.get(path)
            raw = json.dumps(doc).encode()
            self.send_response(200 if doc else 404)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(raw)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with Proxy() as px:
                px.svc.cfg.create_backend(dict(id="audio", label="Voice", kind="tandemllm",
                                               url=f"http://127.0.0.1:{server.server_port}/v1"))
                px.sync()
                yield px, caps, received
        finally:
            server.shutdown()


def test_realtime_permissions_and_model_card():
    assert authz.permission_for("GET", "/v1/realtime") == "inference"
    assert tokens.scope_for("GET", "/v1/realtime?model=voice") == ("inference:openai",)
    assert authz.permission_for("GET", "/chat-engine/v1/realtime") == "chat-engine"
    assert tokens.scope_for("GET", "/chat-engine/v1/realtime") == ("chat-engine",)
    assert inspect_model_modalities({"tandem": {"realtime_duplex": True}})["realtime_duplex"]
    assert not inspect_model_modalities({"id": "omni"})["realtime_duplex"]


def test_proxy_bidirectional_and_loading():
    with _gateway() as (px, caps, received):
        headers = {"Authorization": "Bearer " + api_key(px, scopes=("inference:openai",))}
        path = "/v1/realtime?model=voice&backend=audio"
        assert px.get("/chat-engine" + path, headers)[0] in (401, 403)
        assert px.get(path, headers)[0] == 400
        caps.update(ready=False, reasons=["weights_loading"])
        status, _, raw = px.get(path, {**headers, **UPGRADE})
        assert status == 503 and "not ready" in json.loads(raw)["error"]["message"]
        caps.update(ready=True, reasons=[])
        px.sync()
        for url in (path, "/v1/realtime?backend=audio"):
            with closing(_TestWsClient(px.port, url, headers)) as client:
                client.send_binary(UNIT)
                assert received.get(timeout=3) == UNIT
                assert client.recv_frame(3) == (2, AUDIO)
                assert json.loads(client.recv_frame(3)[1])["type"] == "duplex.unit_done"


def test_bridge_relay_tools_and_interrupt():
    with _gateway() as (px, _, received):
        key = app.STATE["accounts"].tokens.mint_service(tokens.CHATD_SERVICE, tokens.CHATD_SCOPES,
                                                        memory_user=tokens.CHATD_LABEL)
        with closing(Chat(engine_url=f"http://127.0.0.1:{px.port}/chat-engine", engine_key=key)) as c:
            cid = c.new()
            c.svc.update_settings(cid, {"tools": ["read_file", "write_file"]})
            c.svc.workspace(cid).write("notes.txt", b"sample value 42")
            c.ok("PUT", f"/conversations/{cid}/permission-mode", {"mode": "ask"})
            c.ok("PATCH", "/tools/write_file", {"policy": "ask"})
            c.ok("PATCH", "/tools/read_file", {"policy": "always"})
            c.ok("PATCH", "/omni/settings", {"call_mode": "full_duplex", "aec_mode": "on"})
            assert c.ok("GET", "/omni/settings")["aec_mode"] == "on"
            assert c.call("PATCH", "/omni/settings", {"call_mode": "bad"})[0] == 400
            status, view, _ = c.call("POST", f"/conversations/{cid}/calls", {"model": "voice"})
            assert status == 201, view
            with closing(_TestWsClient(c.port, view["ws_path"])) as client:
                def until(kind):
                    return client.collect_until(lambda m: m["type"] == kind, timeout=4)[0][-1]

                assert until("session.ready")["call_mode"] == "full_duplex"
                update = received.get(timeout=3)
                assert update["type"] == "session.update" and update["voice"] == "default"
                assert update["tools"] and update["thinking"] is False and update["system_prompt"]
                assert "Never say 'Let me check' without making the tool call" in update["system_prompt"]
                assert update["p_speak_threshold"] == 0.60 and update["max_unit_tokens"] == 24
                assert until("duplex.state")["gen_epoch"] == 1
                client.send_binary(UNIT[:-1])
                assert "Invalid" in until("duplex.error")["message"]
                client.send_binary(UNIT)
                assert received.get(timeout=3) == UNIT
                assert client.recv_frame(3) == (2, AUDIO)
                assert until("duplex.unit_done")["kv_pos"] == 91
                client.send_binary(UNIT)
                assert "Invalid" in until("duplex.error")["message"]  # Duplicate sequence.
                client.send_json(dict(type="call.settings", video_enabled=False))
                assert not until("session.ready")["video_enabled"]
                client.send_binary(struct.pack("<BIIII", 17, 2, 2, 32000, len(JPEG)) + UNIT[17:])
                assert "Invalid" in until("duplex.error")["message"]
                for name, result in (("read_file", "42"), ("write_file", "denied")):
                    client.send_json(dict(type="duplex.text_inject", text=name))
                    assert received.get(timeout=3)["text"] == name
                    assert until("duplex.tool_call")["name"] == name
                    if name == "write_file":
                        ask = until("permission.request")
                        client.send_json(dict(type="permission.reply", id=ask["id"], decision="deny"))
                    answer = received.get(timeout=4)
                    assert answer["type"] == "duplex.tool_result" and answer["name"] == name
                    assert answer["call_id"] == "request-" + name and result in answer["content"].lower()
                    until("tool.result")
                interrupt = {"type": "duplex.interrupt", "reason": "barge_in"}
                client.send_json(interrupt)
                done = until("turn.done")
                assert done["interrupted"] and not done["text"]
                assert [t["status"] for t in done["tool_calls"]] == ["done", "denied"]
                parts = c.svc._messages(cid)[done["assistant_message_id"]]["parts"]
                assert [p["name"] for p in parts] == ["read_file", "write_file"]
                assert "42" in parts[0]["output"]["content"]
                assert c.svc.calls.get(cid, view["call_id"])["stats"]["tool_calls_total"] == 2
                client.send_json(interrupt)
                for _ in range(2):
                    assert received.get(timeout=3) == interrupt
                    events, pcm = client.collect_until(lambda e: e["type"] == "duplex.state", timeout=4)
                    assert not pcm and events[-1]["state"] == "listening"
                assert events[-1]["gen_epoch"] == 3
                for seq in (2, 3):
                    unit = struct.pack("<BIIII", 17, seq, 0, 32000, 0) + bytes(32000)
                    client.send_binary(unit)
                    assert received.get(timeout=3) == unit
                    assert until("duplex.state")["gen_epoch"] == 3
                    delta = until("duplex.text.delta")
                    assert delta["delta"] == "OK" and delta["gen_epoch"] == 3
                    assert client.recv_frame(3) == (2, struct.pack("<BI", 3, 3) + AUDIO[5:])
                    assert until("duplex.unit_done")["gen_epoch"] == 3
                client.send_json({"type": "duplex.reset"})
                assert received.get(timeout=3) == {"type": "duplex.reset"}
                client.send_json(dict(type="call.settings", call_mode="turn_based", aec_mode="off"))
                ready = until("session.ready")
                assert ready["call_mode"] == "turn_based" and ready["aec_mode"] == "off"
                client.send_json(dict(type="call.settings", call_mode="full_duplex"))
                ready = until("session.ready")
                assert ready["call_mode"] == "full_duplex"
                assert received.get(timeout=3)["type"] == "session.update"
                assert until("duplex.state")["gen_epoch"] == ready["epoch"] > 3
                for sensitivity, threshold in (("responsive", 0.45), ("patient", 0.72), ("balanced", 0.60)):
                    client.send_json(dict(type="call.config", duplex_sensitivity=sensitivity, turn_pace="fast"))
                    # The engine can acknowledge session.update before the local ready event.
                    events = {}
                    while not {"call.ready", "duplex.state"} <= events.keys():
                        event = client.collect_until(lambda m: True, timeout=4)[0][-1]
                        events[event["type"]] = event
                    ready = events["call.ready"]
                    assert ready["duplex_sensitivity"] == sensitivity and ready["turn_pace"] == "fast"
                    assert not ready["restart_duplex"]
                    assert received.get(timeout=3)["p_speak_threshold"] == threshold
                    assert events["duplex.state"]["state"] == "listening"


@contextmanager
def _native_call(tmp_path):
    svc, cid, _ = _in_process_call(tmp_path)
    try:
        svc.patch_omni_settings({"thinking_default": True})
        call = svc.calls.by_id[svc.calls.start(cid, {})["call_id"]]
        with patch("chatd.call_duplex.connect"), patch("chatd.call_duplex.WebSocket"):
            bridge = call.duplex = DuplexBridge(call)
        bridge.ws.closed = False
        call.ws = Mock(closed=False)
        bridge.event(dict(type="session.ready", gen_epoch=1))
        yield call, bridge
    finally:
        svc.close()


def test_duplex_persists_spoken_turns_and_notifies_both_streams(tmp_path):
    with _native_call(tmp_path) as (call, bridge):
        svc, cid, browser = call.svc, call.conversation_id, call.ws
        bridge.update()
        assert json.loads(bridge.ws.send.call_args.args[1])["thinking"] is True
        bridge.event(dict(type="duplex.state", state="speaking", gen_epoch=1))
        bridge.event(dict(type="duplex.text.delta", delta="Near"))
        bridge.event(dict(type="duplex.unit_done", unit_seq=1))
        bridge.event(dict(type="duplex.state", state="speaking"))
        bridge.event(dict(type="duplex.text.delta", text="by."))
        bridge.event(dict(type="duplex.text.delta", delta="Ready?"))
        assert not svc._messages(cid)
        bridge.event(dict(type="duplex.state", state="listening"))
        bridge.event(dict(type="duplex.unit_done", state="listening"))
        bridge.event(dict(type="duplex.state", state="speaking"))
        bridge.event(dict(type="duplex.text.delta", delta="Second."))
        bridge.event(dict(type="duplex.unit_done", state="paused"))
        done = [m.args[0] for m in browser.send_json.call_args_list if m.args[0]["type"] == "turn.done"]
        assert [e["text"] for e in done] == ["Nearby. Ready?", "Second."]
        assert len({e["turn_id"] for e in done}) == 2
        assert call.view()["stats"]["turns_completed"] == 2
        branch, _ = svc._branch(svc.conv(cid), svc._row(cid)["head_id"])
        assert [m["role"] for m in branch] == ["user", "assistant"] * 2
        assert [m["parts"][0]["text"] for m in branch] == ["[Voice turn]", "Nearby. Ready?", "[Voice turn]", "Second."]
        assert [m["id"] for m in branch[1::2]] == [e["assistant_message_id"] for e in done]
        events = svc.store.all("SELECT data FROM events WHERE conversation_id=? "
                               "AND type='message.created' ORDER BY seq", (cid,))
        assert [json.loads(e["data"])["message"]["id"] for e in events] == [m["id"] for m in branch]


def test_duplex_keeps_tool_steps_in_order_across_idle_units_and_new_generation(tmp_path):
    with _native_call(tmp_path) as (call, bridge):
        events = []
        call._send_json = events.append
        bridge.update()
        bridge.event(dict(type="duplex.text.delta", delta="First.", gen_epoch=1))
        bridge.event(dict(type="duplex.state", state="tool_call", gen_epoch=1))
        bridge._tool(dict(name="get_client_location", call_id="area"), bridge.cancel)
        bridge.event(dict(type="duplex.unit_done", state="listening", gen_epoch=1))
        assert not call.view()["turns"]
        bridge.event(dict(type="duplex.text.delta", delta="Result.", gen_epoch=1))
        bridge.event(dict(type="duplex.text.delta", delta="New.", gen_epoch=2))
        assert events[-1]["gen_epoch"] == 1
        bridge.event(dict(type="duplex.state", state="listening", gen_epoch=2))
        first, second = [e for e in events if e["type"] == "turn.done"]
        assert (first["text"], second["text"]) == ("First. Result.", "New.")
        assert first["tool_calls"][0]["call_id"] == "area" and not second["tool_calls"]
        parts = call.svc._messages(call.conversation_id)[first["assistant_message_id"]]["parts"]
        assert [(p["type"], p["step"]) for p in parts] == [("text", 1), ("tool_call", 1), ("text", 2)]
        assert call.view()["stats"]["tool_calls_total"] == 1


def test_duplex_thinking_tracks_generation_without_becoming_speech(tmp_path):
    with _native_call(tmp_path) as (call, bridge):
        events = []
        call._send_json = events.append
        kind = "duplex.thinking.delta"
        bridge.event(dict(type=kind, delta="Checking", gen_epoch=1))
        assert events == [dict(type=kind, delta="Checking", gen_epoch=0)]
        assert call.state == "listening"
        bridge.event(dict(type="duplex.text.delta", delta="First.", gen_epoch=1))
        bridge.event(dict(type=kind, text="Next thought", gen_epoch=2))
        assert events[-1] == dict(type=kind, text="Next thought", gen_epoch=1)
        bridge.event(dict(type=kind, delta="stale", gen_epoch=1))
        bridge.event(dict(type=kind, delta=42, gen_epoch=2))
        bridge.event(dict(type="duplex.text.delta", delta="Second.", gen_epoch=2))
        bridge.event(dict(type="duplex.state", state="listening", gen_epoch=2))
        done = [e for e in events if e["type"] == "turn.done"]
        assert [(e["text"], e["reasoning"]) for e in done] == [("First.", ""), ("Second.", "")]
        call.cancel_turn()
        bridge.event(dict(type=kind, delta="interrupted", gen_epoch=2))
        assert len([e for e in events if e["type"] == kind]) == 2


def test_duplex_interrupt_and_hangup_flush_once_without_late_deltas(tmp_path):
    with _native_call(tmp_path) as (call, bridge):
        browser = call.ws
        bridge.event(dict(type="duplex.state", state="speaking", gen_epoch=1))
        bridge.event(dict(type="duplex.text.delta", delta="First", gen_epoch=1))
        call.cancel_turn()
        bridge.event(dict(type="duplex.text.delta", delta="stale", gen_epoch=1))
        bridge.event(dict(type="duplex.state", state="listening", gen_epoch=2))
        bridge.event(dict(type="duplex.text.delta", delta="Last", gen_epoch=2))
        view = call.end()
        bridge.close()
        done = [m.args[0] for m in browser.send_json.call_args_list if m.args[0]["type"] == "turn.done"]
        assert [(e["text"], e["epoch"]) for e in done] == [("First", 0), ("Last", 1)]
        assert view["stats"]["turns_interrupted"] == 2
        assert {t["turn_id"] for t in view["turns"]} == {e["turn_id"] for e in done}


def test_duplex_task_waits_for_listening_then_injects_without_tts(tmp_path):
    with _native_call(tmp_path) as (call, bridge):
        call._tts_available = False
        sent, visual = queue.Queue(), threading.Event()
        bridge.ws.send.side_effect = lambda op, data: sent.put(json.loads(data))
        call._send_json = lambda event: visual.set() if event["type"] == "task.done" else None
        bridge.event(dict(type="duplex.state", state="speaking"))
        job = Job(call, "Search", "Search", call.model, status="done", finished=True,
                  summary="Two places nearby.", elapsed=1)
        call.manager.tasks._publish(job)
        assert visual.wait(2) and sent.empty() and job.task_id in call.progress.pending
        bridge.event(dict(type="duplex.state", state="listening"))
        event = sent.get(timeout=2)
        assert event["type"] == "duplex.text_inject" and "Search is done. Two places nearby." in event["text"]
        assert not call._inflight_turns and call._tts_queue.empty() and call._tts_thread is None
        assert call.epoch == 0


def test_audio_passes_same_object_to_ws_writer():
    bridge = DuplexBridge.__new__(DuplexBridge)
    writer = Mock()
    bridge._upstream_epoch = 1
    bridge._interrupt_seq = None
    bridge.seq = 1
    bridge.ws = SimpleNamespace(closed=False)
    bridge.call = SimpleNamespace(epoch=1, lock=threading.RLock(), duplex=bridge, ended=False,
                                  ws=SimpleNamespace(ws=writer, WRITE_LOCK_TIMEOUT_S=2))
    bridge.audio(AUDIO)
    assert writer.send.call_args.args[0] == 2 and writer.send.call_args.args[1] is AUDIO
    current = writer.send.call_args.kwargs["still_current"]
    assert current()
    bridge.call.epoch = 2
    bridge.begin_interrupt()
    assert not current()
    bridge.audio(AUDIO)
    writer.send.assert_called_once()


def test_overlapping_interrupts_with_independent_epochs(tmp_path):
    svc, cid, _ = _in_process_call(tmp_path)
    try:
        call = svc.calls.by_id[svc.calls.start(cid, {})["call_id"]]
        with patch("chatd.call_duplex.connect"), patch("chatd.call_duplex.WebSocket"):
            bridge = call.duplex = DuplexBridge(call)
        bridge.ws.closed = False
        events = []
        call._send_json = events.append
        call.ws = Mock()
        call.epoch = 7
        bridge.event(dict(type="session.ready", gen_epoch=1))
        for _ in range(2):
            bridge.control(dict(type="duplex.interrupt", reason="barge_in"))
        assert call.epoch == 9
        assert [json.loads(c.args[1])["type"] for c in bridge.ws.send.call_args_list] == [
            "duplex.interrupt", "duplex.interrupt"]
        bridge.audio(AUDIO)
        call.ws.ws.send.assert_not_called()
        for epoch in (2, 3):
            bridge.event(dict(type="duplex.state", state="listening", gen_epoch=epoch))
        bridge.event(dict(type="duplex.unit_done", unit_seq=1, gen_epoch=4))
        bridge.event(dict(type="duplex.state", state="speaking", gen_epoch=3))
        assert bridge._upstream_epoch == 4
        bridge.event(dict(type="duplex.text.delta", delta="OK", gen_epoch=4))
        assert [e["type"] for e in events[-4:]] == [
            "duplex.state", "duplex.state", "duplex.unit_done", "duplex.text.delta"]
        assert all(e["gen_epoch"] == 9 for e in events[-4:])
        for epoch in (1, 2, 3, 4):
            bridge.audio(struct.pack("<BI", 3, epoch) + AUDIO[5:])
        call.ws.ws.send.assert_called_once()
        assert call.ws.ws.send.call_args.args == (2, struct.pack("<BI", 3, 9) + AUDIO[5:])
    finally:
        svc.close()


def test_unsupported_falls_back_without_changing_defaults(tmp_path):
    svc, cid, _ = _in_process_call(tmp_path)
    try:
        assert svc.omni_settings()["call_mode"] == "turn_based"
        svc.patch_omni_settings({"call_mode": "full_duplex", "aec_mode": "auto"})
        view = svc.calls.start(cid, {})
        session = svc.calls.by_id[view["call_id"]]
        events = []
        session._send_json = events.append
        session._update_settings({"call_mode": "full_duplex"})
        assert events[-1]["call_mode"] == "turn_based" and events[-1]["mode_notice"]
        assert view["call_mode"] == "turn_based" and view["mode_notice"]
        assert not session.ended and session.duplex is None
        assert svc.omni_settings()["call_mode"] == "full_duplex"
    finally:
        svc.close()


if __name__ == "__main__":
    run(globals())
