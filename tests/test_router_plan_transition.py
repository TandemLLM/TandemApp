"""Conductor task-domain preservation across planning -> implementation transitions (P0.1).

Verifies:
  1. Protocol constants stay synchronized between `tandemapp.conductor.signals` and `chatd.plans`.
  2. `plan_mode -> manual "implement the plan" -> tool results` transitions out of `plan` into
     the underlying task domain (`three_d`, `code_edit`, etc.) even when classifier confidence is
     below `stickiness.switch` (0.8), strips `PLAN_MODE_RULE` from the recovered prior request,
     loads the domain's core/general/chosen packages, and keeps that domain sticky across all
     subsequent tool turns and follow-ups.
  3. `plan_mode -> Approve ("Carry out the approved plan.")` recovers the original task and
     transitions cleanly out of `plan`.
  4. A follow-up still in `plan_mode=True` stays in `plan`; a subsequent non-plan turn recovers
     all contiguous planning user turns.
  5. Non-chatd clients (no `PLAN_MODE_RULE`) whose session was classified as `plan` transition
     cleanly to the implementation domain when approved, and stay in `plan` when still planning.
  6. `_below_build` works when leaving `plan`, and the classifier cache isolates different tasks
     that share the same short follow-up ("implement the plan").
  7. `plan_context` preserves both the current follow-up and the opening of a long prior task
     inside `digest_chars`, and server restarts between planning and implementation still recover
     the prior task via `sh.prior_plan_mode`.
  8. End-to-end `chatd` + `Conductor` integration confirms no stale plan marker or budget leaks
     onto post-plan implementation turns.

Run: PYTHONPATH=.:tests python -m pytest -q tests/test_router_plan_transition.py
"""

from __future__ import annotations

import copy
import tempfile

from chatd_util import Chat
from test_chatd_agent import calls, chat_with_sandbox, requests

from chatd import plans as chatd_plans
from tandemapp.conductor import schema, shipped, signals
from tandemapp.conductor.classify import Answer
from tandemapp.conductor.hook import Conductor
from tandemapp.conductor.router import Router


TOOLS = [
    {"type": "function", "function": {
        "name": "bash", "description": "run a shell command",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}},
                       "required": ["command"]}}},
    {"type": "function", "function": {
        "name": "write_file", "description": "write a file",
        "parameters": {"type": "object",
                       "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                       "required": ["path", "content"]}}},
    {"type": "function", "function": {
        "name": "read_file", "description": "read a file",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}},
                       "required": ["path"]}}},
]


class _DomainStage:
    """Content-aware mock classifier stage recording every digest it receives."""

    def __init__(self, kind: str, log: list, *, class_conf: float = 0.65):
        self.kind = kind
        self.log = log
        self.class_conf = class_conf

    def state_chars(self) -> int:
        return 4000

    def choice(self, text: str, question: str, options: dict, max_chars=None) -> Answer:
        self.log.append({"kind": self.kind, "text": text, "options": sorted(options)})
        low = text.lower()
        # Package question
        if "voxel-worlds" in options:
            if "voxel" in low:
                return Answer(self.kind, "voxel-worlds", 0.90,
                              {"voxel-worlds": 0.90, "none": 0.10})
            return Answer(self.kind, "none", 0.90, {"none": 0.90})
        if "none" in options and "three_d" not in options:
            return Answer(self.kind, "none", 0.90, {"none": 0.90})
        # Class question: explicit plan-mode rule or explicit plan-only request -> plan
        if signals.PLAN_MODE_RULE.lower() in low or "wait, also add audio to the plan" in low:
            return Answer(self.kind, "plan", 0.92, {"plan": 0.92, "code_edit": 0.05})
        if "voxel" in low or "webgl" in low or "3d" in low:
            # Deliberately below stickiness.switch (0.8) to verify `plan` does not block switching.
            p = self.class_conf
            return Answer(self.kind, "three_d", p,
                          {"three_d": p, "design_ui": 0.18, "code_edit": 0.12, "plan": 0.05})
        if "fastapi" in low or "python" in low or "pytest" in low:
            p = self.class_conf
            return Answer(self.kind, "code_edit", p,
                          {"code_edit": p, "debug": 0.15, "plan": 0.05})
        if "make the sky warmer" in low:
            return Answer(self.kind, "chat", 0.62, {"chat": 0.62, "three_d": 0.25})
        # Bare "implement the plan" with no domain context looks like `plan`
        if "plan" in low:
            return Answer(self.kind, "plan", 0.70, {"plan": 0.70, "code_edit": 0.20})
        return Answer(self.kind, "chat", 0.85, {"chat": 0.85})


def _conductor(*, class_conf: float = 0.65) -> tuple[Conductor, list]:
    root = tempfile.mkdtemp(prefix="cond-plan-trans-")
    shipped.install_at(root)
    log: list = []
    cond = Conductor(root, state={}, journal=False,
                     factory=lambda kind, role, timeout: _DomainStage(kind, log,
                                                                      class_conf=class_conf))
    return cond, log


def _plan_packages(plan) -> list[str]:
    if not plan.block:
        return []
    return [p["name"] for p in plan.block.get("parts") or [] if p.get("kind") == "package"]


def test_plan_protocol_constants_match_chatd():
    assert signals.PLAN_MODE_RULE == chatd_plans.PLAN_RULE
    assert signals.PLAN_APPROVED == chatd_plans.APPROVED
    assert "plan" in schema.PHASE_CLASSES


