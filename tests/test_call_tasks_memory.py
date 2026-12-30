"""Call delegation and ASR with real worker conversations, SQLite and in-process model streams."""
import base64
import io
import json
import threading
import time
from types import SimpleNamespace
import wave

import pytest

from test_chatd_calls import _call_stream, _in_process_call, _mic_pcm
from chatd.call_tasks import Progress
from chatd.call_wire import encode_mic_audio, encode_video_frame
from chatd.service import ApiError
from chatd.tools import BY_NAME, ToolError

REPORT = ("Status: done\nSummary: Checked the build.\nChanged files:\n- none\n"
          "Checks:\n- none\nExpected:\n- none\nOpen problems:\n- none")


def wait_for(predicate):
    deadline = time.monotonic() + 4
    while not predicate():
        if time.monotonic() > deadline:
            pytest.fail("worker did not reach expected state")
        time.sleep(.01)


@pytest.fixture
def live(tmp_path):
    svc, cid, _ = _in_process_call(tmp_path)
    svc.engine.post_json = lambda *a, **k: (503, None)
    svc.patch_omni_settings(dict(background_model="other-omni", delegation_enabled=True))
    session = svc.calls.by_id[svc.calls.start(cid, {})["call_id"]]
    events = []
    session._send_json = events.append
    try:
        yield svc, session, svc.calls.tasks, events
    finally:
        svc.close()


class Held:
    def __init__(self):
        self.open = threading.Event()
        self.release = threading.Event()

    def events(self):
        self.open.set()
        assert self.release.wait(10)
        yield from _call_stream([REPORT]).events()

    def close(self):
        self.release.set()


def test_delegation_queue_steering_barge_in_and_cancel(live):
    svc, call, tasks, events = live
    requests = []
    first, second = Held(), Held()
    streams = iter([first, second])

    def stream(body, *a, **kw):
        requests.append(json.loads(body))
        return next(streams)

    svc.engine.stream = stream
    tasks.capacity = 1
    started = tasks.delegate(call, "Check build", title="Build")
    tid = started["task_id"]
    assert started == dict(task_id=tid, model="other-omni", title="Build", status="started")
    assert first.open.wait(3)
    wait_for(lambda: call.jobs[tid].worker)
    worker = call.jobs[tid].worker
    assert worker.conv.id != call.conversation_id and worker.conv.parent_id == call.conversation_id
    assert requests[0]["model"] == "other-omni"
    assert svc.settings_of(call.conversation_id)["model"] == "selected-omni"
    assert tasks.delegate(call, "Include benchmarks", tid)["status"] == "steered"
    assert worker.notes[0][1] == "Include benchmarks"
    queued = tasks.delegate(call, "Another request")
    assert queued["status"] == "queued" and queued["task_id"] != tid
    assert len(worker.notes) == 1
    third = tasks.delegate(call, "Cancel before starting")["task_id"]
    assert tasks.cancel(call, third)["status"] == "cancelled"
    call._handle_text(b'{"type":"turn.cancel","origin":"barge_in"}')
    assert worker.active and not worker.cancel.is_set()
    status = tasks.status(call, tid)
    assert status["status"] == "running" and status["elapsed_s"] >= 0
    assert "permission" in status and "summary" in status
    call._handle_text(json.dumps({"type": "task.cancel", "task_id": tid}).encode())
    assert worker.cancel.wait(2)
    assert second.open.wait(3)
    assert tasks.status(call, tid)["status"] == "cancelled"
    assert not second.release.is_set()
    second.release.set()
    wait_for(lambda: not tasks.active)
    assert len(requests) == 2 and "Another request" in str(requests[1]["messages"])
    assert tasks.status(call, queued["task_id"])["status"] == "done"
    wait_for(lambda: any(e["type"] == "task.done" and "Checked the build" in e["task"]["artifact"]
                         for e in events))
    assert not svc.slots.report()["held"]


