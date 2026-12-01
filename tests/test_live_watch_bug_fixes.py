"""Regression tests for all TandemApp bugs identified during live-chat observation.

Covers:
  1. Repetition loops at finish_reason="length" never auto-continue or trigger verify_step
     (chatd/runs.py).
  2. Legitimate non-looping finish_reason="length" keeps resume_same_step=True so continued
     text merges cleanly into one assistant message instead of splitting mid-token.
  3. Plan approval ("Carry out the approved plan.") resolves the preceding user specification
     message and its attachments for spawned workers (chatd/tasks.py).
  4. Task brief code detector accepts English semicolon-separated prose lists while still
     refusing minified JS/CSS/HTML lines (chatd/tasks.py).
  5. render_page forwards explicit height to laya_drive.py and PageCheck applies it to Chrome
     viewport emulation (chatd/tools.py, tandemapp/laya_kit/laya_drive.py).
  6. Plan todo clipping preserves word boundaries and never leaves unbalanced backticks
     (chatd/plans.py).
  7. Live worker progress updates the tasks table per step without double-counting at task end;
     multi-step thinking parts receive reasoning token counts; conversations.updated advances on
     _persist_live; full-cache-hit stats suppress misleading prefill_tps; remote CDN curl/wget
     fetches are excluded from "Checks that ran" while localhost checks stay.
  8. Conductor SP4 (PROMPT_TAIL_NOTE, SET_THINK_BUDGET=0) and SP2 (CONTINUE_HIDDEN) resolve
     native channel templates via tok.conductor_templates() / tok.template_marks() with no
     cap=no_shape and safe multimodal insertion (tandemapp/conductor/monitor/executor.py).
  9. Stall watch counts file-mutating bash commands toward edits (chatd/stall.py).

Run: PYTHONPATH=.:tests python3 -m pytest -q tests/test_live_watch_bug_fixes.py
"""

from __future__ import annotations

import json
import sys
import threading
import time
import types

import pytest

from chatd_util import Chat
from test_chatd_tasks import BRIEF, REPORT, Script, agents_chat, task_call, worker_calls

from chatd import plans as plans_mod
from chatd import render as render_mod
from chatd import runs as runs_mod
from chatd import stall as stall_mod
from chatd import tasks as tasks_mod
from chatd import tools as tools_mod
from tandemapp.conductor.monitor.executor import Monitor
from tandemapp.conductor.monitor.observe import RequestEvent
from tandemapp.conductor.monitor.policy import (
    CONTINUE_HIDDEN, PROMPT_TAIL_NOTE, SET_THINK_BUDGET, Action, load_default,
)


# ---------------------------------------------------------------------- 1 & 2: runs.py loops / length
def test_repetition_loop_at_length_never_auto_continues():
    """A repetition loop hitting finish_reason='length' must stop immediately instead of
    blindly sending continue_final_message or starting verify_step."""
    c = Chat()
    try:
        cid = c.new()
        calls_seen = []
        unit = ("Let me verify the geometry and inspect the rendered shader output carefully "
                "before summarizing the final validation steps.\n")
        loop_text = unit * 20

        def script(body, _headers):
            if body.get("stream") is not True:
                return None
            calls_seen.append(body)
            return {"content": loop_text, "finish": "length"}

        c.fake.script = script
        c.send(cid, "check the scene")
        s = c.wait_idle(cid, 20)
        assert len(calls_seen) == 1, f"expected 1 engine call (no auto-continue), got {len(calls_seen)}"
        assert not any(b.get("continue_final_message") for b in calls_seen)
        msg = s["messages"][-1]
        assert msg["status"] == "interrupted"
        assert any(p.get("type") == "error" and "repetition loop" in (p.get("message") or "").lower()
                   for p in msg["parts"])
    finally:
        c.close()


