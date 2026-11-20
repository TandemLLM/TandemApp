"""SRV-899: a thinking effort the caller sets, under the conductor (CPU).

The rule: an effort the caller sets is respected; with none set, the conductor's class decides.
Before SRV-899 a client's effort word under a profile that decides the effort was a ceiling on the
class's level (`chat`, `general`, `hermes`) or dropped (`coding`, `overnight`, `chat-app`): a Chat
request with an explicit `low` ran with 8,192 in force. `thinking.client_word: wins` makes the word
the turn's level, with the router's cap for it, on the profiles where a person picks the word
(`chat-app`, `chat`, `general`); the agent profiles keep their rule, because their clients send a
word the user did not pick. The size rule stays in shadow on every profile, `chat-app` included,
so a code task there still thinks at the class's xhigh.

The table: every shipped profile that decides the effort, two classes (`code_edit`, xhigh with no
cap and its sentence; `chat`, medium with 8,192 and no sentence) and every effort form (none, each
word, a number, thinking off). Each cell is the journal row's level, the plan's budget, its source,
the thinking switch, the budget the engine puts in force for it (`in_force`, a copy of the engine's
`routed()`, server/app.py) and the effort sentence that goes into the note. `TODAY` is the table
before SRV-899; `DESIGNED` holds the cells that change and nothing else.

  1  the table: every cell is TODAY's, except DESIGNED's            test_the_table
  2  DESIGNED changes only the designed cells, the words on chat-app, chat and general; each one
     differs from TODAY, and every cell without a word stays TODAY's
                                                                    test_only_the_designed_cells_change
  3  under `wins` the raise on a failed check and the raise after a stopped loop do not apply;
     under `ignore` they do, as before                             test_wins_takes_no_raise
  4  under `wins` the cap is the router's for the word, never the profile's own budget; a
     switch, a number beside a word and an effort decision in shadow stay as before
                                                                    test_wins_reads_only_a_word
  5  the schema takes `wins`, the shipped profiles carry their rule, the size rule in shadow
                                                                    test_the_profiles_rules
  6  a word on a class that turns thinking off (summarize): under `wins` the word's level thinks,
     under `ignore` the class's off stands                         test_wins_on_a_thinking_off_class
  7  a tool turn with its own level: under `wins` the word is the level and the row names it
     (`effort_source: client_word`, the tool turn's level kept beside the class's)
                                                                    test_wins_on_a_tool_turn
  8  chat-app with a switch (`reasoning.enabled`) and no word: the class's level in the row, as
     before; the engine holds it to the switch's cap now, as on chat and general
                                                                    test_wins_on_chat_app_leaves_*

EFFORT_TABLE=today runs test 1 against TODAY alone: on a checkout before SRV-899 it passes, which
proves the TODAY column was read off the code as it ran.

Run: python tests/test_effort_word.py
"""

from __future__ import annotations

import copy
import os
import sys
import tempfile
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tandemapp import thinking  # noqa: E402
from tandemapp.conductor import schema, shipped  # noqa: E402
from tandemapp.conductor.classify import Answer  # noqa: E402
from tandemapp.conductor.hook import Conductor  # noqa: E402
from tandemapp.conductor.router import Plan, Resolution, Router  # noqa: E402

TEXT = "Add a retry to the upload function in client.py"
LEVELS = thinking.caps(schema.SHIPPED_ROUTER["effort"]["levels"])
# the profiles that decide the effort, and what each did with a client's word before SRV-899
RULE = {"chat-app": "ignore", "coding": "ignore", "overnight": "ignore",
        "chat": "ceiling", "general": "ceiling", "hermes": "ceiling"}
WINS = ("chat-app", "chat", "general")
FORMS = {
    "none": {},
    "low": {"reasoning_effort": "low"},
    "medium": {"reasoning_effort": "medium"},
    "high": {"reasoning_effort": "high"},
    "xhigh": {"reasoning_effort": "xhigh"},
    "max": {"reasoning_effort": "max"},
    "number": {"max_reasoning_tokens": 512},
    "off": {"chat_template_kwargs": {"enable_thinking": False}},
}
WORDS = ("low", "medium", "high", "xhigh", "max")