def test_plan_mode_to_manual_implement_switches_to_three_d_and_keeps_domain():
    """Exact live trace repro: Plan Mode 3D voxel task -> 'implement the plan' (plan mode off) ->
    tool results -> follow-up. Must switch from `plan` to `three_d`, load 3D/coding/voxel packages,
    and keep `three_d` sticky afterward."""
    cond, log = _conductor(class_conf=0.65)
    hdrs = {"x-session-id": "chat-skyward-1"}
    task = ("Build a 3D WebGL2 voxel floating archipelago with procedural terrain chunks, "
            "custom GLSL lighting shaders, castle landmarks, and interactive orbit controls.")
    u1 = f"{task}\n\n{signals.PLAN_MODE_RULE}"
    a1 = "Here is the plan:\n1. Set up WebGL2 canvas\n2. Implement chunked voxel mesher\n3. Verify render"

    # Turn 1: Plan mode on -> classified as `plan`
    m1 = [{"role": "user", "content": u1}]
    p1 = cond.plan({"model": "TandemLLM", "messages": m1, "tools": TOOLS},
                   hdrs, client_kind="chat-app", chat=True, request_id="r1")
    assert p1.row["class_id"] == "plan"
    assert "everyday-core" in _plan_packages(p1)
    assert "threejs-scene" not in _plan_packages(p1)

    # Turn 1 tool round: stays `plan`
    m1_tool = m1 + [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "read_file", "arguments": '{"path":"README.md"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "empty workspace"},
    ]
    p1_tool = cond.plan({"model": "TandemLLM", "messages": m1_tool, "tools": TOOLS},
                        hdrs, client_kind="chat-app", chat=True, request_id="r1-tool")
    assert p1_tool.row["class_id"] == "plan"
    assert p1_tool.row["source"] == "sticky"

    # Turn 2: Plan mode turned off, user sends short "implement the plan"
    m2 = m1_tool + [
        {"role": "assistant", "content": a1},
        {"role": "user", "content": "implement the plan"},
    ]
    p2 = cond.plan({"model": "TandemLLM", "messages": m2, "tools": TOOLS},
                   hdrs, client_kind="chat-app", chat=True, request_id="r2")
    assert p2.row["class_id"] == "three_d", p2.row
    assert p2.row["kept"] is None, p2.row
    assert p2.row["extra"].get("plan_transition") == {"from": "plan", "prior_plan_mode": True}
    # Classifier must have seen the prior 3D task WITHOUT PLAN_MODE_RULE and WITHOUT leading
    # "implement the plan" bait, and `plan` must be excluded from classifier options.
    cls_entries = [e for e in log if "three_d" in e["options"]]
    assert "webgl2 voxel" in cls_entries[-1]["text"].lower()
    assert signals.PLAN_MODE_RULE not in cls_entries[-1]["text"]
    assert "implement the plan" not in cls_entries[-1]["text"].lower()
    assert "plan" not in cls_entries[-1]["options"]
    # Domain packages must load (3D core + coding + files-care + chosen voxel-worlds)
    pkgs = _plan_packages(p2)
    assert "threejs-scene" in pkgs, pkgs
    assert "coding" in pkgs, pkgs
    assert "files-care" in pkgs, pkgs
    assert "voxel-worlds" in pkgs, pkgs
    assert "everyday-core" not in pkgs, pkgs

    # Turn 2 tool round: stays `three_d` across implementation steps
    m2_tool = m2 + [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c2", "type": "function",
             "function": {"name": "write_file",
                          "arguments": '{"path":"index.html","content":"<canvas></canvas>"}'}}]},
        {"role": "tool", "tool_call_id": "c2", "content": "wrote /workspace/index.html"},
    ]
    p2_tool = cond.plan({"model": "TandemLLM", "messages": m2_tool, "tools": TOOLS},
                        hdrs, client_kind="chat-app", chat=True, request_id="r2-tool")
    assert p2_tool.row["class_id"] == "three_d"
    assert p2_tool.row["source"] == "sticky"

    # Turn 3: Normal follow-up during implementation keeps stickiness (`below_switch` holds `three_d`)
    m3 = m2_tool + [
        {"role": "assistant", "content": "Built initial scene."},
        {"role": "user", "content": "make the sky warmer"},
    ]
    p3 = cond.plan({"model": "TandemLLM", "messages": m3, "tools": TOOLS},
                   hdrs, client_kind="chat-app", chat=True, request_id="r3")
    assert p3.row["class_id"] == "three_d", p3.row
    assert p3.row["kept"] == "below_switch", p3.row


def test_plan_mode_to_approve_button_switches_to_code_edit():
    cond, _ = _conductor(class_conf=0.62)
    hdrs = {"x-session-id": "chat-api-1"}
    spec = "Build a Python FastAPI service with SQLite persistence and a full pytest test suite."
    m1 = [{"role": "user", "content": f"{spec}\n\n{signals.PLAN_MODE_RULE}"}]
    p1 = cond.plan({"model": "TandemLLM", "messages": m1, "tools": TOOLS},
                   hdrs, client_kind="chat-app", chat=True, request_id="a1")
    assert p1.row["class_id"] == "plan"

    approve_msg = (f"{signals.PLAN_APPROVED}\n\n"
                   "Your todo list (keep it current with todo_write):\n"
                   "[ ] Create app.py\n[ ] Add pytest suite")
    m2 = m1 + [
        {"role": "assistant", "content": "1. Create app.py\n2. Add pytest suite"},
        {"role": "user", "content": approve_msg},
    ]
    p2 = cond.plan({"model": "TandemLLM", "messages": m2, "tools": TOOLS},
                   hdrs, client_kind="chat-app", chat=True, request_id="a2")
    assert p2.row["class_id"] == "code_edit", p2.row
    pkgs = _plan_packages(p2)
    assert "coding" in pkgs and "files-care" in pkgs, pkgs
    assert "everyday-core" not in pkgs, pkgs


def test_plan_mode_still_on_stays_in_plan_then_recovers_all_plan_turns():
    cond, log = _conductor(class_conf=0.65)
    hdrs = {"x-session-id": "chat-multi-plan"}
    m1 = [{"role": "user",
           "content": f"Build a 3D WebGL2 voxel archipelago.\n\n{signals.PLAN_MODE_RULE}"}]
    p1 = cond.plan({"model": "TandemLLM", "messages": m1, "tools": TOOLS},
                   hdrs, client_kind="chat-app", chat=True, request_id="mp1")
    assert p1.row["class_id"] == "plan"

    # Turn 2: plan mode STILL on -> stays `plan`, no plan_transition
    m2 = m1 + [
        {"role": "assistant", "content": "1. Terrain\n2. Lighting"},
        {"role": "user",
         "content": f"Also add stone bridges between islands.\n\n{signals.PLAN_MODE_RULE}"},
    ]
    p2 = cond.plan({"model": "TandemLLM", "messages": m2, "tools": TOOLS},
                   hdrs, client_kind="chat-app", chat=True, request_id="mp2")
    assert p2.row["class_id"] == "plan"
    assert "plan_transition" not in p2.row["extra"]

    # Turn 3: plan mode turned off -> recovers BOTH Turn 1 and Turn 2 without PLAN_MODE_RULE
    m3 = m2 + [
        {"role": "assistant", "content": "1. Terrain\n2. Stone bridges\n3. Lighting"},
        {"role": "user", "content": "proceed"},
    ]
    p3 = cond.plan({"model": "TandemLLM", "messages": m3, "tools": TOOLS},
                   hdrs, client_kind="chat-app", chat=True, request_id="mp3")
    assert p3.row["class_id"] == "three_d", p3.row
    cls_digests = [e["text"] for e in log if "three_d" in e["options"]]
    assert "voxel archipelago" in cls_digests[-1].lower()
    assert "stone bridges" in cls_digests[-1].lower()
    assert signals.PLAN_MODE_RULE not in cls_digests[-1]


def test_non_chatd_plan_followup_switches_or_stays_based_on_classifier():
    cond, _ = _conductor(class_conf=0.60)
    # Session A: non-chatd client plans a 3D scene, then says "go ahead"
    hdr_a = {"x-session-id": "owui-plan-a"}
    m1 = [{"role": "user", "content": "Please plan a 3D WebGL voxel island before coding."}]
    # Force Turn 1 into `plan` by simulating the model classifying Turn 1 as `plan`
    sess_a = cond.router.session("c:owui-plan-a")
    sess_a.cls, sess_a.conf, sess_a.source = "plan", 0.88, "qwen"
    m2 = m1 + [
        {"role": "assistant", "content": "1. Setup WebGL\n2. Generate voxels"},
        {"role": "user", "content": "go ahead"},
    ]
    p2 = cond.plan({"model": "TandemLLM", "messages": m2, "tools": TOOLS},
                   hdr_a, client_kind="chat-app", chat=True, request_id="na2")
    assert p2.row["class_id"] == "three_d", p2.row

    # Session B: user is still revising the plan -> classifier returns `plan` -> stays `plan`
    hdr_b = {"x-session-id": "owui-plan-b"}
    sess_b = cond.router.session("c:owui-plan-b")
    sess_b.cls, sess_b.conf, sess_b.source = "plan", 0.88, "qwen"
    mb2 = m1 + [
        {"role": "assistant", "content": "1. Setup WebGL\n2. Generate voxels"},
        {"role": "user", "content": "Wait, also add audio to the plan before building."},
    ]
    pb2 = cond.plan({"model": "TandemLLM", "messages": mb2, "tools": TOOLS},
                    hdr_b, client_kind="chat-app", chat=True, request_id="nb2")
    assert pb2.row["class_id"] == "plan", pb2.row