def test_near_verbatim_loop_detector():
    """_has_repetition_loop catches both verbatim periodic tails and counter-drifting loops,
    while allowing normal structured prose or varied tables."""
    verbatim = ("Check panel alignment and confirm the axis labels render cleanly.\n") * 40
    assert runs_mod._has_repetition_loop(verbatim) is True

    counter = "".join(
        f"Attempt {i}: checking the same shader uniform buffer binding offset without changing "
        f"the underlying layout or matrix multiply order in the pipeline.\n"
        for i in range(45)
    )
    assert runs_mod._has_repetition_loop(counter) is True

    varied = "\n".join(
        f"| metric_{i} | layer_{i * 3 + 1} | {i * 17.5:.1f} ms | "
        f"{'pass' if i % 2 == 0 else 'warn'} | module_{chr(65 + (i % 26))}_{i} |"
        for i in range(80)
    )
    assert runs_mod._has_repetition_loop(varied) is False


def test_legitimate_length_continuation_stays_in_same_step():
    """Non-looping finish_reason='length' auto-continues inside the SAME step (resume_same_step)
    so the split text merges into one assistant message with no mid-token boundary."""
    c = Chat()
    try:
        cid = c.new()
        calls_seen = []

        def script(body, _headers):
            if body.get("stream") is not True:
                return None
            idx = len(calls_seen)
            calls_seen.append(body)
            if idx == 0:
                return {"content": "Checking every file now. All validations pas", "finish": "length"}
            if idx == 1:
                assert body.get("continue_final_message") is True
                return {"content": "sed with zero issues.",
                        "calls": [{"name": "glob", "arguments": {"pattern": "*"}}]}
            return {"content": "Finished."}

        c.fake.script = script
        c.send(cid, "validate workspace")
        s = c.wait_idle(cid, 20)
        assert len(calls_seen) == 3, len(calls_seen)
        # On the 3rd request (after the tool result), the two text chunks from the continued step
        # must be rendered as ONE assistant message, never split across two assistant turns.
        msgs = calls_seen[2]["messages"]
        asst = [m for m in msgs if m.get("role") == "assistant"]
        assert len(asst) == 1, f"expected 1 merged assistant message, got {asst}"
        assert asst[0]["content"] == "Checking every file now. All validations passed with zero issues."
        assert s["messages"][-1]["status"] == "done"
    finally:
        c.close()


# ---------------------------------------------------------------------- 3: plan approval -> worker spec
def test_plan_approval_passes_original_user_spec_and_attachment_to_worker():
    """When a run starts via approve_plan ('Carry out the approved plan.'), spawned workers must
    receive the preceding user specification message and its attachments verbatim."""
    c = Chat()
    try:
        b = "SpecBoundary"
        raw = (f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"design.txt\"\r\n"
               f"Content-Type: text/plain\r\n\r\npalette: deep navy\r\n--{b}--\r\n").encode()
        att = c.ok("POST", "/attachments", raw=raw,
                   headers={"Content-Type": f"multipart/form-data; boundary={b}"})
        cid = agents_chat(c, plan_mode=True)

        spec = ("Build a 3D orbital viewer in /workspace/index.html with dark cockpit chrome "
                "and telemetry gauges.")
        plan_text = "Here is the plan:\n1. Build orbital scene\n2. Verify render and controls"

        def main_fn(body, k):
            last_u = next(m["content"] for m in reversed(body["messages"]) if m["role"] == "user")
            if plans_mod.PLAN_RULE in last_u:
                return {"content": plan_text}
            if k == 0:
                return {"calls": [task_call("Orbital scene", BRIEF, "confirm layout")]}
            return {"content": "Plan executed."}

        c.fake.script = Script(main=main_fn, worker=lambda b, k, n: {"content": REPORT})
        c.ok("POST", f"/conversations/{cid}/messages",
             {"client_msg_id": "plan-req-1", "text": spec, "attachments": [att["id"]]})
        c.wait_idle(cid, 20)
        c.ok("POST", f"/conversations/{cid}/plan/approve", {})
        c.wait_idle(cid, 20)

        wcalls = worker_calls(c, 1)
        assert wcalls, "expected worker to run after plan approval"
        first_user = wcalls[0][1]["messages"][1]["content"]
        assert spec in first_user, first_user
        assert "design.txt" in first_user, first_user
        assert plans_mod.APPROVED not in first_user, first_user
    finally:
        c.close()


