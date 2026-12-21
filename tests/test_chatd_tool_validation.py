"""Schema-driven built-in tool argument validation (P0.3), tandem-core package hygiene (P0.2),
and prefix-cache-safe compaction-boundary reasoning retention (P1.1).

Run: PYTHONPATH=.:tests python -m pytest -q tests/test_chatd_tool_validation.py
"""

from __future__ import annotations

import json
import os
import tempfile

import pytest

from chatd_util import Chat
from test_chatd_agent import calls, parts_of, requests

from chatd import render, tools as T
from chatd.workspace import Workspace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------------- P0.3: validate_args
def test_validate_args_rejects_malformed_file_eq_path_and_missing_required():
    """Live bug repro: write_file({"file=path": "/workspace/mesh.js", "content": "..."}) must be
    rejected before execution with exact missing + unexpected key names, never resolving empty
    path to `/workspace: is a directory`."""
    wf = T.BY_NAME["write_file"]
    with pytest.raises(T.ToolError) as exc_info:
        T.validate_args(wf, {"file=path": "/workspace/mesh.js", "content": "export const x = 1;"})
    msg = str(exc_info.value)
    assert "write_file" in msg
    assert "missing required parameter(s): path" in msg
    assert "unexpected parameter(s): file=path" in msg
    assert "expected: path, content" in msg
    assert "is a directory" not in msg