def test_below_build_wins_when_leaving_plan_and_cache_isolates_tasks():
    # Below accept=0.45 with margin >= 0.1 (0.40 vs 0.18 -> lead 0.22): _below_build picks domain.
    cond, _ = _conductor(class_conf=0.40)

    # Session 1: 3D voxel task -> "implement the plan"
    h1 = {"x-session-id": "chat-iso-3d"}
    m1 = [
        {"role": "user",
         "content": f"Build a 3D WebGL voxel world.\n\n{signals.PLAN_MODE_RULE}"},
    ]
    assert cond.plan({"model": "TandemLLM", "messages": m1, "tools": TOOLS},
                     h1, client_kind="chat-app", chat=True, request_id="i1").row["class_id"] == "plan"
    m1_go = m1 + [
        {"role": "assistant", "content": "1. Build voxel renderer"},
        {"role": "user", "content": "implement the plan"},
    ]
    p1 = cond.plan({"model": "TandemLLM", "messages": m1_go, "tools": TOOLS},
                   h1, client_kind="chat-app", chat=True, request_id="i1-go")
    assert p1.row["class_id"] == "three_d" and p1.row["kept"] == "below_build", p1.row

    # Session 2: Python FastAPI task -> EXACT SAME follow-up "implement the plan"
    # Must NOT hit Session 1's cached `three_d` answer!
    h2 = {"x-session-id": "chat-iso-py"}
    m2 = [
        {"role": "user",
         "content": f"Build a Python FastAPI server with pytest.\n\n{signals.PLAN_MODE_RULE}"},
    ]
    assert cond.plan({"model": "TandemLLM", "messages": m2, "tools": TOOLS},
                     h2, client_kind="chat-app", chat=True, request_id="i2").row["class_id"] == "plan"
    m2_go = m2 + [
        {"role": "assistant", "content": "1. Build FastAPI routes"},
        {"role": "user", "content": "implement the plan"},
    ]
    p2 = cond.plan({"model": "TandemLLM", "messages": m2_go, "tools": TOOLS},
                   h2, client_kind="chat-app", chat=True, request_id="i2-go")
    assert p2.row["class_id"] == "code_edit" and p2.row["kept"] == "below_build", p2.row


def test_plan_context_packing_and_restart_recovery():
    long_spec = ("Build Skyward Marches, a 3D WebGL2 voxel archipelago with procedural islands. "
                 + ("Details about terrain chunks, shaders, and lighting. " * 200))
    long_todos = (f"{signals.PLAN_APPROVED}\n\nYour todo list (keep it current with todo_write):\n"
                  + "\n".join(f"[ ] Step {i}: implement subsystem {i} with tests" for i in range(80)))
    body = {
        "model": "TandemLLM",
        "messages": [
            {"role": "user", "content": f"{long_spec}\n\n{signals.PLAN_MODE_RULE}"},
            {"role": "assistant", "content": "1. WebGL2 setup\n2. Voxels"},
            {"role": "user", "content": long_todos},
        ],
        "tools": TOOLS,
    }
    sh = signals.shape(body)
    assert sh.plan_mode is False
    assert sh.prior_plan_mode is True
    packed = signals.plan_context(body, sh, max_chars=2000)
    assert len(packed) <= 2050
    assert signals.PLAN_APPROVED not in packed
    assert "Your todo list" not in packed
    assert packed.startswith("Build Skyward Marches, a 3D WebGL2 voxel archipelago")
    assert signals.PLAN_MODE_RULE not in packed

    # When approval carries extra substantive instructions, prior task stays first and the extra
    # instruction is preserved after it.
    body_extra = copy.deepcopy(body)
    body_extra["messages"][-1]["content"] = (
        f"{signals.PLAN_APPROVED} Also add spatial WebAudio sound effects."
    )
    sh_extra = signals.shape(body_extra)
    packed_extra = signals.plan_context(body_extra, sh_extra, max_chars=2000)
    assert packed_extra.startswith("Build Skyward Marches, a 3D WebGL2 voxel archipelago")
    assert "spatial WebAudio sound effects" in packed_extra
    assert signals.PLAN_APPROVED not in packed_extra

    # Fresh Conductor (simulating server restart between planning and implementation):
    # sess.cls is None, but sh.prior_plan_mode recovers the prior task for "implement the plan".
    cond, _ = _conductor(class_conf=0.65)
    restart_body = {
        "model": "TandemLLM",
        "messages": [
            {"role": "user", "content": f"{long_spec}\n\n{signals.PLAN_MODE_RULE}"},
            {"role": "assistant", "content": "1. WebGL2 setup\n2. Voxels"},
            {"role": "user", "content": "implement the plan"},
        ],
        "tools": TOOLS,
    }
    p = cond.plan(restart_body, {"x-session-id": "chat-after-restart"},
                  client_kind="chat-app", chat=True, request_id="rr1")
    assert p.row["class_id"] == "three_d", p.row


def test_chatd_plan_to_implement_clears_plan_markers_and_routes_to_three_d():
    """End-to-end check: chatd emits PLAN_RULE on Turn 1 (plan_mode=True), drops it and
    plan_budget on Turn 2 (both manual 'implement the plan' and Approve), and Conductor routes
    the resulting chatd requests from `plan` -> `three_d` -> `three_d` (tool results)."""
    c = chat_with_sandbox()
    try:
        cid = c.new()
        c.ok("PATCH", f"/conversations/{cid}/settings", {"plan_mode": True})
        spec = ("Build a 3D WebGL2 voxel archipelago with procedural terrain and orbit controls. "
                "FAKE_SAY Plan:\\n1. Setup WebGL2\\n2. Add voxels")
        c.send(cid, spec)
        c.wait_idle(cid, 20)

        # Turn off plan mode manually and send "implement the plan" with a tool call
        c.ok("PATCH", f"/conversations/{cid}/settings", {"plan_mode": False})
        c.send(cid, "implement the plan "
               + calls(("write_file", {"path": "index.html", "content": "<canvas></canvas>"})))
        c.wait_idle(cid, 20)

        reqs = requests(c)
        assert len(reqs) >= 3, len(reqs)
        req_plan, req_impl_1, req_impl_tool = reqs[0], reqs[1], reqs[2]

        # chatd must NOT leak PLAN_RULE or max_reasoning_tokens onto Turn 2
        assert chatd_plans.PLAN_RULE in req_plan["messages"][-1]["content"]
        assert chatd_plans.PLAN_RULE not in req_impl_1["messages"][-1]["content"]
        assert "max_reasoning_tokens" not in req_impl_1

        # Replay the exact chatd request sequence through Conductor
        cond, _ = _conductor(class_conf=0.65)
        hdrs = {"x-session-id": f"chat-{cid}"}
        p1 = cond.plan(copy.deepcopy(req_plan), hdrs, client_kind="chat-app", chat=True, request_id="e1")
        p2 = cond.plan(copy.deepcopy(req_impl_1), hdrs, client_kind="chat-app", chat=True, request_id="e2")
        p3 = cond.plan(copy.deepcopy(req_impl_tool), hdrs, client_kind="chat-app", chat=True, request_id="e3")

        assert p1.row["class_id"] == "plan", p1.row
        assert p2.row["class_id"] == "three_d", p2.row
        pkgs = _plan_packages(p2)
        assert "threejs-scene" in pkgs and "coding" in pkgs and "voxel-worlds" in pkgs, pkgs
        assert p3.row["class_id"] == "three_d" and p3.row["source"] == "sticky", p3.row
    finally:
        c.close()

    # Also test the Approve button path end-to-end
    c2 = chat_with_sandbox()
    try:
        cid2 = c2.new()
        c2.ok("PATCH", f"/conversations/{cid2}/settings", {"plan_mode": True})
        c2.send(cid2, ("Build a 3D WebGL2 voxel archipelago with procedural terrain. "
                       "FAKE_SAY Plan:\\n1. Create WebGL2 canvas\\n2. Build voxel chunks"))
        c2.wait_idle(cid2, 20)
        c2.ok("POST", f"/conversations/{cid2}/plan/approve", {})
        c2.wait_idle(cid2, 20)

        reqs2 = requests(c2)
        assert len(reqs2) >= 2
        assert chatd_plans.PLAN_RULE in reqs2[0]["messages"][-1]["content"]
        assert chatd_plans.PLAN_RULE not in reqs2[1]["messages"][-1]["content"]
        assert reqs2[1]["messages"][-1]["content"].startswith(chatd_plans.APPROVED)

        cond2, _ = _conductor(class_conf=0.65)
        hdrs2 = {"x-session-id": f"chat-{cid2}"}
        q1 = cond2.plan(copy.deepcopy(reqs2[0]), hdrs2, client_kind="chat-app", chat=True, request_id="ap1")
        q2 = cond2.plan(copy.deepcopy(reqs2[1]), hdrs2, client_kind="chat-app", chat=True, request_id="ap2")
        assert q1.row["class_id"] == "plan", q1.row
        assert q2.row["class_id"] == "three_d", q2.row
        pkgs2 = _plan_packages(q2)
        assert "threejs-scene" in pkgs2 and "coding" in pkgs2 and "voxel-worlds" in pkgs2, pkgs2
    finally:
        c2.close()


