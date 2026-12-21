"""Focused regression tests for the chatd/conductor audit fixes (CPU only)."""

from __future__ import annotations

import email.message
import io
import json
import os
import socket
import struct
import sys
import threading
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest

from chatd import egress, mcp, panes, sandbox, terminals, tools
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
        self.ended = []

    def ensure(self, cid):
        pass

    def open_exec(self, cid, cmd, **kwargs):
        a, b = socket.socketpair()
        self.peer = b
        return "exec1", a, b""

    def box(self, cid):
        return self.box_obj

    def end_exec(self, exec_id):
        self.ended.append(exec_id)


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
        if seen and sandboxes.ended:
            break
        time.sleep(0.01)
    assert "exec1" in sandboxes.ended
    assert seen == [None], seen
    closer()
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


def test_quote_aware_shell_splitter_and_process_substitution():
    curl = 'curl "https://api.example.com/search?q=foo&limit=10"'
    sed = "sed 's/foo/bar&baz/' a.txt"
    cat_fd = "cat <&3"
    append_all = "echo ok &>>out.log"
    escaped = r"echo a\&b"
    for cmd in (curl, sed, cat_fd, append_all, escaped):
        assert tools._bash_parts(cmd) == [{"command": cmd}], cmd
    assert tools._bash_matches("curl", curl)
    assert tools._bash_matches("sed", sed)
    assert tools._bash_matches("cat", cat_fd)
    assert tools._bash_matches("echo", append_all)
    assert tools._bash_matches("echo", escaped)

    # Single quote closes before backslash: trailing `; rm -rf /` is a separate command.
    sneaky = r"echo 'a\'; rm -rf /"
    assert [p["command"] for p in tools._bash_parts(sneaky)] == [r"echo 'a\'", "rm -rf /"]
    assert tools.risky_rm(sneaky)

    # Process substitution hides commands just like $(...) and backticks.
    bash = tools.BY_NAME["bash"]
    allow_cat = [{"tool": "bash", "match": "cat", "decision": "allow"}]
    for sub in ("cat <(rm -rf /)", "cat >(rm -rf /)"):
        assert tools._bash_parts(sub) is None, sub
        assert not tools._bash_matches("cat", sub), sub
        assert tools.risky_rm(sub), sub
        assert tools.decide(bash, {"command": sub}, allow_cat, [], {}) == "ask", sub


def test_sandbox_admission_releases_lock_during_start_and_allows_cancel(tmp_path):
    # 1. With max_running=2, two sandboxes enter _start() concurrently without serializing.
    sb = sandbox.Sandboxes(str(tmp_path / "parallel"), engine=object(),
                           meminfo_fn=lambda: {"MemAvailable": 100 * sandbox.GiB})
    sb.max_running = 2
    sb.total_gb = 2 * sandbox.LIMIT_BYTES / sandbox.GiB
    sb.wait_s = 0
    sb.available = lambda: True
    sb._changed = lambda b: None
    sb._proxy = lambda b: None
    sb.run = lambda *args, **kwargs: (0, False)
    both_starting = threading.Barrier(2, timeout=2)
    errors = []

    def concurrent_start(cid):
        both_starting.wait()
        return "container-" + cid

    sb._start = concurrent_start

    def run_ensure(cid):
        try:
            sb.ensure(cid)
        except Exception as exc:  # noqa: BLE001
            errors.append((cid, exc))

    t1 = threading.Thread(target=run_ensure, args=("a",))
    t2 = threading.Thread(target=run_ensure, args=("b",))
    t1.start()
    t2.start()
    t1.join(5)
    t2.join(5)
    assert not errors, errors
    assert sb.box("a").state == "running" and sb.box("b").state == "running"

    # 2. With max_running=1, a second caller cancels promptly while the first is in _start(),
    #    and a failing _start() resets state to "error" freeing the slot for a later caller.
    sb2 = sandbox.Sandboxes(str(tmp_path / "cancel"), engine=object(),
                            meminfo_fn=lambda: {"MemAvailable": 100 * sandbox.GiB})
    sb2.max_running = 1
    sb2.total_gb = sandbox.LIMIT_BYTES / sandbox.GiB
    sb2.wait_s = 5.0
    sb2.available = lambda: True
    sb2._changed = lambda b: None
    sb2._proxy = lambda b: None
    sb2.run = lambda *args, **kwargs: (0, False)
    in_start = threading.Event()
    release_start = threading.Event()
    fail_first = [True]

    def slow_start(cid):
        if cid == "a":
            in_start.set()
            release_start.wait(5)
            if fail_first[0]:
                raise RuntimeError("docker start failed")
        return "container-" + cid

    sb2._start = slow_start
    first_err = []

    def start_a():
        try:
            sb2.ensure("a")
        except Exception as exc:  # noqa: BLE001
            first_err.append(exc)

    ta = threading.Thread(target=start_a)
    ta.start()
    assert in_start.wait(2)
    assert sb2.box("a").state == "creating"
    cancel = threading.Event()
    cancel.set()
    t0 = time.monotonic()
    with pytest.raises(sandbox.Unavailable):
        sb2.ensure("b", cancel=cancel)
    assert time.monotonic() - t0 < 1.0
    release_start.set()
    ta.join(5)
    assert len(first_err) == 1
    assert sb2.box("a").state == "error"
    # Slot is now free for b.
    assert sb2.ensure("b") == "container-b"