@pytest.mark.parametrize("keep", [True, False])
def test_call_end_and_worker_lifetime(live, keep):
    svc, call, tasks, _ = live
    stream = Held()
    svc.engine.stream = lambda *a, **kw: stream
    tid = tasks.delegate(call, "Check build")["task_id"]
    assert stream.open.wait(3)
    from chatd.http import Handler
    replies = []
    handler = SimpleNamespace(svc=svc, _body=lambda: {"keep_tasks": True} if keep else {},
                              _json=lambda status, data: replies.append((status, data)))
    Handler.r_end_call(handler, call.conversation_id, call.id)
    assert replies[0][0] == 200 and replies[0][1]["status"] == "ended"
    if keep:
        assert not stream.release.is_set()
        assert tasks.status(call, tid)["status"] == "running"
        stream.release.set()
    wait_for(lambda: not tasks.active)
    assert svc.task_row(tid)["status"] == ("done" if keep else "cancelled")


def test_permission_and_diff_are_on_worker_card(live):
    svc, call, tasks, events = live
    svc.update_settings(call.conversation_id, {"policies": {"write_file": "ask"}, "tools": ["write_file"]})
    requests = []

    def step():
        tc = {"id": "write", "index": 0, "type": "function", "function": {"name": "write_file",
              "arguments": json.dumps({"path": "result.txt", "content": "verified"})}}
        yield "data", {"choices": [{"delta": {"tool_calls": [tc]}, "finish_reason": "tool_calls"}]}
        yield "done", None

    def stream(body, *a, **kw):
        requests.append(json.loads(body))
        if len(requests) == 1:
            return SimpleNamespace(events=step, close=lambda: None)
        return _call_stream([REPORT])

    svc.engine.stream = stream
    tid = tasks.delegate(call, "Write result")["task_id"]
    wait_for(lambda: tasks.status(call, tid)["permission"])
    permission = tasks.status(call, tid)["permission"]
    assert "result.txt" in permission["summary"]
    call.cancel_turn()
    assert tasks.status(call, tid)["permission"]
    tasks.delegate(call, "Check the output", tid)
    call._handle_permission_reply({"id": permission["id"], "decision": "allow"})
    wait_for(lambda: not tasks.active)
    assert "Check the output" in str(requests[1]["messages"])
    wait_for(lambda: any(e["type"] == "task.done" for e in events))
    assert "verified" in next(e["task"]["diff"] for e in events if e["type"] == "task.done")
    assert tasks.status(call, tid)["permission"] is None


def test_compact_tools_and_settings(live):
    svc, call, tasks, _ = live
    assert svc.omni_settings()["progress_mode"] == "important"
    for patch in ({"progress_mode": "always"}, {"delegation_enabled": "true"}):
        with pytest.raises(ApiError):
            svc.patch_omni_settings(patch)
    svc.mcp.tools_for = lambda *a: pytest.fail("foreground attempted MCP discovery")
    names = {t["name"] for t in call.available_tools()}
    expected = {"delegate_task", "get_task_status", "cancel_task", "get_client_location",
                "web_search", "retrieve_memory"}
    assert expected <= names <= expected | {"glob", "grep", "read_file"}
    svc.update_settings(call.conversation_id, {"web_search": {"provider": "off"}})
    assert {t["name"] for t in call.available_tools()} == names - {"web_search"}
    svc.update_settings(call.conversation_id, {"web_search": None, "tools_off": ["web_search"]})
    assert {t["name"] for t in call.available_tools()} == names - {"web_search"}
    svc.update_settings(call.conversation_id, {"tools_off": []})
    svc.set_tool("web_search", {"enabled": False})
    assert {t["name"] for t in call.available_tools()} == names - {"web_search"}
    with pytest.raises(ToolError):
        tasks.cancel(call, "unrelated")
    svc.patch_omni_settings({"progress_mode": "quiet", "delegation_enabled": False})
    assert svc.omni_settings()["progress_mode"] == "quiet"
    svc.mcp.tools_for = lambda *a: []
    other = svc.calls.start(call.conversation_id, {})
    assert "delegate_task" not in {t["name"] for t in other["available_tools"]}