# ---------------------------------------------------------------------- Astra review regressions
class _FailingStage:
    """Mock classifier stage that fails every call with a given StageError reason."""

    def __init__(self, kind: str, why: str):
        self.kind = kind
        self.why = why

    def state_chars(self) -> int:
        return 4000

    def choice(self, text: str, question: str, options: dict, max_chars=None):
        return Answer(self.kind, error=f"{self.kind}_{self.why}")


def test_cold_restart_on_tool_turn_after_plan_approval_recovers_domain():
    """MUST-FIX 1: Starting a fresh/restarted Conductor mid-implementation on a tool result turn
    (`sh.tool_turn == True`, cold session with no `sess.cls`) after plan approval must recover the
    prior task domain (`three_d` + `voxel-worlds`), never falling back to `plan`."""
    task = ("Build a 3D WebGL2 voxel archipelago with procedural terrain chunks, "
            "custom GLSL lighting shaders, and orbit controls.")
    m1 = [{"role": "user", "content": f"{task}\n\n{signals.PLAN_MODE_RULE}"}]
    m2 = m1 + [
        {"role": "assistant", "content": "1. Setup WebGL2\n2. Build voxel mesher"},
        {"role": "user", "content": signals.PLAN_APPROVED},
    ]
    m2_tool = m2 + [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "write_file",
                          "arguments": '{"path":"index.html","content":"<canvas></canvas>"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "wrote /workspace/index.html"},
    ]

    # Cold Conductor receives the tool turn right after approval
    cold1, log1 = _conductor(class_conf=0.65)
    p_tool = cold1.plan({"model": "TandemLLM", "messages": m2_tool, "tools": TOOLS},
                        {"x-session-id": "chat-cold-tool-1"},
                        client_kind="chat-app", chat=True, request_id="ct1")
    assert p_tool.row["class_id"] == "three_d", p_tool.row
    pkgs = _plan_packages(p_tool)
    assert "threejs-scene" in pkgs and "voxel-worlds" in pkgs, pkgs
    assert "everyday-core" not in pkgs, pkgs
    assert any("webgl2 voxel" in e["text"].lower() and signals.PLAN_MODE_RULE not in e["text"]
               for e in log1 if "three_d" in e["options"])

    # Cold Conductor even later, on Turn 3 "continue" + tool result (`sh.prior_plan_mode` is False
    # because Turn 2 had no PLAN_MODE_RULE, but `sh.has_prior_plan_mode` is True)
    m3_tool = m2_tool + [
        {"role": "assistant", "content": "Wrote initial canvas."},
        {"role": "user", "content": "continue"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c2", "type": "function",
             "function": {"name": "write_file",
                          "arguments": '{"path":"world.js","content":"export const W=1;"}'}}]},
        {"role": "tool", "tool_call_id": "c2", "content": "wrote /workspace/world.js"},
    ]
    sh3 = signals.shape({"messages": m3_tool, "tools": TOOLS})
    assert sh3.tool_turn is True
    assert sh3.prior_plan_mode is False
    assert sh3.has_prior_plan_mode is True

    cold2, _ = _conductor(class_conf=0.65)
    p_tool3 = cold2.plan({"model": "TandemLLM", "messages": m3_tool, "tools": TOOLS},
                         {"x-session-id": "chat-cold-tool-2"},
                         client_kind="chat-app", chat=True, request_id="ct2")
    assert p_tool3.row["class_id"] == "three_d", p_tool3.row
    assert "voxel-worlds" in _plan_packages(p_tool3)

    # Cold tool turn while STILL in plan mode stays `plan`
    m1_tool = m1 + [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "p1", "type": "function",
             "function": {"name": "read_file", "arguments": '{"path":"README.md"}'}}]},
        {"role": "tool", "tool_call_id": "p1", "content": "empty"},
    ]
    cold3, _ = _conductor(class_conf=0.65)
    p_still_plan = cold3.plan({"model": "TandemLLM", "messages": m1_tool, "tools": TOOLS},
                              {"x-session-id": "chat-cold-plan"},
                              client_kind="chat-app", chat=True, request_id="ct3")
    assert p_still_plan.row["class_id"] == "plan", p_still_plan.row


def test_all_classifier_errors_when_leaving_plan_fall_back_to_default_not_plan():
    """MUST-FIX 2: When leaving `plan` (`leaving_plan=True`) and every classifier stage errors
    (both hard unreachable and busy/timeout), fail_open must fall back to the profile's default
    class (`code_edit`), NEVER retaining `plan` and NEVER downgrading to `chat`."""
    for why in ("unreachable", "timeout"):
        root = tempfile.mkdtemp(prefix=f"cond-err-{why}-")
        shipped.install_at(root)
        fail = [False]
        log: list = []

        def make_stage(kind, role, timeout, _why=why, _fail=fail, _log=log):
            if _fail[0]:
                return _FailingStage(kind, _why)
            return _DomainStage(kind, _log, class_conf=0.65)

        cond = Conductor(root, state={}, journal=False, factory=make_stage)
        hdrs = {"x-session-id": f"chat-fail-{why}"}
        m1 = [{"role": "user",
               "content": f"Build a 3D WebGL2 voxel archipelago.\n\n{signals.PLAN_MODE_RULE}"}]
        p1 = cond.plan({"model": "TandemLLM", "messages": m1, "tools": TOOLS},
                       hdrs, client_kind="chat-app", chat=True, request_id=f"f1-{why}")
        assert p1.row["class_id"] == "plan", p1.row

        # Classifier fails completely on approval turn
        fail[0] = True
        m2 = m1 + [
            {"role": "assistant", "content": "1. Setup WebGL2\n2. Voxels"},
            {"role": "user", "content": signals.PLAN_APPROVED},
        ]
        p2 = cond.plan({"model": "TandemLLM", "messages": m2, "tools": TOOLS},
                       hdrs, client_kind="chat-app", chat=True, request_id=f"f2-{why}")
        assert p2.row["class_id"] == "code_edit", (why, p2.row)
        assert p2.row["source"] == "fallback", (why, p2.row)
        assert p2.row["kept"] == "fail_open", (why, p2.row)
        pkgs = _plan_packages(p2)
        assert "everyday-core" not in pkgs, (why, pkgs)
        assert "coding" in pkgs, (why, pkgs)

        # Non-plan session still retains its own domain on classifier failure (no regression)
        hdrs2 = {"x-session-id": f"chat-keep-{why}"}
        fail[0] = False
        q1 = cond.plan({"model": "TandemLLM",
                        "messages": [{"role": "user", "content": "Build a 3D WebGL2 voxel scene."}],
                        "tools": TOOLS},
                       hdrs2, client_kind="chat-app", chat=True, request_id=f"k1-{why}")
        assert q1.row["class_id"] == "three_d"
        fail[0] = True
        q2 = cond.plan({"model": "TandemLLM",
                        "messages": [
                            {"role": "user", "content": "Build a 3D WebGL2 voxel scene."},
                            {"role": "assistant", "content": "Done."},
                            {"role": "user", "content": "Now optimize the lighting."},
                        ],
                        "tools": TOOLS},
                       hdrs2, client_kind="chat-app", chat=True, request_id=f"k2-{why}")
        assert q2.row["class_id"] == "three_d", (why, q2.row)