def test_validate_args_write_edit_read_bash_and_other_builtins():
    # write_file: empty content is valid; empty/missing path or wrong type is rejected
    wf = T.BY_NAME["write_file"]
    T.validate_args(wf, {"path": "empty.txt", "content": ""})
    for bad, needle in [
        ({"content": "hi"}, "missing required parameter(s): path"),
        ({"path": "a.txt"}, "missing required parameter(s): content"),
        ({"path": "   ", "content": "hi"}, "parameter 'path' must not be empty"),
        ({"path": "a.txt", "content": 42}, "parameter 'content' must be a string"),
        ({"path": "a.txt", "content": "hi", "append": True}, "unexpected parameter(s): append"),
    ]:
        with pytest.raises(T.ToolError) as ei:
            T.validate_args(wf, bad)
        assert needle in str(ei.value), (bad, str(ei.value))

    # edit_file: empty `new` and whitespace-only `old` are valid; empty `old`, wrong types, or
    # explicit null on non-nullable optional parameters fail
    ef = T.BY_NAME["edit_file"]
    T.validate_args(ef, {"path": "a.js", "old": "  ", "new": ""})
    T.validate_args(ef, {"path": "a.js", "old": "x", "new": "y", "replace_all": True})
    for bad, needle in [
        ({"path": "a.js", "old": "", "new": "y"}, "parameter 'old' must not be empty"),
        ({"path": "a.js", "old": "x", "new": "y", "replace_all": "true"}, "must be a boolean"),
        ({"path": "a.js", "old": "x", "new": "y", "replace_all": None},
         "parameter 'replace_all' must be a boolean, got null"),
        ({"file": "a.js", "old": "x", "new": "y"}, "unexpected parameter(s): file"),
    ]:
        with pytest.raises(T.ToolError) as ei:
            T.validate_args(ef, bad)
        assert needle in str(ei.value), (bad, str(ei.value))

    # read_file: optional explicit nulls, bool-as-int, and string-as-int are rejected
    rf = T.BY_NAME["read_file"]
    T.validate_args(rf, {"path": "a.js"})
    T.validate_args(rf, {"path": "a.js", "offset": 1, "limit": 50})
    for bad, needle in [
        ({}, "missing required parameter(s): path"),
        ({"path": ""}, "parameter 'path' must not be empty"),
        ({"path": "a.js", "offset": None}, "parameter 'offset' must be an integer, got null"),
        ({"path": "a.js", "limit": None}, "parameter 'limit' must be an integer, got null"),
        ({"path": "a.js", "column": None}, "parameter 'column' must be an integer, got null"),
        ({"path": "a.js", "limit": True}, "parameter 'limit' must be an integer, got bool"),
        ({"path": "a.js", "offset": "10"}, "parameter 'offset' must be an integer, got str"),
        ({"path": "a.js", "encoding": "utf-8"}, "unexpected parameter(s): encoding"),
    ]:
        with pytest.raises(T.ToolError) as ei:
            T.validate_args(rf, bad)
        assert needle in str(ei.value), (bad, str(ei.value))

    # bash
    bf = T.BY_NAME["bash"]
    T.validate_args(bf, {"command": "echo hi"})
    T.validate_args(bf, {"command": "echo hi", "timeout_s": 30, "background": False})
    for bad, needle in [
        ({"cmd": "ls"}, "unexpected parameter(s): cmd"),
        ({"command": "   "}, "parameter 'command' must not be empty"),
        ({"command": "ls", "timeout_s": None}, "parameter 'timeout_s' must be an integer, got null"),
        ({"command": "ls", "background": None},
         "parameter 'background' must be a boolean, got null"),
        ({"command": "ls", "timeout_s": "30"}, "parameter 'timeout_s' must be an integer"),
        ({"command": "ls", "background": "true"}, "parameter 'background' must be a boolean"),
    ]:
        with pytest.raises(T.ToolError) as ei:
            T.validate_args(bf, bad)
        assert needle in str(ei.value), (bad, str(ei.value))

    # glob, grep, web_search, web_fetch, library_search, library_read, inspect_image
    T.validate_args(T.BY_NAME["glob"], {"pattern": "*.js"})
    T.validate_args(T.BY_NAME["grep"], {"pattern": "  "})
    T.validate_args(T.BY_NAME["render_page"], {})
    T.validate_args(T.BY_NAME["present"], {"kind": "diff"})
    T.validate_args(T.BY_NAME["todo_write"], {"items": []})
    T.validate_args(T.BY_NAME["todo_write"], {
        "items": [{"text": "step 1", "state": "pending", "id": "t1"}]})
    # `task` lets check_brief handle empty strings while still catching missing/unexpected/types
    T.validate_args(T.BY_NAME["task"], {"title": "", "brief": "", "expect": ""})

    with pytest.raises(T.ToolError) as ei:
        T.validate_args(T.BY_NAME["render_page"], {"port": "8080"})
    assert "must be an integer" in str(ei.value)

    with pytest.raises(T.ToolError) as ei:
        T.validate_args(T.BY_NAME["present"], {"kind": "browser"})
    assert "must be one of" in str(ei.value)

    # P1 #5: present kind-specific path/port rules and optional null rejection
    pr = T.BY_NAME["present"]
    for good in [
        {"kind": "preview", "port": 7777},
        {"kind": "preview", "path": "index.html"},
        {"kind": "editor", "path": "app.js"},
        {"kind": "markdown", "path": "README.md"},
        {"kind": "image", "path": "shot.png"},
        {"kind": "video", "path": "clip.mp4"},
        {"kind": "audio", "path": "sound.mp3"},
        {"kind": "pdf", "path": "doc.pdf"},
        {"kind": "files"},
        {"kind": "files", "path": "src"},
        {"kind": "diff"},
        {"kind": "terminal"},
    ]:
        T.validate_args(pr, good)
    for bad, needle in [
        ({"kind": "editor", "port": 7777}, "parameter 'path' is required"),
        ({"kind": "editor", "port": 7777}, "only valid for kind='preview'"),
        ({"kind": "editor"}, "parameter 'path' is required"),
        ({"kind": "editor", "path": "   "}, "parameter 'path' is required"),
        ({"kind": "markdown", "port": 8000}, "parameter 'path' is required"),
        ({"kind": "image", "path": "a.png", "port": 8000}, "only valid for kind='preview'"),
        ({"kind": "video", "port": 3000}, "only valid for kind='preview'"),
        ({"kind": "audio", "port": 3000}, "only valid for kind='preview'"),
        ({"kind": "pdf", "port": 3000}, "only valid for kind='preview'"),
        ({"kind": "files", "port": 3000}, "only valid for kind='preview'"),
        ({"kind": "diff", "port": 3000}, "only valid for kind='preview'"),
        ({"kind": "terminal", "port": 3000}, "only valid for kind='preview'"),
        ({"kind": "preview"}, "requires either 'path' or 'port'"),
        ({"kind": "preview", "path": "   "}, "requires either 'path' or 'port'"),
        ({"kind": "preview", "port": 0}, "must be a positive integer"),
        ({"kind": "preview", "port": None}, "parameter 'port' must be an integer, got null"),
        ({"kind": "editor", "path": "a.js", "title": None},
         "parameter 'title' must be a string, got null"),
    ]:
        with pytest.raises(T.ToolError) as ei:
            T.validate_args(pr, bad)
        assert needle in str(ei.value), (bad, str(ei.value))

    # Nullable schema types still allow null when explicitly permitted
    nullable_tool = T.Tool(
        "nullable_demo", "desc",
        {"type": "object", "properties": {"opt": {"type": ["string", "null"]}},
         "required": [], "additionalProperties": False},
        source={"kind": "builtin"})
    T.validate_args(nullable_tool, {"opt": None})
    T.validate_args(nullable_tool, {"opt": "ok"})
    with pytest.raises(T.ToolError) as ei:
        T.validate_args(nullable_tool, {"opt": 123})
    assert "must be a string or null, got int" in str(ei.value)

    with pytest.raises(T.ToolError) as ei:
        T.validate_args(T.BY_NAME["todo_write"], {"items": [{"text": "a", "state": "bad"}]})
    assert "items[0].state" in str(ei.value)

    with pytest.raises(T.ToolError) as ei:
        T.validate_args(T.BY_NAME["todo_write"],
                        {"items": [{"text": "a", "state": "pending", "id": None}]})
    assert "items[0].id" in str(ei.value) and "got null" in str(ei.value)

    with pytest.raises(T.ToolError) as ei:
        T.validate_args(T.BY_NAME["task"], {"brief": "Goal: x", "extra": 1})
    assert "missing required parameter(s): title, expect" in str(ei.value)
    assert "unexpected parameter(s): extra" in str(ei.value)

    # Non-builtin tools (e.g. MCP) are not rejected by the built-in validator
    mcp = T.Tool("mcp__srv__do", "desc",
                 {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"],
                  "additionalProperties": False},
                 source={"kind": "mcp", "server": "srv"})
    T.validate_args(mcp, {"extra": 1})