# (level, plan budget, budget source, thinking, budget in force, effort sentence); in force None
# is thinking off, 0 no cap below the backstop
TODAY = {
    ("code_edit", "ceiling"): {
        "none": ("xhigh", None, "server", "on", 0, "xhigh"),
        "low": ("xhigh", None, "server", "on", 1024, "xhigh"),
        "medium": ("xhigh", None, "server", "on", 8192, "xhigh"),
        "high": ("xhigh", None, "server", "on", 16384, "xhigh"),
        "xhigh": ("xhigh", None, "server", "on", 0, "xhigh"),
        "max": ("xhigh", None, "server", "on", 0, "xhigh"),
        "number": ("xhigh", None, "client", "on", 512, "xhigh"),
        "off": ("xhigh", None, "client", "off_client", None, None),
    },
    ("code_edit", "ignore"): {
        "none": ("xhigh", None, "server", "on", 0, "xhigh"),
        "low": ("xhigh", None, "server", "on", 0, "xhigh"),
        "medium": ("xhigh", None, "server", "on", 0, "xhigh"),
        "high": ("xhigh", None, "server", "on", 0, "xhigh"),
        "xhigh": ("xhigh", None, "server", "on", 0, "xhigh"),
        "max": ("xhigh", None, "server", "on", 0, "xhigh"),
        "number": ("xhigh", None, "client", "on", 512, "xhigh"),
        "off": ("xhigh", None, "client", "off_client", None, None),
    },
    ("chat", "ceiling"): {
        "none": ("medium", 8192, "class", "on", 8192, None),
        "low": ("medium", 8192, "class", "on", 1024, None),
        "medium": ("medium", 8192, "class", "on", 8192, None),
        "high": ("medium", 8192, "class", "on", 8192, None),
        "xhigh": ("medium", 8192, "class", "on", 8192, None),
        "max": ("medium", 8192, "class", "on", 8192, None),
        "number": ("medium", None, "client", "on", 512, None),
        "off": ("medium", None, "client", "off_client", None, None),
    },
    ("chat", "ignore"): {
        "none": ("medium", 8192, "class", "on", 8192, None),
        "low": ("medium", 8192, "class", "on", 8192, None),
        "medium": ("medium", 8192, "class", "on", 8192, None),
        "high": ("medium", 8192, "class", "on", 8192, None),
        "xhigh": ("medium", 8192, "class", "on", 8192, None),
        "max": ("medium", 8192, "class", "on", 8192, None),
        "number": ("medium", None, "client", "on", 512, None),
        "off": ("medium", None, "client", "off_client", None, None),
    },
}

# the word's own level and the router's cap for it, the sentence left out
WORD_WINS = {
    "low": ("low", 1024, "client", "on", 1024, None),
    "medium": ("medium", 8192, "client", "on", 8192, None),
    "high": ("high", 16384, "client", "on", 16384, None),
    "xhigh": ("xhigh", None, "client", "on", 0, None),
    "max": ("xhigh", None, "client", "on", 0, None),
}
DESIGNED = {(p, c, w): WORD_WINS[w] for p in WINS for c in ("code_edit", "chat") for w in WORDS}


def in_force(plan, body: dict, server_budget: int = 0):
    """The reasoning budget the engine serves for this plan: a copy of server/app.py's `routed()`
    (TandemEngine, `budget` and `routed` in `_serve`), with no `--think-budget`. None: thinking
    off."""
    client = thinking.read(body, LEVELS)
    if client.off or plan.thinking_off:
        return None
    b = client.budget if client.asked else server_budget
    if client.asked and client.kind != "number" and plan.decides_effort:
        rb = plan.think_budget(server_budget)
        if plan.client_word == "ignore":
            return rb
        cw = int(client.budget or 0)
        return rb if not cw else cw if not rb else min(rb, cw)
    return plan.think_budget(b)


class _Stage:
    """A classifier stage that answers `cls` whenever it is an option."""

    def __init__(self, kind, cls):
        self.kind, self.cls = kind, cls

    def choice(self, text, question, options, max_chars=None):
        if self.cls in options:
            return Answer(self.kind, self.cls, 0.95, {self.cls: 0.95})
        return Answer(self.kind, error=f"{self.kind}_unreachable")

    def state_chars(self):
        return 4000