def test_branched_prior_task_reroutes_and_invalidates_package_and_libsearch_caches():
    """MUST-FIX 3: Editing/branching Turn 1 while keeping the same approval text and `user_index`
    on the same session must NOT hit the stale sticky `user_hash`, must NOT reuse stale class-held
    packages (e.g. `voxel-worlds`), and must compute a distinct `task_hash` for libsearch."""
    cond, log = _conductor(class_conf=0.65)
    hdrs = {"x-session-id": "chat-branch-1"}

    # Branch A: 3D voxel archipelago -> approved -> three_d + voxel-worlds
    m1_a = [{"role": "user",
             "content": f"Build a 3D WebGL2 voxel archipelago.\n\n{signals.PLAN_MODE_RULE}"}]
    p1_a = cond.plan({"model": "TandemLLM", "messages": m1_a, "tools": TOOLS},
                     hdrs, client_kind="chat-app", chat=True, request_id="ba1")
    assert p1_a.row["class_id"] == "plan"

    m2_a = m1_a + [
        {"role": "assistant", "content": "1. Terrain\n2. Voxels"},
        {"role": "user", "content": signals.PLAN_APPROVED},
    ]
    p2_a = cond.plan({"model": "TandemLLM", "messages": m2_a, "tools": TOOLS},
                     hdrs, client_kind="chat-app", chat=True, request_id="ba2")
    assert p2_a.row["class_id"] == "three_d", p2_a.row
    assert "voxel-worlds" in _plan_packages(p2_a), _plan_packages(p2_a)

    # Seed a cached library search entry under Branch A's resolved key to verify Branch B does not
    # collide with it even though raw `sh.user_hash` is identical.
    sess = cond.router.session("c:chat-branch-1")
    sess.package_pick[("library", "message", "three_d", p2_a.task_hash)] = (["voxel-worlds"], "qwen")

    # Branch B (same domain `three_d`, DIFFERENT 3D task without voxels, same user_index=2 and
    # identical approval text "Carry out the approved plan."): must NOT reuse `voxel-worlds`!
    m2_b = [
        {"role": "user",
         "content": (f"Build a photorealistic 3D WebGL2 lakeside villa with water reflections.\n\n"
                     f"{signals.PLAN_MODE_RULE}")},
        {"role": "assistant", "content": "1. Water shader\n2. Villa architecture"},
        {"role": "user", "content": signals.PLAN_APPROVED},
    ]
    p2_b = cond.plan({"model": "TandemLLM", "messages": m2_b, "tools": TOOLS},
                     hdrs, client_kind="chat-app", chat=True, request_id="bb2")
    assert p2_b.row["class_id"] == "three_d", p2_b.row
    assert p2_b.row["source"] != "sticky", p2_b.row
    assert p2_b.task_hash != p2_a.task_hash
    pkgs_b = _plan_packages(p2_b)
    assert "threejs-scene" in pkgs_b, pkgs_b
    assert "voxel-worlds" not in pkgs_b, pkgs_b
    assert sess.package_pick.get(("library", "message", "three_d", p2_b.task_hash)) == ([], "none")

    # Branch C (different domain `code_edit`, same user_index=2 and identical approval text):
    # must NOT stay sticky in `three_d` and must load `coding` without `threejs-scene`!
    m2_c = [
        {"role": "user",
         "content": (f"Build a Python FastAPI service with SQLite and pytest.\n\n"
                     f"{signals.PLAN_MODE_RULE}")},
        {"role": "assistant", "content": "1. Create FastAPI app\n2. Write pytest tests"},
        {"role": "user", "content": signals.PLAN_APPROVED},
    ]
    p2_c = cond.plan({"model": "TandemLLM", "messages": m2_c, "tools": TOOLS},
                     hdrs, client_kind="chat-app", chat=True, request_id="bc2")
    assert p2_c.row["class_id"] == "code_edit", p2_c.row
    assert p2_c.row["source"] != "sticky", p2_c.row
    assert p2_c.task_hash != p2_b.task_hash
    pkgs_c = _plan_packages(p2_c)
    assert "coding" in pkgs_c and "threejs-scene" not in pkgs_c and "voxel-worlds" not in pkgs_c

    # Raw user hashes were identical across Branch A/B/C, while resolved task_hashes diverged
    sh_a = signals.shape({"messages": m2_a, "tools": TOOLS})
    sh_b = signals.shape({"messages": m2_b, "tools": TOOLS})
    sh_c = signals.shape({"messages": m2_c, "tools": TOOLS})
    assert sh_a.user_hash == sh_b.user_hash == sh_c.user_hash
    assert len({p2_a.task_hash, p2_b.task_hash, p2_c.task_hash}) == 3