def test_direct_file_executors_reject_empty_path():
    ws = Workspace(tempfile.mkdtemp())
    ws.ensure()

    class Ctx:
        def __init__(self):
            self.ws = ws

        def changed(self, _path):
            pass

    for fn, args, needle in [
        (T._read, {"path": ""}, "path is required"),
        (T._write, {"path": "", "content": "hi"}, "path is required"),
        (T._edit, {"path": "   ", "old": "a", "new": "b"}, "path is required"),
        (T._present, {"kind": "editor"}, "path is required"),
        (T._present, {"kind": "editor", "port": 7777}, "port is only valid"),
        (T._present, {"kind": "preview"}, "path or port is required"),
    ]:
        with pytest.raises(T.ToolError) as ei:
            fn(Ctx(), args)
        assert needle in str(ei.value)


def test_agent_loop_rejects_malformed_args_before_execution_and_recovers():
    """End-to-end chatd agent loop: malformed write_file({'file=path': ...}) fails with a clear
    validation error (never hitting the workspace), and the model succeeds on the next step."""
    c = Chat()
    try:
        cid = c.new()
        step = [0]

        def script(body, _headers):
            if body.get("stream") is not True:
                return None
            step[0] += 1
            if step[0] == 1:
                return {"calls": [
                    {"name": "write_file",
                     "arguments": {"file=path": "/workspace/mesh.js", "content": "const x = 1;"}},
                ]}
            if step[0] == 2:
                tool_msg = next(m for m in reversed(body["messages"]) if m["role"] == "tool")
                assert "missing required parameter(s): path" in tool_msg["content"]
                assert "unexpected parameter(s): file=path" in tool_msg["content"]
                assert "is a directory" not in tool_msg["content"]
                return {"calls": [
                    {"name": "write_file",
                     "arguments": {"path": "/workspace/mesh.js", "content": "const x = 1;"}},
                ]}
            return {"content": "Fixed and wrote mesh.js."}

        c.fake.script = script
        c.send(cid, "write mesh.js")
        s = c.wait_idle(cid, 20)
        tcalls = [p for p in parts_of(s) if p["type"] == "tool_call"]
        assert len(tcalls) == 2
        assert tcalls[0]["status"] == "failed"
        assert "missing required parameter(s): path" in tcalls[0]["output"]["content"]
        assert "unexpected parameter(s): file=path" in tcalls[0]["output"]["content"]
        assert tcalls[1]["status"] == "done"
        assert c.svc.workspace(cid).read("mesh.js") == b"const x = 1;"
    finally:
        c.close()


