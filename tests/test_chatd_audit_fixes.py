"""Focused regression tests for the chatd/conductor audit fixes (CPU only)."""

from __future__ import annotations

import io
import json
import os
import socket
import struct
import threading
import time
import types

import pytest

from chatd import egress, mcp, sandbox, terminals, tools
from chatd.http import Handler
from chatd.service import ApiError
from chatd.snapshots import Snapshots
from chatd.workspace import PathError, Workspace
from tandemapp import chat_forward
from tandemapp.conductor import transcripts


def test_snapshot_ids_and_object_hashes_cannot_escape(tmp_path):
    snaps = Snapshots(str(tmp_path / "snapshots"))
    for run in ("../../outside", "/tmp/outside", ".."):
        assert snaps.load("c1", run, "before") is None
        assert not snaps.has("c1", run, "before")
    for cid in ("../c1", "/tmp/c1"):
        assert snaps.load(cid, "r1", "before") is None
    for h in ("../../outside", "/tmp/outside", "a" * 39, "g" * 40):
        with pytest.raises(PathError):
            snaps._obj("c1", h)
    assert snaps._obj("c1", "a" * 40).startswith(str(tmp_path / "snapshots") + os.sep)

    # A hostile manifest value is treated as an unreadable object, never opened outside root.
    manifest = tmp_path / "snapshots" / "c1" / "runs" / "r1"
    manifest.mkdir(parents=True)
    for which, value in (("before", "../../outside"), ("after", "a" * 40)):
        (manifest / f"{which}.json").write_text(json.dumps({"x": value}))
    outside = tmp_path / "outside"
    outside.write_text("SECRET")
    result = snaps.diff("c1", "r1")
    assert "SECRET" not in json.dumps(result)


def test_transcript_session_head_is_sanitized():
    assert transcripts.dir_name("c:ses_ab12") == "c-ses_ab12"
    for key in ("../../evil:foo", "/tmp/evil:foo", "c:../../evil"):
        name = transcripts.dir_name(key)
        assert "/" not in name and "\\" not in name
        assert name not in (".", "..")


def test_single_ampersand_is_checked_but_redirection_is_not_a_separator():
    command = "echo ok & rm -rf /"
    assert [p["command"] for p in tools._bash_parts(command)] == ["echo ok", "rm -rf /"]
    assert tools.risky_rm(command)
    bash = tools.BY_NAME["bash"]
    allow_echo = [{"tool": "bash", "match": "echo", "decision": "allow"}]
    deny_rm = [{"tool": "bash", "match": "rm", "decision": "deny"}]
    assert tools.decide(bash, {"command": command}, allow_echo, [], {}) == "ask"
    assert tools.decide(bash, {"command": command}, allow_echo, deny_rm, {}) == "deny"
    assert tools._bash_parts("ls > a.txt 2>&1") == [{"command": "ls > a.txt 2>&1"}]
    assert tools._bash_parts("echo ok &>file") == [{"command": "echo ok &>file"}]


def test_edit_file_reads_only_its_bounded_window(tmp_path):
    ws = Workspace(str(tmp_path))
    ws.write("big.txt", b"x" * (tools.READ_WINDOW + 1))
    ctx = types.SimpleNamespace(ws=ws, changed=lambda path: None)
    with pytest.raises(tools.ToolError, match="too large"):
        tools._edit(ctx, {"path": "big.txt", "old": "x", "new": "y"})
    assert ws.stat("big.txt").st_size == tools.READ_WINDOW + 1


class _ForwardSocket:
    def __init__(self):
        self.closed = False

    def setsockopt(self, *args):
        pass

    def settimeout(self, value):
        pass

    def close(self):
        self.closed = True


class _ForwardHandler:
    def __init__(self):
        self.headers = {"Transfer-Encoding": "chunked"}
        self.path = "/v1/chat-app/conversations"
        self.close_connection = False
        self.wfile = io.BytesIO()
        self.status = None

    def send_response(self, status, *args):
        self.status = status

    def send_header(self, *args):
        pass

    def end_headers(self):
        pass


def test_chunked_forward_rejection_closes_the_client_connection(monkeypatch):
    upstream = _ForwardSocket()
    monkeypatch.setattr(chat_forward.socket, "create_connection",
                        lambda *args, **kwargs: upstream)
    handler = _ForwardHandler()
    chat_forward.forward(handler, "POST", [])
    assert upstream.closed
    assert handler.close_connection
    assert handler.status == 411


def test_forward_rejects_negative_content_length(monkeypatch):
    upstream = _ForwardSocket()
    monkeypatch.setattr(chat_forward.socket, "create_connection",
                        lambda *args, **kwargs: upstream)
    handler = _ForwardHandler()
    handler.headers = {"Content-Length": "-1"}
    chat_forward.forward(handler, "POST", [])
    assert upstream.closed
    assert handler.close_connection
    assert handler.status == 400


def _http_handler(length):
    handler = object.__new__(Handler)
    handler.headers = {"Content-Length": length}
    handler.rfile = io.BytesIO(b"")
    handler.close_connection = False
    return handler


def test_chatd_rejects_negative_and_non_digit_content_lengths():
    for value in ("-1", "+5", " 5", "1_0", "٥"):
        handler = _http_handler(value)
        with pytest.raises(ApiError) as exc:
            handler._body()
        assert exc.value.status == 400
        assert handler.close_connection
    handler = _http_handler("0")
    assert handler._body() == {}
    assert not handler.close_connection