def conductor(cls: str) -> Conductor:
    """A new box's documents (ops/start.sh: shipped) with every stage answering `cls`."""
    root = tempfile.mkdtemp(prefix="cond-effort-")
    shipped.install_at(root)
    return Conductor(root, state={}, journal=False,
                     factory=lambda kind, role, timeout: _Stage(kind, cls))


def cell(cond, profile: str, form: str, sid: str) -> tuple:
    body = {"model": "TandemLLM", "messages": [{"role": "user", "content": TEXT}],
            **copy.deepcopy(FORMS[form])}
    plan = cond.plan(copy.deepcopy(body), {"X-Tandem-Profile": profile, "x-session-id": sid},
                     client_kind="other", request_id=sid, chat=True)
    assert plan.active and plan.res.profile == profile, (profile, plan.res.profile)
    row = plan.row
    note = next((p["name"] for p in (plan.block or {}).get("parts", ())
                 if p["kind"] == "effort"), None)
    return (row["effort"], plan.budget, row["budget_source"], row["thinking"],
            in_force(plan, body), note)


def expected(profile: str, cls: str, form: str) -> tuple:
    today = TODAY[(cls, RULE[profile])][form]
    if os.environ.get("EFFORT_TABLE") == "today":
        return today
    return DESIGNED.get((profile, cls, form), today)


def test_the_table():
    bad = []
    for cls in ("code_edit", "chat"):
        cond = conductor(cls)
        for profile in RULE:
            for form in FORMS:
                got = cell(cond, profile, form, f"{profile}-{cls}-{form}")
                want = expected(profile, cls, form)
                if got != want:
                    bad.append(f"{profile:9} {cls:9} {form:6} got {got} want {want}")
    assert not bad, "\n" + "\n".join(bad)


def test_only_the_designed_cells_change():
    words = {(p, c, w) for p in WINS for c in ("code_edit", "chat") for w in WORDS}
    assert set(DESIGNED) == words
    for (p, c, f), new in DESIGNED.items():
        assert new != TODAY[(c, RULE[p])][f], (p, c, f)
    # the agent profiles keep every cell
    assert not [k for k in DESIGNED if k[0] in ("coding", "overnight", "hermes")]


# ---------------------------------------------------------------------- `_effort` itself
def _plan(name: str, effort: str = "on", prof: dict | None = None) -> tuple:
    prof = copy.deepcopy(prof or schema.SHIPPED_PROFILES[name])
    plan = Plan(Resolution(name, 1, prof, "on", "header", name))
    plan.active = True
    plan.decisions = dict(prof["decisions"], effort=effort)
    return plan, prof, {"extra": {}}


def _effort(plan, prof, row, body, level="medium", results=()):
    sh = types.SimpleNamespace(results=list(results))
    Router.__new__(Router)._effort(plan, body, copy.deepcopy(schema.SHIPPED_ROUTER), prof, sh,
                                   level, row)


def test_wins_takes_no_raise():
    fail = [{"verdict": "FAIL"}]
    word = {"reasoning_effort": "low"}
    # a failed check: `coding` (ignore) raises the class's medium to high, as before
    plan, prof, row = _plan("coding")
    _effort(plan, prof, row, word, results=fail)
    assert (row["effort"], plan.budget, row["budget_source"]) == ("high", 16384, "class")
    # under `wins` the word's level stands
    plan, prof, row = _plan("chat-app")
    _effort(plan, prof, row, word, results=fail)
    assert (row["effort"], plan.budget, row["budget_source"]) == ("low", 1024, "client")
    assert row["extra"]["client_word"] == {"word": "low", "class_effort": "medium", "wins": True}
    assert plan.client_wins is True
    # the retry after a stopped loop: one level up under `ignore`, the word's level under `wins`
    plan, prof, row = _plan("coding")
    plan.argloop_retry = {"stops": 2, "identical": True, "name": "bash"}
    _effort(plan, prof, row, word)
    assert row["effort"] == "high" and plan.argloop_retry["effort"] == {"from": "medium",
                                                                        "to": "high"}
    plan, prof, row = _plan("chat-app")
    plan.argloop_retry = {"stops": 2, "identical": True, "name": "bash"}
    _effort(plan, prof, row, word)
    assert row["effort"] == "low" and plan.argloop_retry["effort"] == {
        "from": "low", "to": None, "blocked": "client word wins"}