def test_repeated_identical_invalid_calls_still_hit_three_in_a_row_guard():
    c = Chat()
    try:
        cid = c.new()
        c.send(cid, calls(("write_file", {"file=path": "a.js", "content": "x"}))
               + " FAKE_CALLS_ALWAYS")
        s = c.wait_idle(cid, 20)
        tcalls = [p for p in parts_of(s) if p["type"] == "tool_call"]
        assert len(tcalls) == 3
        assert "missing required parameter(s): path" in tcalls[0]["output"]["content"]
        assert "three times" in tcalls[2]["output"]["content"]
    finally:
        c.close()


def test_agent_loop_rejects_present_editor_port_and_optional_null():
    c = Chat()
    try:
        cid = c.new()
        c.svc.workspace(cid).write("app.js", b"export const ok = true;\n")
        step = [0]

        def script(body, _headers):
            if body.get("stream") is not True:
                return None
            step[0] += 1
            if step[0] == 1:
                return {"calls": [
                    {"name": "present", "arguments": {"kind": "editor", "port": 7777}},
                    {"name": "read_file", "arguments": {"path": "app.js", "offset": None}},
                ]}
            if step[0] == 2:
                return {"calls": [
                    {"name": "present", "arguments": {"kind": "editor", "path": "app.js"}},
                    {"name": "read_file", "arguments": {"path": "app.js"}},
                ]}
            return {"content": "Opened app.js."}

        c.fake.script = script
        c.send(cid, "open app.js")
        s = c.wait_idle(cid, 20)
        tcalls = [p for p in parts_of(s) if p["type"] == "tool_call"]
        assert len(tcalls) == 4
        assert tcalls[0]["status"] == "failed"
        assert "parameter 'path' is required" in tcalls[0]["output"]["content"]
        assert "only valid for kind='preview'" in tcalls[0]["output"]["content"]
        assert tcalls[1]["status"] == "failed"
        assert "parameter 'offset' must be an integer, got null" in tcalls[1]["output"]["content"]
        assert tcalls[2]["status"] == "done"
        assert tcalls[3]["status"] == "done"
    finally:
        c.close()


# ---------------------------------------------------------------------- P0.2: package hygiene
def test_tandem_core_and_coding_have_no_bogus_line_limit_or_append_rule():
    with open(os.path.join(ROOT, "packages", "system", "tandem-core", "PACKAGE.md"),
              encoding="utf-8") as f:
        core = f.read()
    assert "200 lines" not in core
    assert "append the rest" not in core
    assert "replaces the whole file" in core
    assert "vertical slice" in core
    # P1 #6: example schema keys must match real built-in tool parameters (`bash`: timeout_s/background)
    assert '"timeout_s": 30, "background": true' in core
    assert '"timeout":' not in core
    assert '"recursive":' not in core

    with open(os.path.join(ROOT, "packages", "inline", "coding.md"), encoding="utf-8") as f:
        coding = f.read()
    assert "150 lines" not in coding
    assert "vertical slices" in coding


