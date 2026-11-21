"""The session monitor's close counts (engine-ext-v1 3.3, ENG-476): the supervisor field `close_counts`.

The plain step asks SP1 after each token, a drafted block after the block, so a close SP1 decides at a
count the engine is not handed (D2's backstop) came up to a block less one token late. The supervisor
now names its counts: each SP1 task in act whose rule names one (`tier0.register(counts=)`), and the
SET_THINK_BUDGET cap until it has closed. The engine stops a drafted block at each.

  1  the shipped policy: max_tokens 8,192 names (6144,) (D2: min(32768, 8192 - 2048)); 65,536 names
     (32768,)                                                   test_the_shipped_backstop_is_named
  2  none in shadow, with D2 off, or when max_tokens - reserve is not above 0
                                                                test_no_count_where_nothing_closes_at_one
  3  a routed cap is named until it has closed                  test_a_routed_cap_is_named_until_it_closes
  4  through the reference host (contracts/engine-ext-v1/fake_host.py): the engine's SP1 event at the
     count gets D2's CLOSE_REASONING, the one before it nothing  test_the_engines_event_at_the_count_closes

CPU, standard library and TandemApp only. Run: python tests/test_close_counts.py
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
DIR = os.path.join(ROOT, "contracts", "engine-ext-v1")

from tandemapp import engine_ext  # noqa: E402
from tandemapp.conductor.monitor import BlockEvent, Journal, Monitor, Policy, RequestEvent  # noqa: E402
from tandemapp.conductor.monitor import policy as policy_mod  # noqa: E402


class Tok:
    """One id per character, as the monitor's texts are tokenized here."""

    def __call__(self, text, add_special_tokens=False):
        return types.SimpleNamespace(input_ids=[ord(c) for c in text])

    def encode(self, text, add_special_tokens=False):
        return [ord(c) for c in text]

    def decode(self, ids, skip_special_tokens=False):
        return "".join(chr(i) for i in ids)


def _shipped() -> dict:
    with open(policy_mod.DEFAULT_JSON) as f:
        return json.load(f)


def _sup(max_tokens: int, mode: str = "on", data: dict | None = None):
    mon = Monitor(mode, Policy(data if data is not None else _shipped()), Tok(), Journal(echo=False))
    req = RequestEvent("r", messages=[{"role": "user", "content": "q"}], tools=[], n=1,
                       max_tokens=max_tokens)
    return mon.begin(mon.mode_for(mode, 1), req, [5, 6, 7], None)


def test_the_shipped_backstop_is_named():
    d2 = _shipped()["tasks"]["D2"]
    assert (d2["rule"], d2["mode"], d2["cap"], d2["reserve"]) == ("reasoning_backstop", "act", 32768, 2048)
    assert _sup(8192).close_counts == (6144,)
    assert _sup(65536).close_counts == (32768,)
    return "max_tokens 8,192: (6144,); 65,536: (32768,)"


def test_no_count_where_nothing_closes_at_one():
    assert _sup(8192, mode="shadow").close_counts == (), "shadow closes nothing"
    off = _shipped()
    off["tasks"]["D2"]["mode"] = "off"
    assert _sup(8192, data=off).close_counts == ()
    shadow_task = copy.deepcopy(_shipped())
    shadow_task["tasks"]["D2"]["mode"] = "shadow"
    assert _sup(8192, data=shadow_task).close_counts == ()
    assert _sup(2048).close_counts == () and _sup(1000).close_counts == (), "no room for an answer"
    return "shadow, D2 off or in shadow, max_tokens at or below the reserve: none"


def test_a_routed_cap_is_named_until_it_closes():
    sup = _sup(8192)
    assert sup.route_budget(500, task="route")
    assert sup.close_counts == (500, 6144), sup.close_counts
    assert sup.at_block(BlockEvent(499, True, None, None, 499), room=1 << 20) is None
    assert sup.close_counts == (500, 6144)
    act = sup.at_block(BlockEvent(500, True, None, None, 500), room=1 << 20)
    assert act is not None and act.kind == "CLOSE_REASONING" and act.reason == "budget(500)", act
    assert sup.close_counts == (6144,), "a cap that closed is named no more"
    return "the routed 500 named beside D2's 6144 until it closed at 500"


def _fake_host():
    spec = importlib.util.spec_from_file_location("engine_ext_ref_fake_host", os.path.join(DIR, "fake_host.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_engines_event_at_the_count_closes():
    H = _fake_host()
    host = H.FakeHost(args={"conductor": "on", "fake_engine": True, "conductor_watch_s": 3600.0},
                      state={"conductor_policy": policy_mod.load_default(), "tok": Tok()})
    host.ledger_path = None
    ext = H.load(engine_ext, host)
    try:
        plan = ext.plan({"body": {"messages": [{"role": "user", "content": "q"}]}, "headers": {},
                         "client_kind": "t", "request_id": "r1", "chat": True})
        ev = {k: None for k in H.SPEC["supervisor"]["events"]["request"]}
        ev.update(request_id="r1", messages=[{"role": "user", "content": "q"}], tools=[], n=1,
                  stream=False, prompt_tokens=3, in_think=True, prompt_ids=[1, 2, 3], chat=True,
                  tool_names=[], thinking_off=False, model="TandemLLM", tool_choice="auto",
                  max_tokens=8192, client="t", constrained=False, profile="", cls="", tool_format="")
        sup = ext.supervisor(plan, ev)
        assert sup is not None and sup.close_counts == (6144,), getattr(sup, "close_counts", None)
        before = sup.at_block(H._event("block", reasoning_tokens=6143, inside=True, output_tokens=6143,
                                       pos=6146), 1 << 20)
        assert before is None, before
        at = sup.at_block(H._event("block", reasoning_tokens=6144, inside=True, output_tokens=6144,
                                   pos=6147), 1 << 20)
        assert at is not None and at.kind == "CLOSE_REASONING" and at.reason == "backstop(6144)", at
        assert "close_counts" in H.SUP_FIELDS and H.SUP_FIELDS["close_counts"]() == ()
    finally:
        monitor = host.state.get("monitor")
        if monitor is not None:
            monitor.stop_watch()
    return "the extension names 6144; the reference host's event at 6144 gets D2's close, at 6143 none"


if __name__ == "__main__":
    passed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            print(f"  {name:64s} ok   {fn() or ''}")
            passed += 1
    print(f"{passed} passed")