def test_unrelated_new_request_after_plan_is_not_contaminated_by_plan_context():
    """P1 #7: `plan_context()` recovers prior task context for approvals/short follow-ups, but
    leaves brand-new self-contained requests (and explicit plan cancellations) uncontaminated
    while still allowing `leaving_plan` to exit `plan`."""
    # Positive follow-ups
    for msg in (
        signals.PLAN_APPROVED,
        f"{signals.PLAN_APPROVED}\n\nYour todo list (keep it current with todo_write):\n[ ] Step 1",
        "implement the plan",
        "go ahead",
        "proceed",
        "build it",
        "yes",
        "looks good, let's start",
        "start with step 1",
        "continue implementing",
        "implement step 2 from above",
    ):
        assert signals.is_plan_followup(msg) is True, msg

    # Self-contained unrelated requests & cancellations
    for msg in (
        "Write a Python FastAPI service with SQLite persistence and pytest tests.",
        "Explain how TCP BBR congestion control works in detail.",
        "Forget the plan, instead write a Python FastAPI service.",
        "Never mind the plan. Help me debug a segfault in C.",
        "What is the capital of Norway?",
    ):
        assert signals.is_plan_followup(msg) is False, msg

    # Conductor integration: Turn 1 planned a 3D voxel world; Turn 2 (plan mode off) asks a
    # brand-new unrelated Python FastAPI question. Must classify as `code_edit` with ZERO voxel
    # context leaked into the classifier digest.
    cond, log = _conductor(class_conf=0.65)
    hdrs = {"x-session-id": "chat-new-topic"}
    m1 = [{"role": "user",
           "content": f"Build a 3D WebGL2 voxel archipelago.\n\n{signals.PLAN_MODE_RULE}"}]
    p1 = cond.plan({"model": "TandemLLM", "messages": m1, "tools": TOOLS},
                   hdrs, client_kind="chat-app", chat=True, request_id="nt1")
    assert p1.row["class_id"] == "plan"

    new_req = "Write a Python FastAPI service with SQLite persistence and a full pytest suite."
    m2 = m1 + [
        {"role": "assistant", "content": "1. Setup WebGL2\n2. Build voxel chunks"},
        {"role": "user", "content": new_req},
    ]
    sh2 = signals.shape({"messages": m2, "tools": TOOLS})
    assert signals.plan_context({"messages": m2, "tools": TOOLS}, sh2) == new_req

    p2 = cond.plan({"model": "TandemLLM", "messages": m2, "tools": TOOLS},
                   hdrs, client_kind="chat-app", chat=True, request_id="nt2")
    assert p2.row["class_id"] == "code_edit", p2.row
    assert "plan_transition" not in p2.row["extra"]
    cls_digests = [e["text"] for e in log if "three_d" in e["options"]]
    assert "voxel" not in cls_digests[-1].lower()
    assert "fastapi" in cls_digests[-1].lower()
    pkgs = _plan_packages(p2)
    assert "coding" in pkgs and "threejs-scene" not in pkgs and "voxel-worlds" not in pkgs

    # Explicit cancellation ("Forget the plan, ...") also exits cleanly without contamination
    cond2, log2 = _conductor(class_conf=0.65)
    hdrs2 = {"x-session-id": "chat-cancel-plan"}
    cond2.plan({"model": "TandemLLM", "messages": m1, "tools": TOOLS},
               hdrs2, client_kind="chat-app", chat=True, request_id="cp1")
    cancel_req = "Forget the plan, instead build a Python FastAPI service with pytest."
    m2_cancel = m1 + [
        {"role": "assistant", "content": "1. Setup WebGL2\n2. Build voxel chunks"},
        {"role": "user", "content": cancel_req},
    ]
    p2c = cond2.plan({"model": "TandemLLM", "messages": m2_cancel, "tools": TOOLS},
                     hdrs2, client_kind="chat-app", chat=True, request_id="cp2")
    assert p2c.row["class_id"] == "code_edit", p2c.row
    cls_digests2 = [e["text"] for e in log2 if "three_d" in e["options"]]
    assert "voxel" not in cls_digests2[-1].lower()


def test_qwen_choice_frames_request_as_classification_data(monkeypatch):
    """Live Cascade-3 regression: Qwen.choice() must frame the user text inside `<request>...</request>`
    with explicit classify-only wording so instruction-following models with thinking off emit a
    choice id instead of fulfilling the prompt."""
    from tandemapp.conductor import classify

    seen: list[dict] = []

    def fake_post(url: str, body: dict, timeout: float, headers: dict | None = None) -> dict:
        seen.append({"url": url, "body": body, "headers": headers})
        return {
            "model": body["model"],
            "choices": [{
                "message": {"content": "three_d"},
                "logprobs": {"content": [{
                    "token": "three_d",
                    "logprob": -0.01,
                    "top_logprobs": [
                        {"token": "three_d", "logprob": -0.01},
                        {"token": "code_edit", "logprob": -5.0},
                    ],
                }]},
            }],
        }

    monkeypatch.setattr(classify, "_post", fake_post)
    q = classify.Qwen("http://127.0.0.1:8000", "TandemLLM")
    prompt = "Pick one id."
    req = "Build Skyward Marches, an interactive 3D Three.js voxel strategy game."
    ans = q.choice(req, prompt, {"three_d": "3D scenes", "code_edit": "code"})
    assert ans.error is None
    assert ans.label == "three_d"
    assert ans.confidence > 0.98
    assert len(seen) == 1
    body = seen[0]["body"]
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert body["structured_outputs"] == {"choice": ["three_d", "code_edit"]}
    user_msg = body["messages"][1]["content"]
    assert "Classify the following request (do not answer or fulfill it):" in user_msg
    assert f"<request>\n{req}\n</request>" in user_msg
    assert user_msg.endswith("\n\nMatching id:")


def test_plan_phase_exclusion_and_revision_distinction():
    """Executing a plan excludes `plan` from classifier options and isolates its cache key;
    revising a plan keeps `plan` selectable."""
    assert signals.is_plan_execution(signals.PLAN_APPROVED) is True
    assert signals.is_plan_execution("implement the plan") is True
    assert signals.is_plan_execution("go ahead, build it") is True
    assert signals.is_plan_execution("looks good, let's start") is True
    assert signals.is_plan_execution("Wait, also add audio to the plan before building.") is False
    assert signals.is_plan_execution("Revise the plan to use Postgres instead.") is False
    assert signals.is_plan_execution("Forget the plan, fix app.py instead.") is False

    # Verify cache isolation: Turn 1 (without PLAN_MODE_RULE) could be cached with `plan` in
    # options; Turn 2 approval on the same prompt text must re-query with `plan` excluded.
    cond, log = _conductor(class_conf=0.65)
    hdrs = {"x-session-id": "chat-phase-cache"}
    task = "Build a 3D WebGL2 voxel archipelago."
    # Force Turn 1 into `plan` via non-chatd session state and seed a stale `plan` cache entry
    # by classifying `task` with `exclude_phase=False` first via another session.
    sess = cond.router.session("c:chat-phase-cache")
    sess.cls, sess.conf, sess.source = "plan", 0.90, "qwen"
    m_exec = [
        {"role": "user", "content": task},
        {"role": "assistant", "content": "1. Setup WebGL2\n2. Voxels"},
        {"role": "user", "content": "go ahead, build it"},
    ]
    p_exec = cond.plan({"model": "TandemLLM", "messages": m_exec, "tools": TOOLS},
                       hdrs, client_kind="chat-app", chat=True, request_id="pe1")
    assert p_exec.row["class_id"] == "three_d", p_exec.row
    cls_entries = [e for e in log if "three_d" in e["options"]]
    assert "plan" not in cls_entries[-1]["options"]
    assert cls_entries[-1]["text"].strip().startswith(task)

    # Plan revision keeps `plan` in options
    hdrs_rev = {"x-session-id": "chat-phase-rev"}
    sess_rev = cond.router.session("c:chat-phase-rev")
    sess_rev.cls, sess_rev.conf, sess_rev.source = "plan", 0.90, "qwen"
    m_rev = [
        {"role": "user", "content": task},
        {"role": "assistant", "content": "1. Setup WebGL2\n2. Voxels"},
        {"role": "user", "content": "Wait, also add audio to the plan before building."},
    ]
    p_rev = cond.plan({"model": "TandemLLM", "messages": m_rev, "tools": TOOLS},
                      hdrs_rev, client_kind="chat-app", chat=True, request_id="pr1")
    assert p_rev.row["class_id"] == "plan", p_rev.row
    cls_entries_rev = [e for e in log if "three_d" in e["options"]]
    assert "plan" in cls_entries_rev[-1]["options"]