# ---------------------------------------------------------------------- P1.1: reasoning retention
def test_render_keeps_mid_run_reasoning_prefix_stable_and_cleans_at_compaction():
    """Without compaction, reasoning stays append-only across every step so resident prefix cache
    hits; at a compaction boundary (`fold_before`), reasoning from pre-compaction turns and
    pre-compaction tool steps is cleanly omitted while post-compaction steps stay append-only."""
    t_u1 = "2026-10-20T10:00:00.000Z"
    t_s1 = "2026-10-20T10:01:00.000Z"
    t_u2 = "2026-10-20T10:02:00.000Z"
    t_s2 = "2026-10-20T10:03:00.000Z"
    t_compact = "2026-10-20T10:04:00.000Z"
    t_s3 = "2026-10-20T10:05:00.000Z"
    t_u3 = "2026-10-20T10:06:00.000Z"
    t_s4 = "2026-10-20T10:07:00.000Z"

    a1 = {"id": "a1", "role": "assistant", "created": t_s1, "parts": [
        {"type": "thinking", "text": "planning thought from turn 1", "step": 1},
        {"type": "text", "text": "Here is the plan.", "step": 1},
    ]}
    a2_step1 = [
        {"type": "thinking", "text": "pre-compaction step thought", "step": 1},
        {"type": "tool_call", "id": "c1", "name": "read_file", "step": 1, "status": "done",
         "input": json.dumps({"path": "a.js"}), "ended_at": t_s2,
         "output": {"content": "file a"}},
    ]
    a2_step2 = [
        {"type": "thinking", "text": "post-compaction step thought", "step": 2},
        {"type": "tool_call", "id": "c2", "name": "read_file", "step": 2, "status": "done",
         "input": json.dumps({"path": "b.js"}), "ended_at": t_s3,
         "output": {"content": "file b"}},
    ]

    # 1. No compaction: reasoning is preserved across steps and turns (append-only prefix)
    b_step1 = [
        {"id": "u1", "role": "user", "created": t_u1, "parts": [{"type": "text", "text": "plan"}]},
        a1,
        {"id": "u2", "role": "user", "created": t_u2, "parts": [{"type": "text", "text": "go"}]},
        {"id": "a2", "role": "assistant", "parts": list(a2_step1)},
    ]
    b_step2 = b_step1[:3] + [{"id": "a2", "role": "assistant", "parts": a2_step1 + a2_step2}]
    req1 = render.body("m", {}, b_step1, system="sys")
    req2 = render.body("m", {}, b_step2, system="sys")
    assert render.encode(req2["messages"][:len(req1["messages"])]) == render.encode(req1["messages"])
    reasons_no_compact = [m.get("reasoning_content") for m in req2["messages"]
                          if m["role"] == "assistant"]
    assert reasons_no_compact == [
        "planning thought from turn 1",
        "pre-compaction step thought",
        "post-compaction step thought",
    ]

    # 2. With compaction at t_compact: a1 (finished before u2 <= t_compact) and a2 step 1
    # (ended before t_compact) drop reasoning; a2 step 2 (ended after t_compact) keeps it!
    req_c1 = render.body("m", {}, b_step2, system="sys + summary", fold_before=t_compact)
    reasons_after_compact = [m.get("reasoning_content") for m in req_c1["messages"]
                             if m["role"] == "assistant"]
    assert reasons_after_compact == [None, None, "post-compaction step thought"]

    # 3. Adding a later user turn u3 (after t_compact) + assistant step a3 MUST keep req_c1's
    # exact message prefix byte-identical (no prefix-cache bust after compaction!)
    b_turn3 = b_step2 + [
        {"id": "u3", "role": "user", "created": t_u3, "parts": [{"type": "text", "text": "more"}]},
        {"id": "a3", "role": "assistant", "created": t_s4, "parts": [
            {"type": "thinking", "text": "turn 3 thought", "step": 1},
            {"type": "text", "text": "Done.", "step": 1},
        ]},
    ]
    req_c2 = render.body("m", {}, b_turn3, system="sys + summary", fold_before=t_compact)
    assert render.encode(req_c2["messages"][:len(req_c1["messages"])]) == render.encode(
        req_c1["messages"])
    reasons_turn3 = [m.get("reasoning_content") for m in req_c2["messages"]
                     if m["role"] == "assistant"]
    assert reasons_turn3 == [None, None, "post-compaction step thought", "turn 3 thought"]