# ---------------------------------------------------------------------- 4: semicolon prose in briefs
def test_brief_allows_semicolon_prose_lists_and_rejects_minified_code():
    """English semicolon-separated Constraints/Check lines pass check_brief; minified JS/CSS
    lines with dense code syntax are still rejected."""
    prose_brief = (
        "Goal: /workspace/index.html implements an interactive telemetry dashboard\n"
        "Files: /workspace/index.html (new), /workspace/app.js (new)\n"
        "Constraints: dark navy palette (#08111c); crisp monospace readouts; no external CDN "
        "fetches; 60fps canvas animation; vector SVG gauges; keyboard shortcuts for zoom; "
        "responsive down to 390px; dark scrollbars; clean focus states; keep {x, y} coords; "
        "zero console errors; preserve existing layout\n"
        "Check: render_page index.html passes at 1280x720 and 390x844 with zero console errors"
    )
    assert tasks_mod.check_brief({"title": "Telemetry UI", "brief": prose_brief,
                                  "expect": "screenshot verification"}) is None

    minified_css = (
        BRIEF + "\n"
        "body{margin:0;padding:0;color:#fff;background:#08111c;font:12px monospace}"
        ".card{display:flex;gap:8px;padding:12px;border:1px solid #223}"
    )
    refused = tasks_mod.check_brief({"title": "CSS", "brief": minified_css, "expect": "nothing"})
    assert refused and "carries code" in refused

    minified_js = BRIEF + "\na=1;b=2;c=3;d=4;e=5;f=6;g=7;h=8;i=9;j=10;"
    refused_js = tasks_mod.check_brief({"title": "JS", "brief": minified_js, "expect": "nothing"})
    assert refused_js and "carries code" in refused_js


# ---------------------------------------------------------------------- 5: render_page height
def test_render_page_forwards_height_to_laya_drive_and_reports_it(tmp_path):
    """chatd/tools.py _render_kit passes --height to laya_drive.py and reports WxH;
    laya_drive.PageCheck honors explicit height."""
    import base64
    import os
    import shlex
    from chatd.workspace import Workspace

    captured = {}
    ws = Workspace(str(tmp_path))
    ws.ensure()

    class FakeCtx:
        def __init__(self):
            self.cid = "c1"
            self.call_id = "call_h1"
            self.ws = ws
            self._out = ""

        def exec(self, cmd, timeout=120, quiet=True):
            captured["cmd"] = cmd
            rep = {"ok": True, "errors": [], "warnings": 0, "widths": [{"width": 1280, "text": ""}],
                   "steps": [], "verdict": "PASS"}
            toks = shlex.split(cmd[-1])
            shots_dir = toks[toks.index("--shots") + 1]
            rel_shots = shots_dir.removeprefix("/workspace/")
            real_shots = os.path.join(str(tmp_path), rel_shots)
            os.makedirs(real_shots, exist_ok=True)
            png = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
            with open(os.path.join(real_shots, "page-1280.png"), "wb") as fh:
                fh.write(png)
            self._out += json.dumps(rep)
            return 0, False

        def output_text(self):
            return self._out

        def present(self, pane):
            pass

    ctx = FakeCtx()
    res = tools_mod._render_kit(ctx, "file:///workspace/index.html", 1280, None, "", h=720)
    assert res is not None and not res.is_error, res and res.content
    cmd_str = " ".join(captured["cmd"])
    assert "--height 720" in cmd_str, cmd_str
    assert "1280x720" in res.content, res.content
    assert "1280x900" not in res.content, res.content

    # Also verify laya_drive.PageCheck.size uses explicit height
    from tandemapp.laya_kit import laya_drive as ld
    cdp_calls = []

    class DummyCDP:
        def call(self, method, **kw):
            cdp_calls.append((method, kw))
            return {}

    pc = object.__new__(ld.PageCheck)
    pc.height = 720
    pc.cdp = DummyCDP()
    pc.size(1280)
    metrics = next(kw for m, kw in cdp_calls if m == "Emulation.setDeviceMetricsOverride")
    assert metrics["width"] == 1280 and metrics["height"] == 720


