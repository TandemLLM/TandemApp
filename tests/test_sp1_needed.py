"""The session monitor's selective SP1 gate (`Supervisor.sp1_needed`, engine-ext-v1 3.4) and
`ToolCallBuffer`'s incremental closer scan (`_close_scan`).

`sp1_needed(reasoning_tokens, stall, share) -> bool` lets the engine skip constructing a
`BlockEvent` and crossing `at_block` on ordinary reasoning blocks while keeping `COUNTS`
(`Supervisor._passes` -> `qse_conductor_checks_total`) and every journal row 100% identical to
calling `at_block` directly:

  1  normal blocks return False and tally PASS counts identically to `at_block` in `on` and
     `shadow`                                                       test_normal_blocks_tally_exact_passes
  2  D1 stall (`stall != None`) returns True without pre-tallying   test_d1_stall_needs_sp1
  3  D1 repeat grey band returns True once, journals the observation in `at_block`, then returns
     False and tallies PASS on later grey-band blocks               test_d1_grey_band_fires_once_then_skips
  4  D2 backstop returns True in both `act` and `shadow` at the limit, False before it or when
     `max_tokens <= reserve`                                        test_d2_backstop_in_act_and_shadow
  5  `route_budget` (and SP4 `SET_THINK_BUDGET`) returns True at the cap until `at_block` closes
     it, then False                                                 test_route_budget_needs_sp1_until_closed
  6  any custom registered SP1 rule returns True so `at_block` runs test_custom_sp1_rule_always_asks_at_block
  7  `engine_ext.Watch` forwards `sp1_needed` seamlessly            test_watch_wrapper_forwards_sp1_needed
  8  `ToolCallBuffer` incremental `_close_scan` handles split closers, `cut`, and `drop_open`
                                                                    test_toolcall_buffer_incremental_close_scan

CPU, standard library and TandemApp only. Run: python tests/test_sp1_needed.py
"""

from __future__ import annotations

import copy
import json
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tandemapp import engine_ext  # noqa: E402
from tandemapp.conductor.monitor import BlockEvent, Journal, Monitor, Policy, RequestEvent, tier0  # noqa: E402
from tandemapp.conductor.monitor import policy as policy_mod  # noqa: E402
from tandemapp.conductor.monitor.policy import CLOSE_REASONING, Action  # noqa: E402
from tandemapp.toolcall import ToolCallBuffer  # noqa: E402


class Tok:
    def __call__(self, text, add_special_tokens=False):
        return types.SimpleNamespace(input_ids=[ord(c) for c in text])

    def encode(self, text, add_special_tokens=False):
        return [ord(c) for c in text]

    def decode(self, ids, skip_special_tokens=False):
        return "".join(chr(i) for i in ids)


def _shipped() -> dict:
    with open(policy_mod.DEFAULT_JSON) as f:
        return json.load(f)


def _make(max_tokens: int = 8192, mode: str = "on", data: dict | None = None):
    sinks: list[dict] = []
    j = Journal(echo=False)
    j.sinks.append(sinks.append)
    mon = Monitor(mode, Policy(data if data is not None else _shipped()), Tok(), j)
    req = RequestEvent("r1", messages=[{"role": "user", "content": "q"}], tools=[], n=1,
                       max_tokens=max_tokens)
    sup = mon.begin(mon.mode_for(mode, 1), req, [5, 6, 7], None)
    return sup, sinks


def _counts_of(sinks: list[dict]) -> dict[tuple, int]:
    out: dict[tuple, int] = {}
    for ev in sinks:
        if ev.get("decision") == "COUNTS":
            for t, tier, m, dec, n in ev["counts"]:
                k = (t, tier, m, dec)
                out[k] = out.get(k, 0) + n
    return out


def test_normal_blocks_tally_exact_passes():
    for mode in ("on", "shadow"):
        sup_fast, sinks_fast = _make(8192, mode=mode)
        sup_full, sinks_full = _make(8192, mode=mode)
        for tok in (8, 16, 24, 32, 64, 128):
            assert sup_fast.sp1_needed(tok, None, 0.05) is False
            assert sup_full.at_block(BlockEvent(tok, True, None, 0.05, tok), room=1 << 20) is None
        assert sup_fast._passes == sup_full._passes and sup_fast._passes
        sup_fast.finish("")
        sup_full.finish("")
        assert _counts_of(sinks_fast) == _counts_of(sinks_full)
        assert len(sup_fast.events) == len(sup_full.events) == 0
    return "fast path and full at_block produce identical COUNTS in on and shadow"