def test_compaction_drops_completed_pure_text_assistant_reasoning():
    """MUST-FIX 4: After compaction (`fold_before`), completed pure-text assistant messages
    (e.g. a 28,590-char plan response with NO tool calls) must drop their `reasoning_content`
    even when they follow the last pre-fold user message, including equal-timestamp and
    missing-timestamp cases, while post-compaction and streaming messages stay intact."""
    long_thought = "P" * 28_590
    t_u1 = "2026-10-20T12:00:00.000Z"
    t_a1_start = "2026-10-20T12:00:05.000Z"
    t_a1_end = "2026-10-20T12:01:00.000Z"
    t_compact = "2026-10-20T12:02:00.000Z"
    t_after = "2026-10-20T12:03:00.000Z"

    # Case 1: Pure-text plan response after the last pre-fold user message (manual compaction
    # right after the plan finishes — NO subsequent user message yet)
    branch_manual = [
        {"id": "u1", "role": "user", "created": t_u1,
         "parts": [{"type": "text", "text": "Plan a 3D voxel world."}]},
        {"id": "a1", "role": "assistant", "created": t_a1_start, "ended": t_a1_end,
         "status": "done", "parts": [
             {"type": "thinking", "text": long_thought, "step": 1, "done": True,
              "ended_at": t_a1_end},
             {"type": "text", "text": "Here is the 3-phase plan.", "step": 1},
         ]},
    ]
    pre = render.body("m", {}, branch_manual, system="sys")
    assert pre["messages"][-1].get("reasoning_content") == long_thought
    post = render.body("m", {}, branch_manual, system="sys + summary", fold_before=t_compact)
    assert "reasoning_content" not in post["messages"][-1]
    assert post["messages"][-1]["content"] == "Here is the 3-phase plan."

    # Case 2: Equal timestamps (ended == fold_before, created == fold_before, step == fold_before)
    branch_eq = [
        {"id": "u1", "role": "user", "created": t_u1, "parts": [{"type": "text", "text": "plan"}]},
        {"id": "a1", "role": "assistant", "created": t_compact, "ended": t_compact,
         "status": "done", "parts": [
             {"type": "thinking", "text": long_thought, "step": 1, "ended_at": t_compact},
             {"type": "text", "text": "Plan.", "step": 1},
         ]},
        {"id": "a2", "role": "assistant", "parts": [
            {"type": "thinking", "text": "step equal ts", "step": 1, "ended_at": t_compact},
            {"type": "tool_call", "id": "c1", "name": "read_file", "step": 1, "status": "done",
             "input": json.dumps({"path": "a.js"}), "ended_at": t_compact,
             "output": {"content": "ok"}},
        ]},
    ]
    post_eq = render.body("m", {}, branch_eq, system="sys + summary", fold_before=t_compact)
    assert [m.get("reasoning_content") for m in post_eq["messages"]
            if m["role"] == "assistant"] == [None, None]

    # Case 3: Missing timestamps on a completed pure-text assistant message after a pre-fold user
    branch_no_ts = [
        {"id": "u1", "role": "user", "created": t_u1, "parts": [{"type": "text", "text": "plan"}]},
        {"id": "a1", "role": "assistant", "status": "done", "parts": [
            {"type": "thinking", "text": long_thought, "step": 1},
            {"type": "text", "text": "Plan without timestamps.", "step": 1},
        ]},
    ]
    post_no_ts = render.body("m", {}, branch_no_ts, system="sys + summary", fold_before=t_compact)
    assert "reasoning_content" not in post_no_ts["messages"][-1]

    # Case 4: Auto-compaction at start of u2 — a2 was inserted BEFORE t_compact (`created <= t_compact`)
    # but runs & finishes AFTER t_compact (`ended > t_compact`). Must KEEP a2's reasoning both
    # while streaming AND after finishing (zero prefix bust when u3 arrives!).
    branch_auto_streaming = [
        {"id": "u1", "role": "user", "created": t_u1, "parts": [{"type": "text", "text": "plan"}]},
        {"id": "a1", "role": "assistant", "created": t_a1_start, "ended": t_a1_end,
         "status": "done", "parts": [
             {"type": "thinking", "text": long_thought, "step": 1, "ended_at": t_a1_end},
             {"type": "text", "text": "Plan.", "step": 1},
         ]},
        {"id": "u2", "role": "user", "created": t_a1_end,
         "parts": [{"type": "text", "text": "Carry out the approved plan."}]},
        {"id": "a2", "role": "assistant", "status": "streaming", "parts": [
            {"type": "thinking", "text": "step 1 impl thought", "step": 1, "ended_at": t_after},
            {"type": "tool_call", "id": "c1", "name": "write_file", "step": 1, "status": "done",
             "input": json.dumps({"path": "a.js", "content": "const x = 1;"}),
             "ended_at": t_after, "output": {"content": "wrote a.js"}},
        ]},
    ]
    req_streaming = render.body("m", {}, branch_auto_streaming, system="sys + summary",
                                fold_before=t_compact)
    branch_auto_done = branch_auto_streaming[:3] + [
        {"id": "a2", "role": "assistant", "created": t_a1_end, "ended": t_after,
         "status": "done", "parts": branch_auto_streaming[3]["parts"] + [
             {"type": "thinking", "text": "final impl thought", "step": 2, "ended_at": t_after},
             {"type": "text", "text": "Implemented.", "step": 2},
         ]},
        {"id": "u3", "role": "user", "created": t_after,
         "parts": [{"type": "text", "text": "polish lighting"}]},
    ]
    req_u3 = render.body("m", {}, branch_auto_done, system="sys + summary", fold_before=t_compact)
    assert render.encode(req_u3["messages"][:len(req_streaming["messages"])]) == render.encode(
        req_streaming["messages"])
    assert [m.get("reasoning_content") for m in req_u3["messages"]
            if m["role"] == "assistant"] == [None, "step 1 impl thought", "final impl thought"]