def test_wins_reads_only_a_word():
    # the router's cap for the word, never the profile's own budget for that level
    prof = copy.deepcopy(schema.SHIPPED_PROFILES["chat"])
    prof["thinking"]["budgets"] = {"low": 512, "medium": 4096}
    plan, prof, row = _plan("chat", prof=prof)
    _effort(plan, prof, row, {"reasoning_effort": "low"})
    assert (row["effort"], plan.budget, row["budget_source"]) == ("low", 1024, "client")
    plan, prof, row = _plan("chat", prof=prof)
    _effort(plan, prof, row, {})
    assert (row["effort"], plan.budget, row["budget_source"]) == ("medium", 4096, "profile")
    # a switch is no word: the class's level, as before
    plan, prof, row = _plan("chat")
    _effort(plan, prof, row, {"reasoning": {"enabled": True}}, level="high")
    assert (row["effort"], plan.budget, row["budget_source"]) == ("high", 16384, "class")
    assert "client_word" not in row["extra"] and plan.client_wins is False
    # a number beside a word: the number, as before
    plan, prof, row = _plan("chat")
    _effort(plan, prof, row, {"reasoning_effort": "low", "max_reasoning_tokens": 300})
    assert (row["effort"], plan.budget, row["budget_source"]) == ("medium", None, "client")
    assert plan.client_wins is False
    # an effort decision in shadow decides nothing: the row and the shadow as before
    plan, prof, row = _plan("chat", effort="shadow")
    _effort(plan, prof, row, {"reasoning_effort": "low"})
    assert row["effort"] is None and plan.budget is None and plan.client_wins is False
    assert row["shadow"]["effort"]["effort"] == "medium"
    # thinking off with a word: the client's off, as before
    plan, prof, row = _plan("chat")
    _effort(plan, prof, row, {"reasoning_effort": "high",
                              "chat_template_kwargs": {"enable_thinking": False}})
    assert row["thinking"] == "off_client" and plan.client_wins is False


def test_wins_on_a_thinking_off_class():
    word = {"reasoning_effort": "low"}
    plan, prof, row = _plan("chat-app")
    _effort(plan, prof, row, word, level="off")
    assert (row["effort"], plan.budget, row["budget_source"], row["thinking"]) == \
        ("low", 1024, "client", "on")
    assert plan.thinking_off is False and plan.client_wins is True
    assert row["extra"]["client_word"] == {"word": "low", "class_effort": "off", "wins": True}
    # under `ignore` the class's off stands, as before
    plan, prof, row = _plan("coding")
    _effort(plan, prof, row, word, level="off")
    assert (row["effort"], plan.budget, row["thinking"]) == ("off", None, "off")
    assert plan.thinking_off is True and plan.client_wins is False