def test_progress_budget_and_speech_suppression():
    p = Progress()
    task = dict(task_id="a", title="Build", finished=False, summary="Ready. More.", step=1,
                status="running")
    for mode in ("quiet", "important"):
        p.update(task, 0, mode)
        assert not p.pending
    p.update(task, 0, "conversational")
    assert p.due(19.99, False) is None
    assert p.due(20, True) is None
    p.playing = True
    assert p.due(21, False) is None
    p.playing = False
    p.last_input = 21
    assert p.due(23.49, False) is None
    assert "step 1" in p.due(23.5, False)
    for step, delay in enumerate((40, 60, 90, 135, 180, 180), 2):
        p.update(dict(task, step=step), 0, "conversational")
        assert p.due(p.last + delay - .01, False) is None
        assert f"step {step}" in p.due(p.last + delay, False)


def test_urgent_progress_waits_only_for_quiet_and_defers_chatter():
    p = Progress()
    task = dict(task_id="a", title="Build", finished=False, summary="Ready. More.", step=1,
                status="running")
    p.update(dict(task, task_id="other"), 0, "conversational")
    p.update(dict(task, permission={"id": "p"}), 20, "important")
    assert p.due(20, True) is None
    p.playing = True
    assert p.due(21, False) is None
    p.playing = False
    p.last_input = 21
    assert p.due(23.49, False) is None
    assert "approval" in p.due(23.5, False)
    done = dict(task, status="done", finished=True)
    p.update(done, 20, "important")
    assert p.due(24, False) == "Build is done. Ready."
    assert p.last == 24 and p.interval == 40
    assert p.due(63.99, False) is None
    assert "step 1" in p.due(64, False)
    p.update(done, 20, "quiet")
    assert p.due(500, False) is None


def test_asr_original_energy_gate_and_marginal_hallucinations(live):
    svc, call, _, _ = live
    requests = []
    phrase = "Thank you."

    def transcribe(path, body, **kwargs):
        requests.append(body)
        return 200, {"choices": [{"message": {"content": phrase}}]}

    svc.engine.post_json = transcribe
    asr = svc.calls.memory._transcribe
    for noise in (bytes(6400), _mic_pcm(2880, 768), _mic_pcm(2, 512) + bytes(16000)):
        assert asr(call, call.model, noise) is None
    assert not requests

    marginal = _mic_pcm(amplitude=512) + bytes(12800)
    for phrase in ("Thank you!", "THANKS for watching.", "de la travail", "Sous-titres",
                   "Amara.org", "MBC.", "x"):
        assert asr(call, call.model, marginal) is None
    phrase = "Thank you for checking."
    assert asr(call, call.model, marginal)
    content = requests[-1]["messages"][0]["content"]
    assert "Do not answer, translate, or guess" in content[0]["text"]
    assert base64.b64decode(content[1]["input_audio"]["data"])[44:] == _mic_pcm(amplitude=5120) + bytes(12800)
    phrase = "Thank you!"
    assert asr(call, call.model, _mic_pcm())


def test_filtered_asr_preserves_video_voice_placeholder(live):
    svc, call, _, events = live
    memory = svc.calls.memory
    memory.idle_delay_s = 0
    requests = []
    svc.engine.post_json = lambda *a, **k: requests.append(True) or (
        200, {"choices": [{"message": {"content": "Thanks for watching!"}}]})
    svc.engine.stream = lambda *a, **k: _call_stream(["OK"])
    call._enqueue_tts = lambda *a: None
    call._handle_binary(encode_video_frame(1, 1, 1, b"frame"))
    call._handle_binary(encode_mic_audio(1, _mic_pcm(amplitude=512) + bytes(12800)))
    call._commit_input({})
    call._turn_thread.join(3)
    wait_for(lambda: memory.thread is None)
    assert len(requests) == 1
    mid = next(e["user_message_id"] for e in events if e["type"] == "turn.start")
    assert svc._messages(call.conversation_id)[mid]["parts"][0]["text"] == "[Video + Voice turn]"
    assert not any(e["type"] == "turn.transcript" for e in events)
    assert not svc.store.all("SELECT * FROM call_memory_events")