# ---------------------------------------------------------------------- 6: plan todo clipping
def test_clip_todo_preserves_word_boundaries_and_balanced_backticks():
    """plan_items / _clip_todo never cuts mid-word or leaves an unbalanced inline backtick."""
    long_item = (
        "1. Update the shader pipeline to validate every uniform binding across the vertex and "
        "fragment stages, confirm all texture samplers initialize cleanly, check fallback logic "
        "on WebGL2 context loss, and verify exact pixel color match against reference fixtures "
        "inside `src/renderer/ocean_shader_pass.glsl` before merging."
    )
    items = plans_mod.plan_items(long_item)
    assert len(items) == 1
    out = items[0]
    assert len(out) <= 300
    assert out.endswith("…")
    assert out.count("`") % 2 == 0, f"unbalanced backtick: {out!r}"
    # Must not chop the word inside backticks or any word in half
    assert "`src/renderer/ocean_sh" not in out


# ---------------------------------------------------------------------- 7: telemetry / progress / checks
def test_running_task_updates_db_progress_without_double_counting():
    """While a worker is mid-run, GET /tasks reflects live steps/tokens; after completion the
    final totals match the exact sum across steps with zero double-counting."""
    c = Chat()
    try:
        cid = agents_chat(c)
        step2_entered = threading.Event()
        release_step2 = threading.Event()

        def worker_fn(body, k, n):
            if k == 0:
                return {"calls": [{"name": "write_file",
                                   "arguments": {"path": "hello.txt", "content": "hi"}}]}
            step2_entered.set()
            release_step2.wait(10)
            return {"content": REPORT}

        c.fake.script = Script(worker=worker_fn)
        c.send(cid, "create hello.txt")
        assert step2_entered.wait(15), "worker never reached step 2"
        # While step 2 is in flight, step 1's usage must ALREADY be visible in GET /tasks!
        live_tasks = c.ok("GET", f"/conversations/{cid}/tasks")["tasks"]
        assert len(live_tasks) == 1
        t_live = live_tasks[0]
        assert t_live["status"] == "running"
        assert t_live["steps"] >= 1, t_live
        assert t_live["prompt_tokens"] > 0 and t_live["completion_tokens"] > 0, t_live

        release_step2.set()
        c.wait_idle(cid, 20)

        done_tasks = c.ok("GET", f"/conversations/{cid}/tasks")["tasks"]
        t_done = done_tasks[0]
        assert t_done["status"] == "done"
        assert t_done["steps"] == 2
        # Verify final totals equal exact sum of worker's step_usage (no double-counting!)
        tconv_msgs = c.ok("GET", f"/conversations/{cid}/tasks/{t_done['id']}")["messages"]
        asst_stats = tconv_msgs[-1]["stats"]
        expected_pt = sum(u["prompt_tokens"] for u in asst_stats["step_usage"])
        expected_ct = asst_stats["completion_tokens"]
        assert t_done["prompt_tokens"] == expected_pt, (t_done["prompt_tokens"], expected_pt)
        assert t_done["completion_tokens"] == expected_ct, (t_done["completion_tokens"], expected_ct)
    finally:
        c.close()


def test_multistep_thinking_parts_get_tokens_and_updated_advances():
    """Multi-step runs stamp reasoning tokens on EVERY step's thinking part (not null), and
    _persist_live advances conversations.updated."""
    c = Chat()
    try:
        cid = c.new()
        step = [0]

        def script(body, _headers):
            if body.get("stream") is not True:
                return None
            step[0] += 1
            if step[0] == 1:
                return {"reasoning": "Planning the file search carefully.",
                        "calls": [{"name": "glob", "arguments": {"pattern": "*"}}]}
            return {"reasoning": "Reviewing the glob result now.",
                    "content": "Workspace checked."}

        c.fake.script = script
        before_upd = c.svc.store.one("SELECT updated FROM conversations WHERE id = ?", (cid,))["updated"]
        time.sleep(0.01)
        c.send(cid, "check files")
        s = c.wait_idle(cid, 20)
        msg = s["messages"][-1]
        thinks = [p for p in msg["parts"] if p["type"] == "thinking"]
        assert len(thinks) == 2, thinks
        for p in thinks:
            assert isinstance(p.get("tokens"), int) and p["tokens"] > 0, p
        after_upd = c.svc.store.one("SELECT updated FROM conversations WHERE id = ?", (cid,))["updated"]
        assert after_upd > before_upd
    finally:
        c.close()