def test_d1_stall_needs_sp1():
    sup_fast, sinks_fast = _make(8192)
    sup_full, sinks_full = _make(8192)
    assert sup_fast.sp1_needed(32, None, None) is False
    assert sup_full.at_block(BlockEvent(32, True, None, None, 32), room=1 << 20) is None

    assert sup_fast.sp1_needed(64, "loop(4x8)", 0.9) is True
    act_fast = sup_fast.at_block(BlockEvent(64, True, "loop(4x8)", 0.9, 64), room=1 << 20)
    act_full = sup_full.at_block(BlockEvent(64, True, "loop(4x8)", 0.9, 64), room=1 << 20)
    assert act_fast is not None and act_full is not None
    assert act_fast.kind == act_full.kind == CLOSE_REASONING
    assert sup_fast._passes == sup_full._passes
    sup_fast.finish("text")
    sup_full.finish("text")
    assert _counts_of(sinks_fast) == _counts_of(sinks_full)
    return "D1 stall triggers sp1_needed without double-counting passes"


def test_d1_grey_band_fires_once_then_skips():
    data = _shipped()
    rep = data["tasks"]["D1"]["arms"]["repeat"]
    grey_share = (rep["grey"] + rep["act"]) / 2.0

    sup_fast, sinks_fast = _make(8192, data=data)
    sup_full, sinks_full = _make(8192, data=data)

    # First block in the grey band: needs at_block so the PASS observation is journaled.
    assert sup_fast.sp1_needed(256, None, grey_share) is True
    assert sup_fast.at_block(BlockEvent(256, True, None, grey_share, 256), room=1 << 20) is None
    assert sup_full.at_block(BlockEvent(256, True, None, grey_share, 256), room=1 << 20) is None
    assert len(sup_fast.events) == len(sup_full.events) == 1
    assert sup_fast.events[0]["reason"].startswith("repeat16_grey(")

    # Later blocks in the grey band: memo["D1:grey"] is set, so sp1_needed returns False and tallies.
    for tok in (272, 288):
        assert sup_fast.sp1_needed(tok, None, grey_share) is False
        assert sup_full.at_block(BlockEvent(tok, True, None, grey_share, tok), room=1 << 20) is None
    assert sup_fast._passes == sup_full._passes
    sup_fast.finish("text")
    sup_full.finish("text")
    assert _counts_of(sinks_fast) == _counts_of(sinks_full)
    return "D1 grey band enters at_block once, then skips with exact COUNTS"


def test_d2_backstop_in_act_and_shadow():
    # Shipped D2 with max_tokens=8192 has limit = min(32768, 8192 - 2048) = 6144.
    sup_act, _ = _make(8192, mode="on")
    assert sup_act.sp1_needed(6143) is False
    assert sup_act.sp1_needed(6144) is True

    # Request-level shadow: D2 still journals its shadow decision at 6144, so sp1_needed is True.
    sup_sh, sinks_sh = _make(8192, mode="shadow")
    sup_sh_ref, sinks_sh_ref = _make(8192, mode="shadow")
    assert sup_sh.sp1_needed(6143) is False
    assert sup_sh_ref.at_block(BlockEvent(6143, True, None, None, 6143), room=1 << 20) is None
    assert sup_sh.sp1_needed(6144) is True
    assert sup_sh.at_block(BlockEvent(6144, True, None, None, 6144), room=1 << 20) is None
    assert sup_sh_ref.at_block(BlockEvent(6144, True, None, None, 6144), room=1 << 20) is None
    assert len(sup_sh.events) == len(sup_sh_ref.events) == 1
    assert sup_sh.events[0]["mode"] == "shadow"
    assert sup_sh._passes == sup_sh_ref._passes
    sup_sh.finish("text")
    sup_sh_ref.finish("text")
    assert _counts_of(sinks_sh) == _counts_of(sinks_sh_ref)

    # Task-level shadow on D2 while request mode is `on`.
    d2_shadow = copy.deepcopy(_shipped())
    d2_shadow["tasks"]["D2"]["mode"] = "shadow"
    sup_task_sh, _ = _make(8192, mode="on", data=d2_shadow)
    assert sup_task_sh.sp1_needed(6143) is False
    assert sup_task_sh.sp1_needed(6144) is True

    # When max_tokens <= reserve, limit <= 0 so D2 never fires.
    sup_small, _ = _make(2048, mode="on")
    assert sup_small.sp1_needed(2048) is False
    return "D2 backstop triggers sp1_needed in act and shadow, not below limit or reserve"


