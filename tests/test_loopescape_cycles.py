"""SRV-971 / SRV-975 (QA SRV-972 / SRV-976): card_sampling top_k=-1 normalization, volatile-output
normalization, multi-tool cycle detection in loopescape.signal(), and C3 cycle blocking."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tandemapp.conductor import loopescape as le  # noqa: E402
from tandemapp.conductor.monitor import Journal, Monitor, Policy, RequestEvent, policy as pol_mod  # noqa: E402
from tandemapp.conductor.monitor import toolcheck as tc  # noqa: E402
from tandemapp.conductor.monitor.observe import ToolCallEvent  # noqa: E402
from tandemapp.conductor.monitor.policy import REGENERATE_CALL  # noqa: E402

USER = {"role": "user", "content": "fix the failing build in App.tsx"}


class _Tok:
    def __call__(self, text, add_special_tokens=False):
        return types.SimpleNamespace(input_ids=[ord(c) for c in text])


def _turn(*calls, start: int = 0) -> list[dict]:
    out = []
    for i, (name, args, result) in enumerate(calls, start):
        out.append({"role": "assistant", "content": "", "tool_calls": [{
            "id": f"c{i}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}]})
        out.append({"role": "tool", "tool_call_id": f"c{i}", "content": result})
    return out


# ------------------------------------------------------------------ SRV-971: card_sampling

def test_card_sampling_normalizes_hf_top_k_minus_one():
    with tempfile.TemporaryDirectory(prefix="card-tk-") as d:
        path = os.path.join(d, "generation_config.json")
        with open(path, "w") as f:
            json.dump({"do_sample": True, "temperature": 0.9, "top_p": 1, "top_k": -1}, f)
        assert le.card_sampling(d) == {
            "temperature": 0.9, "top_p": 1.0, "top_k": 0, "source": path}

        # Negative values below -1 remain rejected
        with open(path, "w") as f:
            json.dump({"do_sample": True, "temperature": 0.9, "top_p": 1.0, "top_k": -2}, f)
        assert le.card_sampling(d) is None

        # Explicit 0 and omitted top_k both map to 0
        for cfg in ({"do_sample": True, "temperature": 0.9, "top_p": 1.0, "top_k": 0},
                    {"do_sample": True, "temperature": 0.9, "top_p": 1.0}):
            with open(path, "w") as f:
                json.dump(cfg, f)
            assert le.card_sampling(d) == {
                "temperature": 0.9, "top_p": 1.0, "top_k": 0, "source": path}


# ------------------------------------------------------------------ SRV-975: volatile normalization

def test_norm_result_strips_volatile_noise_but_keeps_progress():
    a = ("\x1b[31mFAIL\x1b[0m src/App.test.tsx (4.12s) at 2026-11-30T10:15:01.123Z "
         "pid=18421 ptr=0x7fff1234abcd id=550e8400-e29b-41d4-a716-446655440000 "
         "tmp=/tmp/tmpAbC123_xy\nTypeError: undefined is not a function at line 42")
    b = ("FAIL src/App.test.tsx (5.87s) at 2026-11-30T10:15:29.999Z "
         "pid=19002 ptr=0x7fff9876fedc id=11111111-2222-3333-4444-555555555555 "
         "tmp=/tmp/tmpZzY987_01\nTypeError: undefined is not a function at line 42")
    assert tc.norm_result(a) == tc.norm_result(b)

    # Distinct progress outputs must stay distinct
    assert tc.norm_result("frame 1") != tc.norm_result("frame 2")
    assert tc.norm_result("3 failed, 1 passed") != tc.norm_result("1 failed, 3 passed")
    assert tc.norm_result("Error at App.tsx:42") != tc.norm_result("Error at App.tsx:88")
    assert tc.norm_result("SyntaxError: unexpected token") != tc.norm_result("TypeError: bad arg")


def test_single_tool_streak_matches_across_volatile_timestamps_and_durations():
    msgs = [USER] + _turn(
        ("bash", {"command": "npm test"}, "FAIL App.test.tsx (3.14s) 12:00:01 pid=1001"),
        ("bash", {"command": "npm test"}, "FAIL App.test.tsx (3.89s) 12:00:08 pid=1099"),
    )
    assert le.signal(msgs) == {"why": "repeat", "name": "bash", "count": 2}

    # Progress (failure count drops) must NOT trigger
    prog = [USER] + _turn(
        ("bash", {"command": "npm test"}, "FAIL: 3 failed (3.14s)"),
        ("bash", {"command": "npm test"}, "FAIL: 1 failed (3.89s)"),
    )
    assert le.signal(prog) is None


# ------------------------------------------------------------------ SRV-975: period-2 & period-3 cycles

def test_period_2_multi_tool_cycle_triggers_signal_and_escape():
    edit_a = {"filePath": "src/App.tsx", "oldString": "const x = foo();", "newString": "const x = bar();"}
    edit_b = {"filePath": "src/App.tsx", "oldString": "const x = foo();", "newString": "const x = bar(); "}
    cmd = {"command": "npm test"}
    msgs = [USER] + _turn(
        ("edit", edit_a, "Edit applied."),
        ("bash", cmd, "FAIL src/App.test.tsx (2.11s) at 2026-11-30T11:00:01Z"),
        ("edit", edit_b, "Edit applied."),
        ("bash", cmd, "FAIL src/App.test.tsx (2.49s) at 2026-11-30T11:00:09Z"),
    )
    sig = le.signal(msgs)
    assert sig == {"why": "cycle", "name": "edit -> bash", "count": 2, "period": 2}, sig

    # Escapes tracker records the cycle cleanly and resets once progress happens
    esc = le.Escapes()
    st = esc.step("s1", sig, 5)
    assert st["state"] == "on" and st["why"] == "cycle" and st["name"] == "edit -> bash"
    back = esc.step("s1", None, 6)
    assert back["state"] == "back" and back["why"] == "cycle"


def test_period_3_multi_tool_cycle_triggers_signal():
    msgs = [USER] + _turn(
        ("grep", {"pattern": "useNav"}, "src/App.tsx:12: useNav()"),
        ("read", {"filePath": "src/App.tsx"}, "12: const n = useNav()"),
        ("bash", {"command": "npx tsc --noEmit"}, "error TS2304 (1.2s)"),
        ("grep", {"pattern": "useNav"}, "src/App.tsx:12: useNav()"),
        ("read", {"filePath": "src/App.tsx"}, "12: const n = useNav()"),
        ("bash", {"command": "npx tsc --noEmit"}, "error TS2304 (1.7s)"),
    )
    sig = le.signal(msgs)
    assert sig == {"why": "cycle", "name": "grep -> read -> bash", "count": 2, "period": 3}, sig


def test_same_tool_alternating_args_caught_as_period_2_cycle():
    msgs = [USER] + _turn(
        ("bash", {"command": "git status"}, "On branch main\nnothing to commit"),
        ("bash", {"command": "git diff"}, ""),
        ("bash", {"command": "git status"}, "On branch main\nnothing to commit"),
        ("bash", {"command": "git diff"}, ""),
    )
    sig = le.signal(msgs)
    assert sig == {"why": "cycle", "name": "bash -> bash", "count": 2, "period": 2}, sig


def test_period_1_repeat_not_misclassified_as_cycle():
    hist = tc.turn_history([USER] + _turn(
        ("read", {"filePath": "a.py"}, "x"),
        ("read", {"filePath": "a.py"}, "x"),
        ("read", {"filePath": "a.py"}, "x"),
        ("read", {"filePath": "a.py"}, "x"),
    ))
    assert tc.cycle_streak(hist, 2, cycles=2) is None
    assert tc.cycle_streak(hist, 3, cycles=2) is None


def test_cycle_negatives_progress_waits_and_new_user_turn():
    cmd = {"command": "npm test"}
    edit_a = {"filePath": "src/App.tsx", "oldString": "a", "newString": "b"}

    # Changing test results = progress -> no signal
    progress = [USER] + _turn(
        ("edit", edit_a, "Edit applied."),
        ("bash", cmd, "FAIL: 4 tests failed (2.0s)"),
        ("edit", edit_a, "Edit applied."),
        ("bash", cmd, "FAIL: 2 tests failed (2.1s)"),
    )
    assert le.signal(progress) is None

    # Editing different files in sequence = progress -> no signal
    diff_files = [USER] + _turn(
        ("read", {"filePath": "src/a.ts"}, "ok"),
        ("edit", {"filePath": "src/a.ts", "oldString": "1", "newString": "2"}, "ok"),
        ("read", {"filePath": "src/b.ts"}, "ok"),
        ("edit", {"filePath": "src/b.ts", "oldString": "3", "newString": "4"}, "ok"),
    )
    assert le.signal(diff_files) is None

    # Wait >= wait_s exempts polling cycle
    poll_cycle = [USER] + _turn(
        ("bash", {"command": "make status"}, "building... 12:00:01"),
        ("read", {"filePath": "build.log"}, "step 1"),
        ("bash", {"command": "make status"}, "building... 12:00:20"),
        ("read", {"filePath": "build.log"}, "step 1"),
    )
    assert le.signal(poll_cycle, waits={"c2": 15.0}, wait_s=10.0) is None
    assert le.signal(poll_cycle, waits={"c2": 2.0}, wait_s=10.0)["why"] == "cycle"

    # New user message resets cycle detection
    assert le.signal(poll_cycle + [{"role": "user", "content": "try again"}]) is None


# ------------------------------------------------------------------ SRV-975: C3 cycle enforcement

def test_c3_can_repeat_and_repeated_call_block_third_pass_of_cycle():
    pol = pol_mod.load_default()
    mon = Monitor("on", pol, _Tok(), Journal(echo=False))
    c3 = pol.tasks["C3"]

    edit_args = {"filePath": "src/App.tsx", "oldString": "foo", "newString": "bar"}
    bash_args = {"command": "npm test"}
    msgs = [USER] + _turn(
        ("edit", edit_args, "Edit applied."),
        ("bash", bash_args, "FAIL App.test.tsx (2.01s)"),
        ("edit", edit_args, "Edit applied."),
        ("bash", bash_args, "FAIL App.test.tsx (2.44s)"),
    )
    req = RequestEvent(request_id="r1", messages=msgs, tools=[], tool_choice="auto",
                       n=1, stream=True, prompt_tokens=100, in_think=False, max_tokens=2048)
    sup = mon.begin("on", req, [1, 2, 3], "conv-1")
    assert sup is not None
    assert tc.can_repeat(sup, c3) is True

    # Emitting the next call in the cycle (3rd `edit` with same args) is blocked by C3
    ev_loop = ToolCallEvent(index=0, name="edit", arguments=json.dumps(edit_args))
    act = tc.repeated_call(ev_loop, c3, sup)
    assert act is not None and act.kind == REGENERATE_CALL, act
    assert act.reason == "repeated_cycle(edit -> bash x3)", act
    assert "edit -> bash" in act.text and act.detail["period"] == 2

    # Breaking out of the cycle (different tool or different args) is allowed
    ev_other_tool = ToolCallEvent(index=0, name="read", arguments=json.dumps({"filePath": "src/App.tsx"}))
    assert tc.repeated_call(ev_other_tool, c3, sup) is None
    ev_other_args = ToolCallEvent(index=0, name="edit", arguments=json.dumps({
        "filePath": "src/App.tsx", "oldString": "baz", "newString": "qux"}))
    assert tc.repeated_call(ev_other_args, c3, sup) is None


if __name__ == "__main__":
    from scriptmode import run
    run(globals())