def test_transcription_is_async_linked_and_prefix_stable(live):
    svc, call, tasks, events = live
    svc.calls.memory.idle_delay_s = 0
    requests, audio = [], []
    hold = threading.Event()

    def transcribe(path, body, **kwargs):
        audio.append(body)
        hold.wait(3)
        return 200, {"choices": [{"message": {"content": "Review the copper samples"}}]}

    def stream(body, *args, **kwargs):
        requests.append(json.loads(body))
        return _call_stream(["I will review them."])

    svc.engine.post_json = transcribe
    svc.engine.stream = stream
    call._enqueue_tts = lambda *a: None
    call._mic_buf.extend(_mic_pcm(16000))
    call._commit_input({})
    call._turn_thread.join(2)
    assert not call._turn_thread.is_alive()
    wait_for(lambda: audio)
    cid = call.conversation_id
    mid = next(e["user_message_id"] for e in events if e["type"] == "turn.start")
    assert svc._messages(cid)[mid]["parts"][0]["text"] == "[Voice turn]"
    hold.set()
    wait_for(lambda: any(e["type"] == "turn.transcript" for e in events))
    part = svc._messages(cid)[mid]["parts"][0]
    assert part["text"] == "Review the copper samples"
    assert part["transcribed_at"] >= part["speech_ts"] + 1000
    wav = audio[0]["messages"][0]["content"][1]["input_audio"]
    with wave.open(io.BytesIO(base64.b64decode(wav["data"]))) as reader:
        assert (reader.getframerate(), reader.getsampwidth(), reader.getnchannels()) == (16000, 2, 1)
    tool = BY_NAME["retrieve_memory"]
    assert tool.risk == "read" and tool.default == "allow"
    result = tool.executor(SimpleNamespace(svc=svc, cid=cid), {"query": "COPPER", "limit": 1})
    event, = json.loads(result.content)
    assert event["speech_start_ms"] == part["speech_ts"] and event["call_id"] == call.id
    assert event["sources"][0]["message_id"] == mid and "copper" in event["sources"][0]["excerpt"]
    assert event["sources"][1]["role"] == "assistant"
    assert not svc.calls.memory.retrieve("different", "copper")
    assert not svc.calls.memory.retrieve(cid, "missing")
    call._commit_input({"text": "Next question"})
    call._turn_thread.join(2)
    assert requests[0]["messages"][0] == requests[1]["messages"][0]
    assert "call delegate_task to run a background worker" in requests[0]["messages"][0]["content"]
    assert "copper" not in str(requests[1]["messages"][0])
    assert "copper" in str(requests[1]["messages"][1:])
    svc.purge(cid)
    assert not svc.store.all("SELECT * FROM call_memory_events")


def test_asr_waits_through_back_to_back_turns_and_flushes_on_end(live):
    svc, call, _, events = live
    memory = svc.calls.memory
    assert memory.idle_delay_s == 4
    memory.idle_delay_s = .12
    started = threading.Event()
    held = Held()
    call._enqueue_tts = lambda *a: None
    streams = iter([_call_stream(["First"]), held, *(_call_stream(["OK"]) for _ in range(3))])
    svc.engine.stream = lambda *a, **k: next(streams)

    def transcribe(*args, **kwargs):
        started.set()
        return 200, {"choices": [{"message": {"content": "Transcribed"}}]}

    svc.engine.post_json = transcribe
    call._handle_binary(encode_mic_audio(1, _mic_pcm()))
    call._commit_input({})
    call._turn_thread.join(2)
    assert memory.pending and not started.is_set()
    call._handle_binary(encode_mic_audio(2, _mic_pcm()))
    assert not started.wait(.18)  # grace expired while still recording
    call._commit_input({})
    assert held.open.wait(2)
    assert not started.wait(.18)  # live turn, mic buffer already consumed
    memory.idle_delay_s = 60
    held.release.set()
    call._turn_thread.join(2)
    for seq in range(3, 6):
        call._handle_binary(encode_mic_audio(seq, _mic_pcm()))
        call._commit_input({})
        call._turn_thread.join(2)
    assert len(memory.pending) == 5 and not started.is_set()
    call.end()
    assert started.wait(1)
    wait_for(lambda: memory.thread is None)
    transcripts = [e for e in events if e["type"] == "turn.transcript"]
    assert len(transcripts) == len({e["user_message_id"] for e in transcripts}) == 5
    assert all(e["text"] == "Transcribed" for e in transcripts)