def test_chatd_check_excludes_remote_cdn_curl_keeps_localhost_and_tests():
    """Remote CDN curl/wget commands do not pollute 'Checks that ran:', while localhost curls
    and test commands remain."""
    parts = [
        {"type": "tool_call", "id": "c_cdn", "name": "bash", "status": "done",
         "input": json.dumps({"command": "mkdir -p vendor && curl -sSL https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.min.js -o vendor/three.min.js"}),
         "output": {"exit_code": 0, "content": ""}},
        {"type": "tool_call", "id": "c_local", "name": "bash", "status": "done",
         "input": json.dumps({"command": "curl -sS http://127.0.0.1:8080/health"}),
         "output": {"exit_code": 0, "content": "ok"}},
        {"type": "tool_call", "id": "c_test", "name": "bash", "status": "done",
         "input": json.dumps({"command": "node --check app.js"}),
         "output": {"exit_code": 0, "content": ""}},
    ]
    lines = tasks_mod.chatd_check({"files": []}, parts, None)
    ran_line = lines[2]
    assert "c_cdn" not in ran_line, ran_line
    assert "c_local" in ran_line, ran_line
    assert "c_test" in ran_line, ran_line


def test_stats_omits_bogus_prefill_tps_on_full_cache_hit():
    """Run.stats returns prefill_tps=None when cached_tokens >= prompt_tokens - 16, and keeps
    prefill_tps when real uncached prefill happened."""
    r = runs_mod.Run(svc=None, conv=None, user_message_id="u1", message_id="a1",
                     max_steps=10, started_by=None)
    r.usage = {
        "usage": {"prompt_tokens": 12000, "completion_tokens": 50,
                  "prompt_tokens_details": {"cached_tokens": 11992}},
        "timings": {"prompt_per_second": 19.4, "predicted_per_second": 42.0},
    }
    assert r.stats("stop")["prefill_tps"] is None

    r.usage = {
        "usage": {"prompt_tokens": 12000, "completion_tokens": 50,
                  "prompt_tokens_details": {"cached_tokens": 10000}},
        "timings": {"prompt_per_second": 1450.0, "predicted_per_second": 42.0},
    }
    assert r.stats("stop")["prefill_tps"] == 1450.0


# ---------------------------------------------------------------------- 8: Conductor SP4/SP2 on Inkling-2
class _FakeInkling2Tok:
    """Minimal Inkling-2 channel tokenizer exposing conductor_templates() & template_marks()."""

    VOCAB = {
        "<|message_user|>": 200000,
        "<|message_model|>": 200001,
        "<|content_text|>": 200004,
        "<|content_image|>": 200005,
        "<|content_model_end_sampling|>": 200006,
        "<|content_thinking|>": 200008,
        "<|end_message|>": 200010,
        "<|unused_200054|>": 200054,
    }

    def __call__(self, text: str, add_special_tokens: bool = False):
        ids = []
        i = 0
        while i < len(text):
            matched = False
            for tok, tid in self.VOCAB.items():
                if text.startswith(tok, i):
                    ids.append(tid)
                    i += len(tok)
                    matched = True
                    break
            if not matched:
                ids.append(100 + (ord(text[i]) % 900))
                i += 1
        return types.SimpleNamespace(input_ids=ids)

    def template_marks(self):
        return (200000, [200004], 200010)

    def conductor_templates(self):
        return {
            "turn_start": "<|message_model|>",
            "turn_end": "<|end_message|>",
            "think_open": "<|message_model|><|content_thinking|>",
            "think_off": "<|message_model|><|content_text|>",
            "think_close": "</think>",
            "hidden_turn": (
                "<|end_message|><|content_model_end_sampling|>"
                "<|message_user|><|content_text|>{text}<|end_message|>"
                "<|message_model|><|content_text|>"
            ),
            "regen_turn": (
                "<|end_message|><|content_model_end_sampling|>"
                "<|message_user|><|content_text|>{text}<|end_message|>"
                "<|message_model|><|content_text|>"
            ),
            "image_tag": "<|content_image|>",
            "note_turn": "<|message_user|><|content_text|>{text}<|end_message|>",
        }