def test_lcp_prefix_stability_across_plan_approval_tools_restart_and_compaction():
    """MUST-FIX 4 (end-to-end LCP regression): Verify byte-identical longest-common-prefix across
    plan mode -> approval -> multi-step tool turns -> restart (reload from SQLite) -> compaction ->
    post-compaction tool turns, AND verify the pre-compaction pure-text plan's reasoning is dropped
    at compaction while post-compaction reasoning stays strictly append-only."""
    c = Chat()
    try:
        cid = c.new()
        step = [0]
        plan_thought = "Plan reasoning " + ("voxel terrain " * 80)

        def script(body, _headers):
            if body.get("stream") is not True:
                return None
            step[0] += 1
            if step[0] == 1:
                # Turn 1 (Plan Mode): pure-text plan with long reasoning, NO tool calls
                return {"reasoning": plan_thought,
                        "content": "1. Build index.html\n2. Verify render"}
            if step[0] == 2:
                # Turn 2 Step 1 (after approval): write_file tool call
                return {"reasoning": "Impl step 1 thought", "calls": [
                    {"name": "write_file",
                     "arguments": {"path": "index.html", "content": "<canvas></canvas>"}},
                ]}
            if step[0] == 3:
                # Turn 2 Step 2: read_file tool call
                return {"reasoning": "Impl step 2 thought", "calls": [
                    {"name": "read_file", "arguments": {"path": "index.html"}},
                ]}
            if step[0] == 4:
                # Turn 2 Step 3: pure-text completion
                return {"reasoning": "Impl final thought", "content": "Built index.html."}
            if step[0] == 5:
                # Turn 3 (pre-compaction follow-up): pure-text
                return {"reasoning": "Turn 3 thought", "content": "Adjusted sky."}
            if step[0] == 6:
                # Turn 4 Step 1 (post-compaction): write_file tool call
                return {"reasoning": "Post-compact step 1 thought", "calls": [
                    {"name": "write_file",
                     "arguments": {"path": "sky.js", "content": "export const SKY = 1;"}},
                ]}
            if step[0] == 7:
                # Turn 4 Step 2 (post-compaction): final text
                return {"reasoning": "Post-compact final thought", "content": "Added sky.js."}
            return {"reasoning": "Turn 5 thought", "content": "Done."}

        c.fake.script = script

        # Turn 1: Plan Mode
        c.ok("PATCH", f"/conversations/{cid}/settings", {"plan_mode": True})
        c.send(cid, "Build a 3D voxel archipelago.")
        c.wait_idle(cid, 20)

        # Turn 2: Approve plan (runs 3 steps: write_file -> read_file -> final answer)
        c.ok("POST", f"/conversations/{cid}/plan/approve", {})
        c.wait_idle(cid, 20)

        # Turn 3: Follow-up before compaction
        c.send(cid, "Make the sky warmer.")
        c.wait_idle(cid, 20)

        pre_reqs = [r for r in requests(c) if r.get("stream") is True]
        assert len(pre_reqs) == 5, len(pre_reqs)
        # Verify reasoning was actually emitted and preserved across pre-compaction turns
        pre_turn3_reasons = [m.get("reasoning_content") for m in pre_reqs[-1]["messages"]
                             if m["role"] == "assistant"]
        assert pre_turn3_reasons == [
            plan_thought, "Impl step 1 thought", "Impl step 2 thought", "Impl final thought",
        ]
        # Strict append-only LCP across Turn 1 -> Turn 2 (3 steps) -> Turn 3
        for prev, nxt in zip(pre_reqs, pre_reqs[1:]):
            assert render.encode(nxt["messages"][:len(prev["messages"])]) == render.encode(
                prev["messages"])

        # Simulate restart: reload branch from SQLite and verify timestamps (`ended` and
        # thinking `ended_at`) are persisted and `peek_body` matches Turn 3's exact prefix
        conv = c.svc.conv(cid)
        branch, _ = c.svc._branch(conv, c.svc._row(cid)["head_id"])
        assts = [m for m in branch if m["role"] == "assistant"]
        thinks = [p for m in assts for p in m["parts"] if p.get("type") == "thinking"]
        assert len(thinks) == 5, len(thinks)
        assert all(m.get("ended") is not None for m in assts)
        assert all(p.get("ended_at") is not None for p in thinks)
        restarted_peek = c.svc.peek_body(conv, c.svc.settings_of(cid), branch)
        assert render.encode(
            restarted_peek["messages"][:len(pre_reqs[-1]["messages"])]
        ) == render.encode(pre_reqs[-1]["messages"])

        # Now compact manually (boundary keeps u2/a2/u3/a3; fold_before = now after a3 ended)
        assert c.svc.compact(conv, force=True) is True

        # Turn 4 (post-compaction, 2 steps) + Turn 5 (after another reload)
        c.send(cid, "Add a dedicated sky.js module.")
        c.wait_idle(cid, 20)
        c.send(cid, "Summarize the modules.")
        c.wait_idle(cid, 20)

        all_stream = [r for r in requests(c) if r.get("stream") is True]
        post_reqs = all_stream[5:]
        assert len(post_reqs) == 3, len(post_reqs)  # Turn 4 step 1, Turn 4 step 2, Turn 5

        # Pre-compaction completed assistant messages (including pure-text a3!) dropped reasoning!
        first_post_assts = [m for m in post_reqs[0]["messages"] if m["role"] == "assistant"]
        assert first_post_assts, post_reqs[0]["messages"]
        assert all("reasoning_content" not in m for m in first_post_assts), first_post_assts

        # Post-compaction requests MUST maintain strict byte-identical LCP prefix across
        # Turn 4 Step 1 -> Turn 4 Step 2 -> Turn 5 (keeping post-compaction reasoning!)
        for prev, nxt in zip(post_reqs, post_reqs[1:]):
            assert render.encode(nxt["messages"][:len(prev["messages"])]) == render.encode(
                prev["messages"])
        turn5_reasons = [m.get("reasoning_content") for m in post_reqs[-1]["messages"]
                         if m["role"] == "assistant"]
        assert turn5_reasons[-2:] == ["Post-compact step 1 thought", "Post-compact final thought"]
        assert all(r is None for r in turn5_reasons[:-2])
    finally:
        c.close()


if __name__ == "__main__":
    from scriptmode import run
    run(globals())