def test_asr_queue_evicts_oldest_by_count_and_pcm_size(live, monkeypatch):
    svc, call, _, _ = live
    memory = svc.calls.memory
    memory.idle_delay_s = 60
    pcm = _mic_pcm()
    monkeypatch.setattr("chatd.call_memory.MAX_PENDING_TURNS", 3)
    monkeypatch.setattr("chatd.call_memory.MAX_PENDING_PCM_BYTES", 4 * len(pcm))
    for seq, size in enumerate((1, 1, 1, 1, 3)):
        memory.enqueue(call, SimpleNamespace(id=seq, model=call.model, pcm=pcm * size,
                                             started_ms=0, started_mono=0, commit_received=0))
        if seq == 3:
            assert [job.turn_id for job in memory.pending] == [1, 2, 3]
    assert [job.turn_id for job in memory.pending] == [3, 4]


def test_shutdown_wakes_deferred_asr_without_transcribing(live):
    svc, call, _, _ = live
    memory = svc.calls.memory
    memory.idle_delay_s = 60
    requests = []
    svc.engine.post_json = lambda *a, **k: requests.append(True)
    svc.engine.stream = lambda *a, **k: _call_stream(["First"])
    call._enqueue_tts = lambda *a: None
    call._handle_binary(encode_mic_audio(1, _mic_pcm()))
    call._commit_input({})
    call._turn_thread.join(2)
    worker = memory.thread
    assert worker and memory.pending
    svc.shutdown()
    worker.join(1)
    assert not worker.is_alive() and not memory.pending and not requests


def test_speech_interrupts_asr_socket_then_retries_after_idle(live):
    import http.client
    import socket

    svc, call, _, events = live
    memory = svc.calls.memory
    memory.idle_delay_s = .05
    call._enqueue_tts = lambda *a: None
    svc.engine.stream = lambda *a, **k: _call_stream(["First"])
    # Exercise the actual JSON client while it waits for response headers.
    del svc.engine.post_json
    client, server = socket.socketpair()
    server.settimeout(2)
    conn = http.client.HTTPConnection(svc.engine.host)
    conn.connect = lambda: setattr(conn, "sock", client)
    svc.engine._conn = lambda timeout: conn
    with server, client:
        call._handle_binary(encode_mic_audio(1, _mic_pcm()))
        call._commit_input({})
        call._turn_thread.join(2)
        assert server.recv(65536).startswith(b"POST /chat-engine/v1/chat/completions")
        svc.engine.post_json = lambda *a, **kw: (200, {"choices": [{"message": {"content": "Idle"}}]})
        call._handle_binary(encode_mic_audio(2, _mic_pcm()))
        while server.recv(65536):
            pass
        assert memory.pending
        call._handle_media_clear({"audio": True})
        wait_for(lambda: memory.thread is None)
        assert [e["text"] for e in events if e["type"] == "turn.transcript"] == ["Idle"]