def _dup_cl_headers():
    msg = email.message.Message()
    msg.add_header("Content-Length", "5")
    msg.add_header("Content-Length", "5")
    return msg


def test_duplicate_content_length_rejected_across_chatd_and_forward(monkeypatch):
    # chatd.http.Handler._body
    handler = object.__new__(Handler)
    handler.headers = _dup_cl_headers()
    handler.rfile = io.BytesIO(b"hello")
    handler.close_connection = False
    with pytest.raises(ApiError) as exc:
        handler._body()
    assert exc.value.status == 400
    assert handler.close_connection

    # tandemapp.chat_forward.forward
    upstream = _ForwardSocket()
    monkeypatch.setattr(chat_forward.socket, "create_connection",
                        lambda *args, **kwargs: upstream)
    fh = _ForwardHandler()
    fh.headers = _dup_cl_headers()
    chat_forward.forward(fh, "POST", [])
    assert upstream.closed
    assert fh.close_connection
    assert fh.status == 400

    # tandemapp.chat_forward.route POST /v1/chat-app/session
    sh = _ForwardHandler()
    sh.path = "/v1/chat-app/session"
    sh._session = lambda *a: None
    sh.headers = _dup_cl_headers()
    sh.rfile = io.BytesIO(b"hello")
    assert chat_forward.route(sh, "POST", None)
    assert sh.close_connection
    assert sh.status == 400

    # chatd.terminals.TerminalsMixin.proxy_port
    ph = types.SimpleNamespace(
        path="/sandbox/ports/8080/", command="POST", close_connection=False,
        headers=_dup_cl_headers())
    with pytest.raises(ApiError) as exc:
        _PortService().proxy_port(ph, "c1", 8080)
    assert exc.value.status == 400
    assert ph.close_connection


def test_websocket_control_frame_and_continuation_frame_caps(monkeypatch):
    # Control frames (close 0x8, ping 0x9, pong 0xA) must be FIN=1 and payload <= 125 bytes.
    for op in (0x8, 0x9, 0xA):
        # Fragmented control frame (FIN=0)
        ws = _ws(bytes([op, 0x00]))
        assert ws.recv() is None and ws.closed
        # Oversized control frame (126 bytes via 16-bit extended length)
        oversized = bytes([0x80 | op, 126]) + struct.pack(">H", 126) + (b"x" * 126)
        ws = _ws(oversized)
        assert ws.recv() is None and ws.closed

    # Valid ping followed by a valid text message still works.
    ping_then_text = b"\x89\x02hi" + b"\x81\x02ok"
    ws = _ws(ping_then_text)
    assert ws.recv() == (1, b"ok")
    assert not ws.closed

    # Zero-byte continuation flood is rejected once frames exceed WS_MAX_FRAMES.
    monkeypatch.setattr(terminals, "WS_MAX_FRAMES", 4)
    flood = b"\x02\x00" + (b"\x00\x00" * 4) + b"\x80\x00"
    ws = _ws(flood)
    assert ws.recv() is None and ws.closed


def test_preview_csp_sandboxes_direct_navigation():
    assert "sandbox allow-scripts allow-forms allow-popups allow-modals" in panes.PREVIEW_CSP
    assert "allow-same-origin" not in panes.PREVIEW_CSP


def test_shell_split_blocks_hash_comment_and_ansi_c_quote_bypasses():
    for cmd in (
        'echo ok # "\nrm -rf /\n# "',
        "echo ok # '\nrm -rf /\n# '",
        r"echo $'\'' && rm -rf / && echo \'",
        r"echo $'\'' && rm -rf / # '",
        "echo $$'\\' && rm -rf / && echo '\\'",
        "echo $\\\n(rm -rf /)",
        "cat <\\\n(rm -rf /)",
        "echo $\\\n'\\'' && rm -rf / && echo \\'",
    ):
        assert not tools._bash_matches("echo", cmd), cmd
        assert not tools._bash_matches("cat", cmd), cmd
        assert tools.risky_rm(cmd) is True, cmd
    # Non-word-start `#` and benign line continuations stay valid
    assert tools._bash_matches("echo", "echo foo#bar")
    assert tools._bash_matches("echo", "echo foo \\\n  bar")


if __name__ == "__main__":
    from scriptmode import run
    run(globals())