def test_wins_on_a_tool_turn():
    """The tool turn's level (`structural.tool_turn_effort`, here the profile's `low`) gives way to
    the word, and the row says so; without a word the tool turn's level stands, as before."""
    router = copy.deepcopy(schema.SHIPPED_ROUTER)
    sh = types.SimpleNamespace(results=[], tool_turn=True, compaction=False)
    policy = {"effort": "xhigh"}
    for name, body, want in (
            ("chat-app", {"reasoning_effort": "high"}, ("high", 16384, "client", "client_word")),
            ("chat-app", {}, ("low", 1024, "class", "tool_turn")),
            ("coding", {"reasoning_effort": "high"}, ("low", 1024, "class", "tool_turn"))):
        prof = copy.deepcopy(schema.SHIPPED_PROFILES[name])
        prof["thinking"]["tool_turn_effort"] = "low"
        plan, prof, row = _plan(name, prof=prof)
        level = Router._turn_level(plan, router, prof, sh, policy, row)
        assert level == "low" and row["extra"]["effort_source"] == "tool_turn", (name, row)
        Router.__new__(Router)._effort(plan, body, router, prof, sh, level, row)
        got = (row["effort"], plan.budget, row["budget_source"], row["extra"]["effort_source"])
        assert got == want, (name, body, got)
        assert row["extra"]["class_effort"] == "xhigh", row["extra"]
    assert row["extra"].get("client_word") is None
    prof = copy.deepcopy(schema.SHIPPED_PROFILES["chat-app"])
    prof["thinking"]["tool_turn_effort"] = "low"
    plan, prof, row = _plan("chat-app", prof=prof)
    level = Router._turn_level(plan, router, prof, sh, policy, row)
    Router.__new__(Router)._effort(plan, {"reasoning_effort": "high"}, router, prof, sh, level, row)
    assert row["extra"]["client_word"] == {"word": "high", "class_effort": "xhigh",
                                           "tool_turn_effort": "low", "wins": True}


def test_wins_on_chat_app_leaves_a_switch():
    """A switch is no word: the router's row is the class's, as before. The budget in force is the
    engine's `routed()`, which treats every rule but `ignore` as a ceiling: under chat-app's `wins`
    the switch's medium cap (8,192) holds the class's level down, as on chat and general, where
    under its old `ignore` it was the class's alone (16,384 for high, none for xhigh). chatd sends
    no switch (a word, thinking off or a number), so the Chat tab never meets this."""
    switch = {"reasoning": {"enabled": True}}
    for level, want, now, before in (("high", ("high", 16384, "class"), 8192, 16384),
                                     ("xhigh", ("xhigh", None, "server"), 8192, 0),
                                     ("medium", ("medium", 8192, "class"), 8192, 8192)):
        plan, prof, row = _plan("chat-app")
        _effort(plan, prof, row, switch, level=level)
        assert (row["effort"], plan.budget, row["budget_source"]) == want, (level, row)
        assert plan.client_wins is False and "client_word" not in row["extra"]
        assert "effort_source" not in row["extra"]
        assert in_force(plan, switch) == now, level
        old = copy.deepcopy(prof)
        old["thinking"]["client_word"] = "ignore"
        plan, old, row = _plan("chat-app", prof=old)
        _effort(plan, old, row, switch, level=level)
        assert (row["effort"], plan.budget, row["budget_source"]) == want, (level, row)
        assert in_force(plan, switch) == before, level


def test_the_profiles_rules():
    assert schema.CLIENT_WORDS == ("ceiling", "ignore", "wins")
    th = {n: schema.SHIPPED_PROFILES[n]["thinking"] for n in schema.SHIPPED_PROFILES}
    for n in WINS:
        assert th[n]["client_word"] == "wins", n
    for n in ("coding", "overnight"):
        assert th[n]["client_word"] == "ignore", n
    assert "client_word" not in th["hermes"]             # ceiling, the default
    for n in ("chat-app", "chat", "general", "coding", "overnight", "hermes"):
        assert th[n]["by_size"] == schema.BY_SIZE_DEFAULT, n
    assert schema.PROFILES["chat"]["thinking"]["client_word"] == "wins"
    for n in WINS:
        assert not schema.check("profiles", schema.SHIPPED_PROFILES[n], name=n,
                                router=schema.SHIPPED_ROUTER, packages=schema.SHIPPED_PACKAGES,
                                profiles=schema.SHIPPED_PROFILES), n
    bad = copy.deepcopy(schema.SHIPPED_PROFILES["chat"])
    bad["thinking"]["client_word"] = "always"
    assert schema.check("profiles", bad, name="chat", router=schema.SHIPPED_ROUTER,
                        packages=schema.SHIPPED_PACKAGES, profiles=schema.SHIPPED_PROFILES)


if __name__ == "__main__":
    only = ("test_the_table",) if os.environ.get("EFFORT_TABLE") == "today" else None
    passed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn) and (only is None or name in only):
            fn()
            print(f"  {name:64s} ok")
            passed += 1
    print(f"{passed} passed")