def test_conductor_sp4_and_sp2_use_model_conductor_templates_and_image_safe_insert():
    """Conductor SP4 PROMPT_TAIL_NOTE and SET_THINK_BUDGET(0) plus SP2 CONTINUE_HIDDEN resolve
    cleanly on Inkling-2 without cap=no_shape, and multimodal prompts never split image tokens."""
    tok = _FakeInkling2Tok()
    mon = Monitor("on", load_default(), tok)
    req = RequestEvent(request_id="req-1", messages=[{"role": "user", "content": "hi"}])

    # Text-only prompt ending with: <|message_user|><|content_text|>hi<|end_message|><|message_model|><|content_thinking|>
    prompt = [200000, 200004, 150, 151, 200010, 200001, 200008]
    sup = mon.begin("on", req, prompt, conv_id="c-ink2")
    note_act = Action(PROMPT_TAIL_NOTE, task="t_note", reason="r", text="Keep it concise.")
    note_act.ids = mon.ids(sup._templates()["tail_note"].replace("{text}", note_act.text))
    bud_act = Action(SET_THINK_BUDGET, task="t_bud", reason="r", budget=0)
    bud_act.ids = mon.ids(sup._templates()["think_off"])
    out, in_think = sup.apply_request(prompt, True, [note_act, bud_act])
    assert in_think is False
    assert not any(ev.get("cap") == "no_shape" for ev in sup.events), sup.events
    assert out[-2:] == [200001, 200004], out[-6:]
    assert 200010 in out and out.index(200010) > 4

    # Multimodal prompt ending with image tokens before <|end_message|><|message_model|>:
    # must splice a clean note_turn right before <|message_model|> so image markers stay untouched.
    mm_prompt = [200000, 200004, 150, 200005, 200054, 200054, 200054, 200010, 200001]
    sup_mm = mon.begin("on", req, mm_prompt, conv_id="c-ink2-mm")
    mm_act = Action(PROMPT_TAIL_NOTE, task="t_mm", reason="r", text="Inspect closely.")
    mm_act.ids = mon.ids(sup_mm._templates()["tail_note"].replace("{text}", mm_act.text))
    out_mm, _ = sup_mm.apply_request(mm_prompt, False, [mm_act])
    assert not any(ev.get("cap") == "no_shape" for ev in sup_mm.events), sup_mm.events
    img_seq = [200005, 200054, 200054, 200054, 200010]
    assert any(out_mm[i:i + len(img_seq)] == img_seq for i in range(len(out_mm))), out_mm
    assert out_mm[-1] == 200001

    # SP2 CONTINUE_HIDDEN (case B) must wrap with Inkling-2's native hidden_turn tokens
    cont = Action(CONTINUE_HIDDEN, task="t_cont", reason="r", text="Continue.", detail={"case": "B"})
    assert sup._resolve(cont) is True
    assert cont.ids[:4] == [200010, 200006, 200000, 200004], cont.ids[:8]
    assert cont.ids[-3:] == [200010, 200001, 200004], cont.ids[-5:]


# ---------------------------------------------------------------------- 9: stall.py bash edits
def test_stall_watch_counts_file_mutating_bash_commands():
    """File-mutating bash calls increment Watch.edits while read-only shell commands do not."""
    w = stall_mod.Watch()
    w.observe(1, "bash", {"command": "ls -la /workspace"}, "app.js\n", False, [])
    w.observe(2, "bash", {"command": "grep -n foo app.js"}, "1:foo\n", False, [])
    assert sum(w.edits.values()) == 0

    w.observe(3, "bash", {"command": "sed -i 's/foo/bar/g' app.js"}, "", False, [])
    assert sum(w.edits.values()) == 1
    assert w.edits["app.js"] == 1

    w.observe(4, "bash", {"command": "python3 -c \"open('style.css','w').write('body{}')\""}, "", False, [])
    assert sum(w.edits.values()) == 2
    assert w.edits["style.css"] == 1

    w.observe(5, "bash", {"command": "cat <<'EOF' > index.html\n<html></html>\nEOF"}, "", False, [])
    assert sum(w.edits.values()) == 3
    assert w.edits["index.html"] == 1


if __name__ == "__main__":
    from scriptmode import run
    run(globals())