def test_route_budget_needs_sp1_until_closed():
    sup, _ = _make(8192, mode="on")
    assert sup.route_budget(400, task="route")
    assert sup.sp1_needed(399) is False
    assert sup.sp1_needed(400) is True
    act = sup.at_block(BlockEvent(400, True, None, None, 400), room=1 << 20)
    assert act is not None and act.kind == CLOSE_REASONING and act.reason == "budget(400)"
    # Once closed, self._budget is None so normal counts below D2's 6144 return False again.
    assert sup.sp1_needed(450) is False
    return "route_budget triggers sp1_needed at 400, then clears after closing"


def test_custom_sp1_rule_always_asks_at_block():
    rule_name = "_test_custom_sp1_rule"
    called = []

    @tier0.register(rule_name, "SP1", params={"close": {"type": "string", "minLength": 1}},
                    required=("close",))
    def _custom(ev, task, sup):
        called.append(ev.reasoning_tokens)
        if ev.reasoning_tokens >= 50:
            return Action(CLOSE_REASONING, reason="custom(50)", text=task["close"])
        return None

    try:
        data = copy.deepcopy(_shipped())
        data["tasks"]["DX"] = {
            "mode": "act", "rule": rule_name,
            "close": data["tasks"]["D2"]["close"],
        }
        sup, _ = _make(8192, mode="on", data=data)
        assert sup.sp1_needed(10) is True
        assert sup.at_block(BlockEvent(10, True, None, None, 10), room=1 << 20) is None
        assert sup.sp1_needed(50) is True
        act = sup.at_block(BlockEvent(50, True, None, None, 50), room=1 << 20)
        assert act is not None and act.reason == "custom(50)"
        assert called == [10, 50]
    finally:
        tier0.RULES.pop(rule_name, None)
    return "custom SP1 rule always delegates to at_block"


def test_watch_wrapper_forwards_sp1_needed():
    sup, _ = _make(8192, mode="on")
    watch = engine_ext.Watch(sup, sup.req, {})
    assert watch.sp1_needed(100) is False
    assert watch.sp1_needed(6144) is True
    return "engine_ext.Watch exposes sp1_needed via Supervisor"


def test_toolcall_buffer_incremental_close_scan():
    buf = ToolCallBuffer(names=["write_file"])
    pieces = [
        "Before ",
        "<tool_call>\n<function=write_file>\n<parameter=path>/a.txt</parameter>\n<parameter=content>",
        *["line-" + str(i) + "\n" for i in range(200)],
        "</parameter>\n</function>\n</tool_",  # split closer across piece boundary
        "call> middle <tool_call><function=write_file><parameter=path>/b.txt</parameter></function></tool_call> after",
    ]
    emitted = []
    for p in pieces:
        emitted.extend(buf.feed(p))
    tail, _ = buf.finish(eos=True)
    emitted.append(tail)
    assert "".join(emitted) == "Before  middle  after"
    assert [c["function"]["name"] for c in buf.calls] == ["write_file", "write_file"]

    # Reset paths (`drop_open` and `cut`) reset `_close_scan` cleanly for the next block.
    buf2 = ToolCallBuffer(names=["write_file"])
    buf2.feed("<tool_call><function=write_file><parameter=content>" + ("x" * 500))
    assert buf2._close_scan > 0
    assert buf2.drop_open() is True
    assert buf2._close_scan == 0
    buf2.feed("<tool_call><function=write_file><parameter=path>/c</parameter></function></tool_call>")
    buf2.finish(eos=True)
    assert len(buf2.calls) == 1

    buf3 = ToolCallBuffer(names=["write_file"], hold=True)
    buf3.feed("<tool_call><function=write_file><parameter=content>" + ("y" * 500))
    assert buf3._close_scan > 0
    buf3.cut()
    assert buf3._close_scan == 0
    return "ToolCallBuffer._close_scan handles split closers, drop_open, and cut"


if __name__ == "__main__":
    passed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            print(f"  {name:56s} ok   {fn() or ''}")
            passed += 1
    print(f"{passed} passed")