def test_foreground_returns_while_worker_is_busy(live):
    svc, call, tasks, events = live
    worker = Held()
    foreground = []

    def delegate():
        tc = {"id": "request", "index": 0, "type": "function", "function": {
            "name": "delegate_task", "arguments": '{"message":"Review results"}'}}
        yield "data", {"choices": [{"delta": {"tool_calls": [tc]}, "finish_reason": "tool_calls"}]}
        yield "done", None

    def stream(body, *args, **kwargs):
        request = json.loads(body)
        if request["model"] == "other-omni":
            return worker
        foreground.append(request)
        if len(foreground) == 1:
            return SimpleNamespace(events=delegate, close=lambda: None)
        return _call_stream(["Started."])

    svc.engine.stream = stream
    call._enqueue_tts = lambda *a: None
    for message in ("Review results", "Another question"):
        call._commit_input({"text": message})
        call._turn_thread.join(2)
        assert not call._turn_thread.is_alive()
    assert worker.open.wait(2) and not worker.release.is_set()
    result = json.loads(foreground[1]["messages"][-1]["content"])
    assert result["status"] == "started" and result["task_id"] in tasks.active
    assert len([e for e in events if e["type"] == "turn.done"]) == 2
    assert foreground[0]["messages"][0] == foreground[2]["messages"][0]


def test_cancel_during_snapshot_never_opens_model(live):
    svc, call, tasks, _ = live
    started, release = threading.Event(), threading.Event()
    opened = []

    def take(*args):
        started.set()
        release.wait(3)

    svc.snaps.take = take
    svc.engine.stream = lambda *a, **kw: opened.append(True)
    tid = tasks.delegate(call, "Check build")["task_id"]
    assert started.wait(2)
    tasks.cancel(call, tid)
    release.set()
    wait_for(lambda: not tasks.active)
    assert svc.task_row(tid)["status"] == "cancelled" and not opened


def test_proactive_summary_uses_call_speech_without_chat_turn(live):
    from test_chatd_calls import _make_streaming_wav

    svc, call, tasks, events = live
    spoken = []
    call.ws = SimpleNamespace(closed=False, send_tts_audio=lambda *a: True, close=lambda **kw: None)

    def speech(body, **kw):
        spoken.append(body["input"])
        return SimpleNamespace(content_type="audio/wav", close=lambda: None,
                               iter_chunks=lambda _: iter([_make_streaming_wav(bytes(960))]))

    svc.engine.speech = speech
    svc.engine.stream = lambda *a, **k: _call_stream([REPORT])
    call._handle_text(b'{"type":"call.playback","active":true}')
    tasks.delegate(call, "Check build", title="Build")
    wait_for(lambda: not tasks.active)
    wait_for(lambda: not call.progress.outbox)
    assert not spoken
    call._handle_text(b'{"type":"call.playback","active":false}')
    wait_for(lambda: any(e["type"] == "tts.end" for e in events))
    assert spoken == ["Build is done. Checked the build."]
    assert not svc.store.all("SELECT * FROM call_turns")


def test_memory_windows_recency_and_unavailable_asr(live):
    svc, call, _, events = live
    svc.calls.memory.idle_delay_s = 0
    call._enqueue_tts = lambda *a: None
    svc.engine.stream = lambda *a, **k: _call_stream(["Confirmed"])
    cid = call.conversation_id

    def speak():
        call._mic_buf.extend(_mic_pcm(8000))
        call._commit_input({})
        call._turn_thread.join(2)
        wait_for(lambda: not svc.calls.memory.thread)

    speak()  # ASR returned 503
    assert not svc.calls.memory.retrieve(cid, "Confirmed")
    assert svc.store.one("SELECT parts FROM messages WHERE role='user'")[0].count("[Voice turn]") == 1
    for phrase in ("Copper and brass", "Aluminum", "Silver", "Copper"):
        svc.engine.post_json = lambda *a, **kw: (200, {"choices": [{"message": {"content": phrase}}]})
        speak()
    recent, older = svc.calls.memory.retrieve(cid, "copper")
    assert len(recent["sources"]) == 2 and len(older["sources"]) == 6
    assert "brass" in svc.calls.memory.retrieve(cid, "copper brass", 1)[0]["summary"]
    assert len([e for e in events if e["type"] == "turn.transcript"]) == 4