def test_plugin_allow_connects_to_the_single_checked_resolution(monkeypatch):
    infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
    resolutions = []
    connected = []
    monkeypatch.setattr(egress, "resolve", lambda *args, **kwargs: resolutions.append(args) or infos)
    sentinel = object()

    def resolved(host, port, got, timeout):
        connected.append((host, port, got, timeout))
        return sentinel

    monkeypatch.setattr(egress, "_connect_resolved", resolved)
    assert egress.Allow(["example.com"]).connect("example.com", 443) is sentinel
    assert len(resolutions) == 1
    assert connected[0][2] is infos


class _DripSocket:
    def __init__(self, clock):
        self.clock = clock
        self.calls = 0
        self.closed = False
        self.timeouts = []

    def sendall(self, data):
        pass

    def shutdown(self, how):
        pass

    def settimeout(self, value):
        self.timeouts.append(value)

    def recv(self, n):
        self.calls += 1
        self.clock[0] += 0.1
        if self.calls > 100:
            raise OSError("stop the old unbounded loop")
        return b"x"

    def close(self):
        self.closed = True


def test_unknown_tcp_peer_drain_has_a_total_deadline(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(egress.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(egress, "UNKNOWN_DRAIN_S", 1.0)
    monkeypatch.setattr(egress, "UNKNOWN_DRAIN_MAX", 1000)
    sock = _DripSocket(clock)
    proxy = egress.TcpProxy("127.0.0.1", 0, lambda peer: None)
    proxy._serve(sock, "192.0.2.1")
    assert sock.closed
    assert sock.calls <= 20


class _McpBox:
    def __init__(self):
        self.lock = threading.Lock()
        self.busy = 0


class _McpSandboxes:
    def __init__(self):
        self.box_obj = _McpBox()
        self.peer = None

    def ensure(self, cid):
        pass

    def open_exec(self, cid, cmd, **kwargs):
        a, b = socket.socketpair()
        self.peer = b
        return "exec1", a, b""

    def box(self, cid):
        return self.box_obj

    def end_exec(self, exec_id):
        pass


def _frame(payload):
    return struct.pack(">BxxxI", 1, len(payload)) + payload


def test_mcp_pending_line_has_a_bound_across_frames(monkeypatch):
    monkeypatch.setattr(mcp, "MAX_BODY", 8)
    sandboxes = _McpSandboxes()
    seen = []
    pipe = mcp.exec_pipe(sandboxes, "c1", "server", [], {})
    write, start, closer = pipe(seen.append)
    start()
    sandboxes.peer.sendall(_frame(b"1234") + _frame(b"5678") + _frame(b"9\n"))
    sandboxes.peer.close()
    for _ in range(100):
        if seen:
            break
        time.sleep(0.01)
    closer()
    assert seen == [None], seen
    assert sandboxes.box_obj.busy == 0


def _ws(raw):
    handler = types.SimpleNamespace(rfile=io.BytesIO(raw), wfile=io.BytesIO())
    return terminals.WsConn(handler)


def test_websocket_frame_and_fragment_caps(monkeypatch):
    huge = b"\x82\x7f" + struct.pack(">Q", terminals.WS_MAX_FRAME + 1)
    ws = _ws(huge)
    assert ws.recv() is None and ws.closed

    monkeypatch.setattr(terminals, "WS_MAX_MESSAGE", 8)
    fragments = b"\x02\x04abcd" + b"\x80\x05efghi"
    ws = _ws(fragments)
    assert ws.recv() is None and ws.closed

    ws = _ws(b"\x02\x04abcd" + b"\x80\x04efgh")
    assert ws.recv() == (2, b"abcdefgh")


class _PortService(terminals.TerminalsMixin):
    def __init__(self):
        self.sandboxes = types.SimpleNamespace(
            box=lambda cid: types.SimpleNamespace(state="running"))

    def conv(self, cid):
        pass

    def _api_error(self, status, kind, message):
        return ApiError(status, kind, message)


def test_port_proxy_rejects_conflicting_framing():
    handler = types.SimpleNamespace(
        path="/sandbox/ports/8080/", command="POST", close_connection=False,
        headers={"Content-Length": "4", "Transfer-Encoding": "chunked"})
    with pytest.raises(ApiError) as exc:
        _PortService().proxy_port(handler, "c1", 8080)
    assert exc.value.status == 400
    assert handler.close_connection


def test_sandbox_admission_and_start_are_serialized(tmp_path, monkeypatch):
    sb = sandbox.Sandboxes(str(tmp_path), engine=object(),
                           meminfo_fn=lambda: {"MemAvailable": 100 * sandbox.GiB})
    sb.max_running = 1
    sb.total_gb = sandbox.LIMIT_BYTES / sandbox.GiB
    sb.wait_s = 0
    sb.available = lambda: True
    sb._changed = lambda b: None
    sb._proxy = lambda b: None
    sb.run = lambda *args, **kwargs: (0, False)
    started = []
    start_gate = threading.Barrier(3)

    def start(cid):
        started.append(cid)
        sb.box(cid).busy = 1       # no idle victim for the other admission
        time.sleep(0.2)
        return "container-" + cid

    sb._start = start
    results = []

    def worker(cid):
        start_gate.wait()
        try:
            results.append(("ok", sb.ensure(cid)))
        except Exception as exc:       # the loser gets the normal admission error
            results.append(("error", type(exc)))

    threads = [threading.Thread(target=worker, args=(cid,)) for cid in ("a", "b")]
    for thread in threads:
        thread.start()
    start_gate.wait()
    for thread in threads:
        thread.join(5)
    assert not any(thread.is_alive() for thread in threads)
    assert len(started) == 1, (started, results)
    assert sorted(kind for kind, _ in results) == ["error", "ok"]