def test_astra_signoff_negations_revisions_and_cold_restart_revision():
    """Regressions for all three Astra 6.3 sign-off blockers:
    1. Negated/hold-off and plan-refining messages never trigger `is_plan_execution`.
    2. Non-chatd `plan -> revise -> implement` preserves the original task ahead of revisions and
       isolates distinct tasks in the classifier cache.
    3. Cold restart on a tool turn during a plan revision keeps `plan` selectable."""
    # 1. Negations, hold-offs, and plan refinements must NOT be treated as execution
    for non_exec in (
        "Do not implement the plan yet",
        "Don\u2019t implement the plan yet",
        "Do not continue implementing",
        "Don't build it yet, let's think more.",
        "Continue refining the plan",
        "Continue planning step 3",
        "Not ready to implement, let's review the architecture.",
        "Hold off on coding until we verify step 2.",
        "Revise the plan to include automated tests.",
        "Wait, also add audio to the plan before building.",
    ):
        assert signals.is_plan_execution(non_exec) is False, non_exec
        assert signals.is_plan_revision(non_exec) or signals.is_plan_hold(non_exec), non_exec

    # Standalone planning request ending in "before coding" is a hold, NOT a revision of an
    # earlier unrelated task.
    assert signals.is_plan_revision("Plan a Python FastAPI project with pytest before coding.") is False

    # Still positive for genuine execution / approval phrases
    for exec_msg in (
        signals.PLAN_APPROVED,
        "implement the plan",
        "go ahead, build it",
        "looks good, let's start",
        "looks good, let\u2019s start",
        "continue",
        "continue implementing",
        "continue building step 2",
        "proceed",
    ):
        assert signals.is_plan_execution(exec_msg) is True, exec_msg

    # Verify negated/refining turns keep `plan` in classifier options
    cond_neg, log_neg = _conductor(class_conf=0.65)
    for idx, msg in enumerate((
        "Do not implement the plan yet",
        "Don\u2019t implement the plan yet",
        "Do not continue implementing",
        "Continue refining the plan",
    )):
        sid = f"chat-neg-{idx}"
        sess = cond_neg.router.session("c:" + sid)
        sess.cls, sess.conf, sess.source = "plan", 0.90, "qwen"
        msgs = [
            {"role": "user", "content": "Please plan a 3D WebGL voxel island before coding."},
            {"role": "assistant", "content": "1. Setup WebGL2\n2. Voxels"},
            {"role": "user", "content": msg},
        ]
        before = len(log_neg)
        p_neg = cond_neg.plan({"model": "TandemLLM", "messages": msgs, "tools": TOOLS},
                              {"x-session-id": sid}, client_kind="chat-app", chat=True,
                              request_id=f"neg-{idx}")
        assert p_neg.row["class_id"] == "plan", (msg, p_neg.row)
        new_cls = [e for e in log_neg[before:] if "three_d" in e["options"]]
        if new_cls:
            assert "plan" in new_cls[-1]["options"], (msg, new_cls[-1])
        else:
            assert p_neg.row["source"] == "sticky" and p_neg.row["kept"] == "plan_hold"

    # 2. Non-chatd `plan -> revise -> implement` preserves original task + isolates cache, AND
    # a new planning task ("before coding") after an unrelated earlier task must NOT inherit it.
    cond_rev, _ = _conductor(class_conf=0.65)
    for sid, first_task, expected_cls in (
        ("chat-rev-3d", "Please plan a 3D WebGL voxel island before coding.", "three_d"),
        ("chat-rev-api", "Plan a Python FastAPI project with pytest before coding.", "code_edit"),
    ):
        sess = cond_rev.router.session("c:" + sid)
        sess.cls, sess.conf, sess.source = "plan", 0.90, "qwen"
        m_rev = [
            {"role": "user", "content": first_task},
            {"role": "assistant", "content": "1. Investigate.\n2. Implement."},
            {"role": "user", "content": "Revise the plan to include automated tests."},
        ]
        p_rev = cond_rev.plan({"model": "TandemLLM", "messages": m_rev, "tools": TOOLS},
                              {"x-session-id": sid}, client_kind="chat-app", chat=True,
                              request_id=f"{sid}-rev")
        assert p_rev.row["class_id"] == "plan", (sid, p_rev.row)
        m_impl = m_rev + [
            {"role": "assistant", "content": "Updated plan with automated tests."},
            {"role": "user", "content": "implement the plan"},
        ]
        p_impl = cond_rev.plan({"model": "TandemLLM", "messages": m_impl, "tools": TOOLS},
                               {"x-session-id": sid}, client_kind="chat-app", chat=True,
                               request_id=f"{sid}-impl")
        assert p_impl.row["class_id"] == expected_cls, (sid, p_impl.row)
        assert first_task in p_impl.task_text, (sid, p_impl.task_text)
        assert "Revise the plan to include automated tests." in p_impl.task_text
        assert p_impl.task_text.index(first_task) < p_impl.task_text.index("Revise the plan")
        assert not p_impl.row["stages"][0].get("cached", False), (sid, p_impl.row["stages"])

    # Earlier unrelated WebGL task followed by new FastAPI plan ("before coding") -> revise ->
    # implement must route to `code_edit` and MUST NOT inherit the earlier WebGL task.
    cond_sep, _ = _conductor(class_conf=0.65)
    sess_sep = cond_sep.router.session("c:chat-sep-plan")
    sess_sep.cls, sess_sep.conf, sess_sep.source = "plan", 0.90, "qwen"
    m_sep = [
        {"role": "user", "content": "Build a 3D WebGL voxel island."},
        {"role": "assistant", "content": "Done."},
        {"role": "user", "content": "Plan a Python FastAPI project with pytest before coding."},
        {"role": "assistant", "content": "1. Investigate.\n2. Implement."},
        {"role": "user", "content": "Revise the plan to include automated tests."},
        {"role": "assistant", "content": "Updated plan."},
        {"role": "user", "content": "implement the plan"},
    ]
    p_sep = cond_sep.plan({"model": "TandemLLM", "messages": m_sep, "tools": TOOLS},
                          {"x-session-id": "chat-sep-plan"}, client_kind="chat-app", chat=True,
                          request_id="sep-impl")
    assert p_sep.row["class_id"] == "code_edit", p_sep.row
    assert "webgl" not in p_sep.task_text.lower(), p_sep.task_text
    assert "fastapi" in p_sep.task_text.lower(), p_sep.task_text

    # 3. Cold restart on a tool turn during a plan revision OR after a historical approval that
    # was later superseded by a hold/plan question must keep `plan` selectable.
    cold_rev, log_cold = _conductor(class_conf=0.65)
    m_cold_rev_tool = [
        {"role": "user",
         "content": f"Build a 3D WebGL2 voxel archipelago.\n\n{signals.PLAN_MODE_RULE}"},
        {"role": "assistant", "content": "1. Setup WebGL2\n2. Voxels"},
        {"role": "user", "content": "Wait, also add audio to the plan before building."},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "read_file", "arguments": '{"path":"README.md"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "audio assets list"},
    ]
    p_cold_rev = cold_rev.plan({"model": "TandemLLM", "messages": m_cold_rev_tool, "tools": TOOLS},
                               {"x-session-id": "chat-cold-rev-tool"},
                               client_kind="chat-app", chat=True, request_id="crt1")
    assert p_cold_rev.row["class_id"] == "plan", p_cold_rev.row
    cls_entries_cold = [e for e in log_cold if "three_d" in e["options"]]
    assert "plan" in cls_entries_cold[-1]["options"], cls_entries_cold[-1]
    assert "wait, also add audio to the plan" in cls_entries_cold[-1]["text"].lower()

    # Historical approval superseded by "Do not implement the plan yet." -> "What risks should we
    # plan for?" + cold tool turn must keep `plan` selectable!
    cold_held, log_held = _conductor(class_conf=0.65)
    m_cold_held = [
        {"role": "user",
         "content": f"Build a 3D WebGL2 voxel archipelago.\n\n{signals.PLAN_MODE_RULE}"},
        {"role": "assistant", "content": "1. Setup WebGL2\n2. Voxels"},
        {"role": "user", "content": signals.PLAN_APPROVED},
        {"role": "assistant", "content": "Starting implementation."},
        {"role": "user", "content": "Do not implement the plan yet."},
        {"role": "assistant", "content": "Paused."},
        {"role": "user", "content": "What risks should we plan for?"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c2", "type": "function",
             "function": {"name": "read_file", "arguments": '{"path":"README.md"}'}}]},
        {"role": "tool", "tool_call_id": "c2", "content": "docs"},
    ]
    p_cold_held = cold_held.plan({"model": "TandemLLM", "messages": m_cold_held, "tools": TOOLS},
                                 {"x-session-id": "chat-cold-held-tool"},
                                 client_kind="chat-app", chat=True, request_id="cht1")
    assert p_cold_held.row["class_id"] == "plan", p_cold_held.row
    cls_entries_held = [e for e in log_held if "three_d" in e["options"]]
    assert "plan" in cls_entries_held[-1]["options"], cls_entries_held[-1]

    # 4. Standalone pure holds (including "Do not implement it yet.", "Do not carry out the
    # approved plan yet.", and "Don’t implement the plan just yet.") stay in `plan` during the
    # hold (never drifting to `chat`) and recover the original WebGL task on BOTH warm sessions
    # and cold restarts (both chatd and non-chatd).
    for hold_msg in (
        "Do not implement the plan yet.",
        "Don\u2019t implement the plan yet",
        "Do not carry out the approved plan yet.",
        "Don\u2019t implement the plan just yet.",
        "Do not implement it yet.",
    ):
        assert signals.is_pure_plan_hold(hold_msg) is True, hold_msg
        for use_plan_rule in (True, False):
            # Warm session
            cond_w, _ = _conductor(class_conf=0.65)
            sid_w = f"chat-hold-warm-{use_plan_rule}-{hash(hold_msg) & 0xffff}"
            u1_text = "Build a 3D WebGL2 voxel archipelago."
            if use_plan_rule:
                u1_text = f"{u1_text}\n\n{signals.PLAN_MODE_RULE}"
            else:
                sess_w = cond_w.router.session("c:" + sid_w)
                sess_w.cls, sess_w.conf, sess_w.source = "plan", 0.90, "qwen"
            m_hold = [
                {"role": "user", "content": u1_text},
                {"role": "assistant", "content": "1. Setup WebGL2\n2. Voxels"},
                {"role": "user", "content": hold_msg},
            ]
            if use_plan_rule:
                assert cond_w.plan({"model": "TandemLLM", "messages": [m_hold[0]], "tools": TOOLS},
                                   {"x-session-id": sid_w}, client_kind="chat-app", chat=True,
                                   request_id="hw0").row["class_id"] == "plan"
            p_h = cond_w.plan({"model": "TandemLLM", "messages": m_hold, "tools": TOOLS},
                              {"x-session-id": sid_w}, client_kind="chat-app", chat=True,
                              request_id="hw1")
            assert p_h.row["class_id"] == "plan", (hold_msg, use_plan_rule, p_h.row)
            m_resume = m_hold + [
                {"role": "assistant", "content": "Paused."},
                {"role": "user", "content": "implement the plan"},
            ]
            p_res = cond_w.plan({"model": "TandemLLM", "messages": m_resume, "tools": TOOLS},
                                {"x-session-id": sid_w}, client_kind="chat-app", chat=True,
                                request_id="hw2")
            assert p_res.row["class_id"] == "three_d", (hold_msg, use_plan_rule, p_res.row)
            assert "webgl2 voxel archipelago" in p_res.task_text.lower(), p_res.task_text
            assert hold_msg not in p_res.task_text, p_res.task_text
            pkgs_res = _plan_packages(p_res)
            assert "threejs-scene" in pkgs_res and "voxel-worlds" in pkgs_res, pkgs_res

            # Cold restart (BOTH chatd PLAN_MODE_RULE and non-chatd unmarked histories!)
            cond_c, _ = _conductor(class_conf=0.65)
            p_cres = cond_c.plan({"model": "TandemLLM", "messages": m_resume, "tools": TOOLS},
                                 {"x-session-id": sid_w + "-cold"},
                                 client_kind="chat-app", chat=True, request_id="hc2")
            assert p_cres.row["class_id"] == "three_d", (hold_msg, use_plan_rule, p_cres.row)
            assert "webgl2 voxel archipelago" in p_cres.task_text.lower(), p_cres.task_text
            assert hold_msg not in p_cres.task_text, p_cres.task_text
            pkgs_cres = _plan_packages(p_cres)
            assert "threejs-scene" in pkgs_cres and "voxel-worlds" in pkgs_cres, pkgs_cres

    # 5. Substantive new planning task that includes a hold clause ("Draft a Python FastAPI
    # migration plan. Do not implement it yet.") must NOT be treated as a pure hold and must NOT
    # inherit an earlier unrelated WebGL task, with or without an intermediate revision.
    req_subst = "Draft a Python FastAPI migration plan. Do not implement it yet."
    assert signals.is_pure_plan_hold(req_subst) is False
    for with_rev in (False, True):
        cond_s, _ = _conductor(class_conf=0.65)
        sid_s = f"chat-subst-hold-{with_rev}"
        sess_s = cond_s.router.session("c:" + sid_s)
        sess_s.cls, sess_s.conf, sess_s.source = "plan", 0.90, "qwen"
        m_s = [
            {"role": "user", "content": "Build a 3D WebGL2 voxel archipelago."},
            {"role": "assistant", "content": "Done."},
            {"role": "user", "content": req_subst},
            {"role": "assistant", "content": "1. Draft routes.\n2. Add tests."},
        ]
        if with_rev:
            m_s += [
                {"role": "user", "content": "Revise the plan to include automated tests."},
                {"role": "assistant", "content": "Updated plan."},
            ]
        m_s.append({"role": "user", "content": "implement the plan"})
        p_s = cond_s.plan({"model": "TandemLLM", "messages": m_s, "tools": TOOLS},
                          {"x-session-id": sid_s}, client_kind="chat-app", chat=True,
                          request_id=f"sh-{with_rev}")
        assert p_s.row["class_id"] == "code_edit", (with_rev, p_s.row)
        assert "fastapi" in p_s.task_text.lower(), (with_rev, p_s.task_text)
        assert "webgl" not in p_s.task_text.lower(), (with_rev, p_s.task_text)

    # 6. Unrelated request mentioning "approve" and "payment plan" must NOT trigger cold
    # non-chatd plan-execution recovery onto an earlier WebGL task.
    payment_req = "Build a Python FastAPI endpoint to approve a payment plan."
    assert signals.is_plan_execution(payment_req) is False
    assert signals.is_explicit_plan_execution(payment_req) is False
    cond_pay, _ = _conductor(class_conf=0.65)
    m_pay = [
        {"role": "user", "content": "Build a 3D WebGL2 voxel archipelago."},
        {"role": "assistant", "content": "Done."},
        {"role": "user", "content": payment_req},
    ]
    p_pay = cond_pay.plan({"model": "TandemLLM", "messages": m_pay, "tools": TOOLS},
                          {"x-session-id": "chat-cold-payment"},
                          client_kind="chat-app", chat=True, request_id="pay1")
    assert p_pay.row["class_id"] == "code_edit", p_pay.row
    assert "webgl" not in p_pay.task_text.lower(), p_pay.task_text
    assert "fastapi" in p_pay.task_text.lower(), p_pay.task_text


if __name__ == "__main__":
    from scriptmode import run
    run(globals())

