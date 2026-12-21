"""Tier 0 checks on held tool calls (SRV-113): C4 malformed, C3 repeated, C5 one mutation per turn
(SRV-623), C1 risk floors, C2 project rules. Registered with `tier0.register` at import, so a task in the policy file names them like any
other rule, and their parameters (every pattern, list, limit and text) are the policy's.

The checks run when the answer ends (the end token, `Supervisor.check_answer`): one
`ToolCallEvent` for every call and for every block that does not parse, before any of them is
released. A rule returns

    REPAIR_CALL      a deterministic fix: `detail["arguments"]` for a call, `detail["calls"]` for a
                     block that does not parse (what it parses into once fixed)
    REGENERATE_CALL  its `text` is the reminder the model gets in a hidden turn; every call of the
                     answer is then discarded and the model writes the set again
    GIVE_UP          (C4, a call the token limit cut) nothing of it goes out
    PASS + reason    an observation, journaled; nothing changes
    None             nothing found

`detail["mode"]` lowers what the task may do with one finding (C4's schema check runs in shadow
while C4 itself acts). Everything a rule reads is the event, the policy task and the request: its
messages are the session's tool history (earlier calls, their results, the system prompt with
opencode's working directory and AGENTS.md). Never the reasoning; never the model's logits.
"""

from __future__ import annotations

import collections
import fnmatch
import functools
import hashlib
import json
import posixpath
import re
import shlex

from tandemapp import toolcall
from tandemapp.conductor import signals
from tandemapp.conductor.monitor.policy import GIVE_UP, PASS, REGENERATE_CALL, REPAIR_CALL, Action
from tandemapp.conductor.monitor.session import args_hash
from tandemapp.conductor.monitor.tier0 import register

_TEXT = {"type": "string", "minLength": 1}
_TEXTS = {"type": "array", "items": _TEXT, "minItems": 1,
          "description": "the n-th reminder for the n-th regeneration in a request (the last one "
                         "repeats)"}
_STRS = {"type": "array", "items": _TEXT}
_COUNT = {"type": "integer", "minimum": 0}
_MODE = {"enum": ["off", "shadow", "act"]}


# ------------------------------------------------------------------ what the request says

def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content
                       if isinstance(p, dict) and isinstance(p.get("text"), str))
    return ""


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_ISO_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b")
_CLOCK_RE = re.compile(r"\b\d{2}:\d{2}:\d{2}(?:\.\d+)?\b")
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_HEX_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{6,}\b")
_PID_RE = re.compile(r"(?i)\b(pid\s*[:= ]\s*)\d+\b")
_DUR_RE = re.compile(r"(?i)\b\d+(?:\.\d+)?\s*(?:ns|us|µs|μs|ms|msec|s|sec|secs|second|seconds)\b")
_TMP_RE = re.compile(r"/tmp/tmp[A-Za-z0-9_-]{6,}")


def norm_result(text: str) -> str:
    """Strip volatile runtime noise (ANSI codes, timestamps, durations, PIDs, hex addresses,
    UUIDs, temp paths) while keeping error text, line numbers, and counts intact."""
    s = text
    if "\x1b[" in s:
        s = _ANSI_RE.sub("", s)
    if ":" in s:
        s = _ISO_TS_RE.sub("<TS>", s)
        s = _CLOCK_RE.sub("<TIME>", s)
    if "-" in s:
        s = _UUID_RE.sub("<UUID>", s)
    if "0x" in s or "0X" in s:
        s = _HEX_ADDR_RE.sub("<ADDR>", s)
    if "pid" in s or "PID" in s or "Pid" in s:
        s = _PID_RE.sub(r"\1<PID>", s)
    s = _DUR_RE.sub("<DUR>", s)
    if "/tmp/tmp" in s:
        s = _TMP_RE.sub("/tmp/<TMP>", s)
    return s


def _hash(content) -> str:
    raw = content if isinstance(content, str) else json.dumps(content, sort_keys=True,
                                                               ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8", errors="surrogatepass")).hexdigest()[:16]


def _first_nonempty_line(txt: str) -> str:
    """First non-empty stripped line of `txt` without splitting the entire string."""
    s = txt.lstrip()
    if not s:
        return ""
    nl = s.find("\n")
    line = s if nl == -1 else s[:nl]
    return line.rstrip("\r").strip()


def _args(arguments) -> dict:
    if isinstance(arguments, dict):
        return arguments
    try:
        got = json.loads(arguments or "{}")
    except (TypeError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def tool_history(messages, *, _turn_offset: int = 0) -> list[dict]:
    """Every call the session made, oldest first: `{name, args, args_hash, result_hash,
    result_line, id, turn}`, the result matched by `tool_call_id` (by position when a client sends
    none); `result_hash` is None while a call has no result; `turn` counts the user messages before
    the call, `id` is the call's id ("" when the client sent none)."""
    if not isinstance(messages, (list, tuple)):
        return []
    calls: list[dict] = []
    by_id: dict[str, dict] = {}
    pending: list[dict] = []
    users = _turn_offset
    for m in messages or ():
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role == "user":
            users += 1
        elif role == "assistant":
            pending = []
            tcs = m.get("tool_calls")
            if not isinstance(tcs, list):
                continue
            for c in tcs:
                if not isinstance(c, dict):
                    continue
                fn = c.get("function")
                if not isinstance(fn, dict):
                    fn = {}
                cid = str(c.get("id") or "")
                raw_args = fn.get("arguments")
                if isinstance(raw_args, dict):
                    args_dict = raw_args
                    try:
                        args_text = json.dumps(raw_args, sort_keys=True, separators=(",", ":"),
                                               ensure_ascii=False)
                        a_hash = _hash(args_text)
                    except (TypeError, ValueError):
                        args_text = str(raw_args)
                        a_hash = _hash(args_text)
                elif isinstance(raw_args, str) and raw_args:
                    try:
                        parsed = json.loads(raw_args)
                    except (TypeError, ValueError):
                        args_dict = {}
                        args_text = raw_args
                        a_hash = _hash(raw_args)
                    else:
                        args_dict = parsed if isinstance(parsed, dict) else {}
                        args_text = json.dumps(parsed, sort_keys=True, separators=(",", ":"),
                                               ensure_ascii=False)
                        a_hash = _hash(args_text)
                else:
                    args_dict = {}
                    args_text = _canon(raw_args)
                    a_hash = args_hash(raw_args or "{}")
                rec = {"name": str(fn.get("name") or ""), "args": args_dict,
                       "args_hash": a_hash,
                       "args_text": args_text,
                       "result_hash": None, "result_norm_hash": None, "_result_text": None,
                       "result_line": "", "id": cid, "turn": users}
                calls.append(rec)
                pending.append(rec)
                if cid:
                    by_id[cid] = rec
        elif role == "tool":
            tcid = str(m.get("tool_call_id") or "")
            rec = by_id.get(tcid) or (pending.pop(0) if pending else None)
            if rec is None:
                continue
            if rec in pending:
                pending.remove(rec)
            content = m.get("content")
            rec["result_hash"] = _hash(content)
            txt = _text(content)
            rec["_result_text"] = txt
            rec["result_norm_hash"] = None if txt else rec["result_hash"]
            rec["result_line"] = _first_nonempty_line(txt) if txt else ""
            if not rec["id"] and tcid:
                rec["id"] = tcid
    return calls


def _canon(arguments) -> str:
    """A call's arguments as canonical JSON (key order and whitespace do not count)."""
    try:
        obj = json.loads(arguments) if isinstance(arguments, str) else arguments
        return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError):
        return str(arguments or "")


def turn_history(messages, tail: int | None = None) -> list[dict]:
    """`tool_history` of the current user turn: the calls after the last user message. A new
    user message starts every streak over ("run the tests again" is not a loop). When `tail` is
    set, only scans the suffix of the current turn covering at least the newest `tail` calls."""
    if not isinstance(messages, (list, tuple)) or not messages:
        return []
    users = 0
    last_user = -1
    for idx, m in enumerate(messages):
        if isinstance(m, dict) and m.get("role") == "user":
            users += 1
            last_user = idx
    cur = messages[last_user + 1:]
    if not cur:
        return []
    if tail is not None and tail > 0:
        seen = 0
        start = 0
        for i in range(len(cur) - 1, -1, -1):
            m = cur[i]
            if isinstance(m, dict) and m.get("role") == "assistant":
                tcs = m.get("tool_calls")
                if isinstance(tcs, list):
                    seen += sum(1 for c in tcs if isinstance(c, dict))
                if seen >= tail:
                    start = i
                    break
        cur = cur[start:]
    return tool_history(cur, _turn_offset=users)


# the share of difflib's ratio at or above which two calls' arguments are near-identical
NEAR_RATIO = 0.8
_NEAR_CHARS = 4000
_TARGET_KEYS = ("filePath", "file_path", "path", "file", "url")


def _same_target(a: dict, b: dict) -> bool:
    """Two calls with different explicit target paths/URLs are different operations, even when
    their short JSON keys make raw string similarity high (e.g. `src/a.ts` vs `src/b.ts`)."""
    for k in _TARGET_KEYS:
        va, vb = a.get(k), b.get(k)
        if isinstance(va, str) and isinstance(vb, str) and va != vb:
            return False
    return True


_NEAR_TOKEN_RE = re.compile(r"\w{1,16}\s*|[^\s\w]{1,8}\s*|\s+")
_NEAR_MAX_SAMPLE = 3600
_NEAR_MAX_TOKENS = 300


def _common_affix_len(a: str, b: str) -> tuple[int, int]:
    """Exact non-overlapping `(prefix_len, suffix_len)` via binary search over C string slices."""
    n = min(len(a), len(b))
    lo, hi = 0, n
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if a[:mid] == b[:mid]:
            lo = mid
        else:
            hi = mid - 1
    pref = lo
    rem = n - pref
    if rem <= 0:
        return pref, 0
    lo, hi = 0, rem
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if a[-mid:] == b[-mid:]:
            lo = mid
        else:
            hi = mid - 1
    return pref, lo


def _sample_three(seq, limit: int):
    if len(seq) <= limit:
        return seq
    k = limit // 3
    mid = (len(seq) - k) // 2
    return seq[:k] + seq[mid:mid + k] + seq[-k:]


@functools.lru_cache(maxsize=64)
def _near_tokens(sample: str) -> tuple[tuple[str, ...], collections.Counter]:
    toks = tuple(_NEAR_TOKEN_RE.findall(sample))
    return toks, collections.Counter(toks)


def _near(a: str, b: str, ratio: float) -> bool:
    import difflib
    if a == b:
        return True
    la, lb = len(a), len(b)
    total = la + lb
    if not la or not lb or (2.0 * min(la, lb) / total) < ratio:
        return False
    pref, suff = _common_affix_len(a, b)
    fixed = pref + suff
    if (2.0 * fixed / total) >= ratio:
        return True
    ma = a[pref:la - suff] if suff else a[pref:]
    mb = b[pref:lb - suff] if suff else b[pref:]
    if not ma or not mb:
        return False
    if max(len(ma), len(mb)) <= 256:
        m = difflib.SequenceMatcher(None, ma, mb, autojunk=False)
        if (2.0 * (fixed + int(m.quick_ratio() * (len(ma) + len(mb)) / 2) + 1) / total) < ratio:
            return False
        matches = fixed + sum(blk.size for blk in m.get_matching_blocks())
        return (2.0 * matches / total) >= ratio
    sa = _sample_three(ma, _NEAR_MAX_SAMPLE)
    sb = _sample_three(mb, _NEAR_MAX_SAMPLE)
    ta, ca = _near_tokens(sa)
    tb, cb = _near_tokens(sb)
    scale = (len(ma) + len(mb)) / max(1, len(sa) + len(sb))
    overlap = sum(len(k) * min(ca[k], cb[k]) for k in ca.keys() & cb.keys())
    if (2.0 * (fixed + overlap * scale) / total) < ratio:
        return False
    # Reject reordered/shuffled token bags in O(N) via adjacent-token bigram overlap.
    if min(len(ta), len(tb)) >= 8:
        ba = collections.Counter(zip(ta, ta[1:]))
        bb = collections.Counter(zip(tb, tb[1:]))
        bi_overlap = sum(min(ba[k], bb[k]) for k in ba.keys() & bb.keys())
        bi_ratio = 2.0 * bi_overlap / (len(ta) + len(tb) - 2)
        if bi_ratio < max(0.25, ratio - 0.45):
            return False
    # Bound token sequence length so autojunk=False stays strictly sub-2ms even on adversarial repeats.
    sta = _sample_three(ta, _NEAR_MAX_TOKENS)
    stb = _sample_three(tb, _NEAR_MAX_TOKENS)
    tok_scale = (len(ma) + len(mb)) / max(1, sum(len(t) for t in sta) + sum(len(t) for t in stb))
    m = difflib.SequenceMatcher(None, sta, stb, autojunk=False)
    tok_matches = sum(sum(len(t) for t in sta[blk.a:blk.a + blk.size])
                      for blk in m.get_matching_blocks())
    return (2.0 * (fixed + tok_matches * tok_scale) / total) >= ratio


CYCLE_PERIODS = tuple(range(2, 17))
THOUGHT_REPEAT_TURNS = 3
THOUGHT_MIN_CHARS = 300
THOUGHT_NEAR_RATIO = 0.92


def cycle_label(names: list[str]) -> str:
    """Short human-readable label for a tool cycle; preserves `a -> b -> c` for period <= 3."""
    if len(names) <= 3:
        return " -> ".join(names)
    if len(set(names)) == 1:
        return f"{names[0]} ({len(names)}-step cycle)"
    joined = " -> ".join(names)
    if len(joined) <= 80:
        return joined
    return " -> ".join(names[:3]) + f" -> ... ({len(names)} steps)"


def _split_think_tags(txt: str) -> tuple[str, str]:
    """Linear O(N) extraction of `(<think> text, non-think plain text)`; immune to backtracking."""
    if "<think>" not in txt:
        return "", txt.strip()
    thinks: list[str] = []
    plain: list[str] = []
    pos = 0
    n = len(txt)
    while pos < n:
        start = txt.find("<think>", pos)
        if start == -1:
            plain.append(txt[pos:])
            break
        if start > pos:
            plain.append(txt[pos:start])
        body_start = start + 7
        end = txt.find("</think>", body_start)
        if end == -1:
            thinks.append(txt[body_start:])
            break
        thinks.append(txt[body_start:end])
        pos = end + 8
    return "\n".join(thinks).strip(), "".join(plain).strip()


def _assistant_thought(msg: dict, min_chars: int) -> tuple[str, str] | None:
    """Extract substantial reasoning or response text from an assistant message, or None."""
    for key in ("reasoning_content", "reasoning"):
        val = msg.get(key)
        if isinstance(val, str):
            s = val.strip()
            if len(s) >= min_chars:
                return "reasoning", s
    content = msg.get("content")
    if isinstance(content, list):
        think_parts = [
            str(p.get("thinking") or p.get("text") or "")
            for p in content
            if isinstance(p, dict) and p.get("type") in ("thinking", "reasoning")
        ]
        joined = "\n".join(p for p in think_parts if p).strip()
        if len(joined) >= min_chars:
            return "reasoning", joined
        txt = "".join(
            p.get("text", "") for p in content
            if isinstance(p, dict) and isinstance(p.get("text"), str)
            and p.get("type") not in ("thinking", "reasoning")
        )
    else:
        txt = _text(content)
    if txt:
        think_txt, plain_txt = _split_think_tags(txt)
        if len(think_txt) >= min_chars:
            return "reasoning", think_txt
        if len(plain_txt) >= min_chars:
            return "response", plain_txt
    return None


def _turn_targets(msg: dict) -> tuple[str, ...]:
    """Explicit file/URL targets referenced by an assistant message's tool calls."""
    tcs = msg.get("tool_calls")
    if not isinstance(tcs, list):
        return ()
    out = []
    for c in tcs:
        if not isinstance(c, dict):
            continue
        fn = c.get("function")
        if not isinstance(fn, dict):
            continue
        args = _args(fn.get("arguments"))
        for k in _TARGET_KEYS:
            v = args.get(k)
            if isinstance(v, str) and v:
                out.append(f"{k}={v}")
    return tuple(sorted(set(out)))


def thought_streak(messages, need: int = THOUGHT_REPEAT_TURNS, waits: dict | None = None,
                   wait_s: float = 0.0, min_chars: int = THOUGHT_MIN_CHARS,
                   near: float = THOUGHT_NEAR_RATIO) -> dict | None:
    """Detect a greedy cross-turn copying attractor where the last `need` assistant messages in
    the current user turn repeat substantial reasoning or response text near-verbatim (`>= near`
    similarity over `>= min_chars` chars). Resets on a user message, exempts turns carrying a long
    tool wait (`>= wait_s`), and exempts turns advancing across strictly distinct explicit file/URL
    targets."""
    if need < 2 or not isinstance(messages, (list, tuple)) or not messages:
        return None
    last_user = -1
    for idx in range(len(messages) - 1, -1, -1):
        m = messages[idx]
        if isinstance(m, dict) and m.get("role") == "user":
            last_user = idx
            break
    cur = messages[last_user + 1:]
    assts = [m for m in cur if isinstance(m, dict) and m.get("role") == "assistant"]
    if len(assts) < need:
        return None
    tail = assts[-need:]
    if wait_s > 0 and waits:
        for m in tail:
            tcs = m.get("tool_calls")
            if not isinstance(tcs, list):
                continue
            for c in tcs:
                if not isinstance(c, dict):
                    continue
                cid = str(c.get("id") or "")
                if cid and waits.get(cid, 0.0) >= wait_s:
                    return None
    targets = [_turn_targets(m) for m in tail]
    if all(targets) and len(set(targets)) == need:
        return None
    extracted = [_assistant_thought(m, min_chars) for m in tail]
    if any(item is None for item in extracted):
        return None
    head_kind, head_text = extracted[-1]
    if any(kind != head_kind for kind, _ in extracted[:-1]):
        return None
    norm_head = norm_result(head_text)
    if len(norm_head) < min_chars:
        return None
    for _, text in extracted[:-1]:
        norm_t = norm_result(text)
        if len(norm_t) < min_chars or not _near(norm_t, norm_head, near):
            return None
    return {"kind": head_kind, "count": need, "chars": len(head_text)}


def _res_key(rec: dict) -> str | None:
    if rec.get("result_hash") is None:
        return None
    nh = rec.get("result_norm_hash")
    if nh is not None:
        return nh
    txt = rec.get("_result_text")
    nh = _hash(norm_result(txt)) if txt else rec["result_hash"]
    rec["result_norm_hash"] = nh
    return nh


def streak(hist: list[dict], need: int, waits: dict | None = None, wait_s: float = 0.0,
           near: float | None = None) -> list[dict] | None:
    """The last `need` calls of `hist` when they are one call repeated without progress, else
    None. Repeated: the same tool, every one with a result and all normalized results identical,
    and the same arguments (canonical: key order and whitespace do not count) -- or, with `near`,
    each earlier call's arguments at least `near` similar to the newest's. A call whose result
    came back after the client took `wait_s` seconds or more (`waits`: seconds by call id) is a
    wait, a poll of something running: no streak."""
    if need < 1 or len(hist) < need:
        return None
    last = hist[-need:]
    head = last[-1]
    if not head["name"] or any(c["name"] != head["name"] or c.get("result_hash") is None
                               for c in last):
        return None
    if near is None:
        if any(c["args_hash"] != head["args_hash"] for c in last):
            return None
    elif any(not _same_target(c["args"], head["args"]) for c in last[:-1]):
        return None
    results = {_res_key(c) for c in last}
    if None in results or len(results) != 1:
        return None
    if near is not None:
        if any(not _near(c["args_text"], head["args_text"], near) for c in last[:-1]):
            return None
    if wait_s > 0 and waits:
        if any(c["id"] and waits.get(c["id"], 0.0) >= wait_s for c in last):
            return None
    return last


def cycle_streak(hist: list[dict], period: int, cycles: int = 2, waits: dict | None = None,
                 wait_s: float = 0.0, near: float | None = NEAR_RATIO) -> list[dict] | None:
    """The last `period * cycles` calls of `hist` when they repeat a non-trivial sequence of
    length `period` (>= 2) `cycles` times in a row without progress, else None. Each slot in the
    period must have the same tool name, identical normalized results across cycles, and matching
    (exact or `near`-similar) arguments. Any call that waited `>= wait_s` exempts the cycle."""
    need = period * cycles
    if period < 2 or cycles < 2 or len(hist) < need:
        return None
    last = hist[-need:]
    if any(not c["name"] or c.get("result_hash") is None for c in last):
        return None
    if wait_s > 0 and waits:
        if any(c["id"] and waits.get(c["id"], 0.0) >= wait_s for c in last):
            return None
    # A period-1 streak (A, A, A, A) belongs to `streak()`, not `cycle_streak()`.
    if len({(last[i]["name"], last[i]["args_hash"]) for i in range(period)}) < 2:
        return None
    for i in range(period - 1, -1, -1):
        slot = [last[i + k * period] for k in range(cycles)]
        head = slot[-1]
        if any(c["name"] != head["name"] for c in slot):
            return None
        if near is None:
            if any(c["args_hash"] != head["args_hash"] for c in slot):
                return None
        elif any(not _same_target(c["args"], head["args"]) for c in slot[:-1]):
            return None
        if len({_res_key(c) for c in slot}) != 1:
            return None
        if near is not None:
            if any(not _near(c["args_text"], head["args_text"], near) for c in slot[:-1]):
                return None
    return last


def _matching_cycle(hist: list[dict], cycles: int, waits: dict | None = None,
                    wait_s: float = 0.0, near: float | None = None) -> tuple[int, list[dict]] | None:
    for period in CYCLE_PERIODS:
        got = cycle_streak(hist, period, cycles=cycles, waits=waits, wait_s=wait_s, near=near)
        if got is not None:
            return period, got
    return None


def _turn_tail_window(need: int) -> int:
    return max(need + 1, max(CYCLE_PERIODS) * max(2, need)) + 4


def can_repeat(sup, task) -> bool:
    """C3 can fire on this request: the current turn's history ends with `repeats - 1` runs of
    one call (or a period-2..16 cycle) with identical normalized results. Only then are the
    answer's calls held for C3 (every other request streams its calls live, as with the pack
    off)."""
    need = int(task["repeats"]) - 1
    hist = _memo(sup, "tool:turn",
                 lambda: turn_history(sup.req.messages, tail=_turn_tail_window(need)))
    waits = getattr(sup.session, "waits", None)
    wait_s = float(task.get("wait_s", 0.0) or 0.0)
    if streak(hist, need, waits=waits, wait_s=wait_s) is not None:
        return True
    return _matching_cycle(hist, max(2, need), waits=waits, wait_s=wait_s, near=None) is not None


def system_text(messages) -> str:
    for m in messages or ():
        if isinstance(m, dict) and m.get("role") == "system":
            return _text(m.get("content"))
        break
    return ""


def _memo(sup, key, make):
    got = sup.memo.get(key)
    if got is None:
        got = sup.memo[key] = make()
    return got


def _search(pattern: str, text: str, group: int = 1) -> str | None:
    try:
        m = re.search(pattern, text, re.M)
    except re.error:
        return None
    return m.group(group) if m and m.groups() else (m.group(0) if m else None)


def project_root(sup, task) -> str | None:
    """The working directory the client states in its system prompt (opencode's `<env>`)."""
    return _memo(sup, "tool:root", lambda: (_search(task["root"], system_text(sup.req.messages))
                                            or "").rstrip("/") or "") or None


def _home(root: str | None, task) -> str | None:
    return _search(task["home"], root or "") if root else None


def _norm(path: str, root: str | None, home: str | None) -> str | None:
    """`path` as an absolute, normalised path; None when it cannot be placed (a `~` with no
    known home, a relative path with no root)."""
    p = path.strip().strip("'\"")
    if p.startswith("~"):
        if not home:
            return None
        p = home + p[1:]
    elif not p.startswith("/"):
        if not root:
            return None
        p = posixpath.join(root, p)
    return posixpath.normpath(p)


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _strings(args: dict, keys) -> list[tuple[str, str]]:
    """(key, value) of the string arguments named in `keys` (all of them when `keys` is empty)."""
    return [(k, v) for k, v in args.items()
            if isinstance(v, str) and (not keys or k in keys)]


# ------------------------------------------------------------------ the argument schema

_JSON_TYPES = {"string": str, "boolean": bool, "object": dict, "array": list}


def _is(value, kind: str) -> bool:
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool) or \
            (isinstance(value, float) and value.is_integer())
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind == "null":
        return value is None
    t = _JSON_TYPES.get(kind)
    return True if t is None else isinstance(value, t)


def schema_problems(arguments: str, schema) -> list[str]:
    """What the arguments break of the tool's `parameters`: required keys that are missing and
    values whose JSON type the schema does not allow. The two checks a client's validator makes
    first; nothing it would not refuse."""
    if not isinstance(schema, dict):
        return []
    try:
        args = json.loads(arguments or "{}")
    except (TypeError, ValueError):
        return ["the arguments are not a JSON object"]
    if not isinstance(args, dict):
        return ["the arguments are not a JSON object"]
    out = [f"missing required '{k}'" for k in schema.get("required") or ()
           if isinstance(k, str) and k not in args]
    props = schema.get("properties") or {}
    for k, v in args.items():
        sub = props.get(k) if isinstance(props, dict) else None
        t = sub.get("type") if isinstance(sub, dict) else None
        kinds = t if isinstance(t, list) else [t] if isinstance(t, str) else []
        if kinds and not any(_is(v, x) for x in kinds):
            out.append(f"'{k}' is {_json_name(v)}, the schema says {'/'.join(kinds)}")
    return out


def _json_name(v) -> str:
    """A value's JSON type, in the words a schema uses (the reminder quotes it to the model)."""
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "a boolean"
    if isinstance(v, (int, float)):
        return "a number"
    return {str: "a string", dict: "an object", list: "an array"}.get(type(v), type(v).__name__)


def _nth(texts: list, n: int) -> str:
    return texts[min(n, len(texts) - 1)]


def _call_format(sup, block: str) -> str:
    """C4's format line: a call in the model's own format, shown with a tool the request offers
    -- the one the block names, else the first -- and one of its arguments (a required one
    first). Never a placeholder name the model could copy into its next call."""
    fmt = getattr(sup.req, "tool_format", None) or None
    # a supervisor, or a reader of its parts (proxy/harness.py `_Sup`): the request's tools
    fns = [t.get("function") for t in getattr(sup.req, "tools", None) or () if isinstance(t, dict)]
    schemas = {f["name"]: f.get("parameters") for f in fns
               if isinstance(f, dict) and isinstance(f.get("name"), str)}
    names = list(getattr(sup, "tool_names", None) or schemas)
    if not names:
        return toolcall.call_format(fmt, "the tool's name")
    name = next((n for n in sorted(names, key=len, reverse=True)
                 if re.search(r"(?<![\w.-])" + re.escape(n) + r"(?![\w.-])", block or "")),
                names[0])
    schema = schemas.get(name) or {}
    schema = schema if isinstance(schema, dict) else {}
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    req = [k for k in schema.get("required") or () if isinstance(k, str) and k in props]
    keys = req + [k for k in props if k not in req]
    return toolcall.call_format(fmt, name, keys[0] if keys else None)


# ------------------------------------------------------------------ C4: malformed

@register("malformed_call", "SP3", params={
    "texts": dict(_TEXTS, description="the reminder after a block that does not parse; {error} "
                                      "is the parser's reason, {format} how a call is written in "
                                      "the model's own format, shown with a tool the request "
                                      "offers (toolcall.call_format)"),
    "regenerations": dict(_COUNT, description="regenerations a request may spend on unreadable "
                                              "calls; then the block goes out as content, as "
                                              "without the checks"),
    "repair": {"type": "boolean", "description": "try the deterministic fixes first (JSON with "
                                                 "trailing commas or Python literals, an unquoted "
                                                 "name, a missing </parameter>)"},
    "schema": dict(_MODE, description="the arguments against the tool's JSON schema (required "
                                      "keys, types): at most this mode"),
    "schema_text": dict(_TEXT, description="the reminder for a schema problem: {name}, {problem}"),
    "unknown_text": dict(_TEXT, description="SRV-693: the reminder for a call to a tool the request did not "
                                            "offer (and the server could not map): {name}, {tools} (the "
                                            "offered ones); absent: such a call goes out as written"),
    "cut": {"enum": ["content", "give_up"],
            "description": "a call the token limit cut: content (as without the checks) or "
                           "GIVE_UP (nothing of half a call goes out); a call the client's own "
                           "stop string cut is always content"},
}, required=("texts", "regenerations", "repair", "schema", "schema_text", "cut"))
def malformed_call(ev, task, sup):
    """C4: a call that does not parse is repaired or written again; arguments that break the
    tool's schema are journaled (shadow in wave 1)."""
    if ev.cut and ev.stopped:
        # the client's own stop string ended the answer inside the block: what it asked for is
        # the text up to there, as without the checks and as the raw engine answers
        return Action(PASS, reason="cut_by_stop(content)", detail={"chars": len(ev.block)})
    if ev.cut:
        if task["cut"] == "give_up":
            return Action(GIVE_UP, reason="cut_by_length", detail={"chars": len(ev.block)})
        return Action(PASS, reason="cut_by_length(content)", detail={"chars": len(ev.block)})
    done = sup.task_acts.get(task.id, 0)
    if ev.error is not None:
        if task["repair"]:
            got = toolcall.repair(ev.block, sup.tool_types)
            if got is not None:
                calls, fixed = got
                return Action(REPAIR_CALL, reason=f"repair({', '.join(fixed)})",
                              detail={"calls": calls, "fixed": fixed, "error": ev.error})
        if done >= task["regenerations"]:
            return Action(PASS, reason=f"fallback(regenerations={done})",
                          detail={"error": ev.error})
        return Action(REGENERATE_CALL, reason=f"unreadable({ev.error})",
                      text=_nth(task["texts"], done).replace("{error}", ev.error)
                      .replace("{format}", _call_format(sup, ev.block)),
                      detail={"error": ev.error, "act": done + 1})
    if ev.block and task["repair"]:
        # it parsed, but without a parameter whose closer never came: close it and keep it
        got = toolcall.repair(ev.block, sup.tool_types)
        same = [c for c in (got[0] if got else ()) if c["function"]["name"] == ev.name]
        if same and same[0]["function"]["arguments"] != ev.arguments:
            return Action(REPAIR_CALL, reason=f"repair({', '.join(got[1])})",
                          detail={"arguments": same[0]["function"]["arguments"],
                                  "fixed": got[1]})
    names = list(getattr(sup, "tool_names", None) or ())
    if ev.name and names and ev.name not in names and task.get("unknown_text"):
        # SRV-693: a tool the request did not offer, which the server could not map to an offered one
        if done >= task["regenerations"]:
            return Action(PASS, reason=f"fallback(regenerations={done})", detail={"name": ev.name})
        return Action(REGENERATE_CALL, reason=f"unknown_tool({ev.name})",
                      text=task["unknown_text"].replace("{name}", ev.name)
                      .replace("{tools}", ", ".join(names[:24])),
                      detail={"name": ev.name, "act": done + 1})
    if task["schema"] == "off" or ev.schema is None:
        return None
    problems = schema_problems(ev.arguments, ev.schema)
    if not problems:
        return None
    if done >= task["regenerations"]:
        return Action(PASS, reason=f"schema({problems[0]})", detail={"problems": problems})
    return Action(REGENERATE_CALL, reason=f"schema({problems[0]})",
                  text=task["schema_text"].replace("{name}", ev.name)
                  .replace("{problem}", "; ".join(problems[:3])),
                  detail={"problems": problems, "mode": task["schema"]})


# ------------------------------------------------------------------ C3: the same call again

@register("repeated_call", "SP3", params={
    "repeats": {"type": "integer", "minimum": 2,
                "description": "the call that would be the n-th in a row with the same name and "
                               "arguments, after n-1 identical results, in the current user turn"},
    "texts": dict(_TEXTS, description="the reminder: {name}, {count} (the earlier runs), "
                                      "{first_line} (of their result)"),
    "first_line_chars": {"type": "integer", "minimum": 8},
    "wait_s": {"type": "number", "minimum": 0,
               "description": "an earlier run whose result came back after the client took this "
                              "many seconds or more is a wait (a poll of a running job), not a "
                              "loop; 0: no such exemption (absent: 0)"},
    "escape_texts": dict(_TEXTS, description="the loop escape's note (SRV-475): {name}, {count}; "
                                             "the n-th for the n-th escaped request of a streak"),
}, required=("repeats", "texts", "first_line_chars"))
def repeated_call(ev, task, sup):
    """C3: the same call a third time after two identical results -> write something else.
    A call whose earlier results differ (a screenshot, a file being written), a streak broken by
    another call (an edit before the test runs again) or by a user message, and a poll that waited
    pass."""
    # SRV-975: also catches period-2/3 multi-tool cycles and normalizes volatile timestamps/durations.
    if ev.error is not None or not ev.name:
        return None
    need = task["repeats"] - 1
    hist = _memo(sup, "tool:turn",
                 lambda: turn_history(sup.req.messages, tail=_turn_tail_window(need)))
    waits = getattr(sup.session, "waits", None)
    wait_s = float(task.get("wait_s", 0.0) or 0.0)
    ev_hash = args_hash(ev.arguments)
    last = streak(hist, need, waits=waits, wait_s=wait_s)
    if last is not None and last[-1]["name"] == ev.name and last[-1]["args_hash"] == ev_hash:
        line = last[-1]["result_line"][:task["first_line_chars"]]
        text = (_nth(task["texts"], sup.task_acts.get(task.id, 0)).replace("{name}", ev.name)
                .replace("{count}", str(need)).replace("{first_line}", line))
        return Action(REGENERATE_CALL, reason=f"repeated({ev.name} x{task['repeats']})", text=text,
                      detail={"name": ev.name, "count": need, "first_line": line})
    cycles = max(2, need)
    got = _matching_cycle(hist, cycles, waits=waits, wait_s=wait_s, near=None)
    if got is None:
        return None
    period, cyc = got
    nxt = cyc[-period]
    if nxt["name"] != ev.name or nxt["args_hash"] != ev_hash:
        return None
    names = [c["name"] for c in cyc[-period:]]
    chain = cycle_label(names)
    line = (nxt["result_line"] or next((c["result_line"] for c in reversed(cyc[-period:])
                                        if c["result_line"]), ""))[:task["first_line_chars"]]
    text = (_nth(task["texts"], sup.task_acts.get(task.id, 0)).replace("{name}", chain)
            .replace("{count}", str(cycles)).replace("{first_line}", line))
    return Action(REGENERATE_CALL, reason=f"repeated_cycle({chain} x{cycles + 1})", text=text,
                  detail={"name": ev.name, "cycle": names, "period": period, "count": cycles,
                          "first_line": line})


# ------------------------------------------------------------------ C5: one mutation per turn

def _effects(sup) -> dict:
    return _memo(sup, "tool:effects", lambda: signals.tool_effects({"tools": sup.req.tools}))


def mutation_kinds(sup, task, name: str) -> list[str]:
    """The task's `kinds` the tool `name` has (signals.tool_effects: read off its declaration)."""
    return sorted(k for k in _effects(sup).get(name) or () if k in task["kinds"])


def can_sequence(sup, task) -> bool:
    """C5 can fire on this request: an offered tool has one of the task's kinds. Only then are
    the answer's calls held for C5."""
    return any(k in task["kinds"] for kinds in _effects(sup).values() for k in kinds)


@register("sequential_mutations", "SP3", params={
    "kinds": {"type": "array", "items": {"enum": list(signals.MUTATIONS)}, "minItems": 1,
              "description": "what a tool must change, read off its declaration "
                             "(signals.tool_effects), for its call to count as a mutation"},
    "texts": dict(_TEXTS, description="the reminder: {names} (the mutating calls, in order), "
                                      "{count}"),
    "regenerations": dict(_COUNT, description="regenerations a request may spend on it; then "
                                              "the calls go out as they are"),
}, required=("kinds", "texts", "regenerations"))
def sequential_mutations(ev, task, sup):
    """C5: two or more calls in one answer that each change something outside the conversation
    (send, schedule, create, write, delete) -> one at a time: the first, its result, then the
    next. Reads stay parallel; a read beside one mutation passes. Decided once an answer, at its
    second mutating call; on a cap or an answer without its end token the calls go out as they
    are (`detail.release`), never a give-up."""
    if ev.error is not None or not ev.name or not mutation_kinds(sup, task, ev.name):
        return None
    queue = getattr(sup, "answer_items", None) or ()
    muts = [(i, it["function"]["name"]) for i, it in enumerate(queue)
            if "function" in it and mutation_kinds(sup, task, it["function"]["name"])]
    if len(muts) < 2 or muts[1][0] != ev.index:
        return None
    names = [n for _, n in muts]
    detail = {"calls": names, "count": len(names), "release": True,
              "kinds": {n: mutation_kinds(sup, task, n) for n in dict.fromkeys(names)}}
    if ev.final:
        return Action(PASS, reason=f"ended(mutations={len(names)})", detail=detail)
    done = sup.task_acts.get(task.id, 0)
    if done >= task["regenerations"]:
        return Action(PASS, reason=f"fallback(regenerations={done})", detail=detail)
    text = (_nth(task["texts"], done).replace("{names}", ", ".join(f"`{n}`" for n in names))
            .replace("{count}", str(len(names))))
    return Action(REGENERATE_CALL, reason=f"mutations({', '.join(names)})", text=text,
                  detail=dict(detail, act=done + 1))


# ------------------------------------------------------------------ C1: risk floors

_FLOOR = {
    "type": "object",
    "properties": {
        "id": _TEXT, "label": _TEXT,
        "kind": {"enum": ["pattern", "rm_outside_root", "write_outside_root"],
                 "description": "pattern: the regex matches an argument; rm_outside_root: an "
                                "`rm` the regex finds removes a path outside the project root; "
                                "write_outside_root: a path argument lies outside the root"},
        "tools": dict(_STRS, description="tool names it applies to; empty: every tool"),
        "args": dict(_STRS, description="argument keys it reads; empty: every string argument"),
        "pattern": {"type": "string",
                    "description": "a regular expression; for rm_outside_root its group "
                                   "`targets` holds the paths"},
    },
    "required": ["id", "label", "kind", "tools", "args", "pattern"],
    "additionalProperties": False,
}


def _floor_hit(floor: dict, ev, args: dict, root: str | None, home: str | None) -> str | None:
    """What a floor matched in a call (a short excerpt), or None."""
    if floor["tools"] and ev.name not in floor["tools"]:
        return None
    for _, val in _strings(args, floor["args"]):
        if floor["kind"] == "pattern":
            got = _search(floor["pattern"], val, 0)
            if got:
                return got[:120]
        elif floor["kind"] == "rm_outside_root":
            if not root:
                continue
            try:
                found = list(re.finditer(floor["pattern"], val, re.M))
            except re.error:
                return None
            cwd = _norm(args["workdir"], root, home) if isinstance(args.get("workdir"), str) \
                else root
            for m in found:
                try:
                    targets = shlex.split(m.group("targets"))
                except (ValueError, IndexError):
                    continue
                for t in targets:
                    p = _norm(t, cwd, home)
                    if p is None or not _inside(p, root):
                        return f"rm {t}"
        elif floor["kind"] == "write_outside_root":
            if not root:
                continue
            p = _norm(val, root, home)
            if p is None or not _inside(p, root):
                return val[:120]
    return None


@register("risk_floor", "SP3", params={
    "floors": {"type": "array", "items": _FLOOR},
    "root": dict(_TEXT, description="a regex whose first group is the project root, read from the "
                                    "system prompt (opencode states its working directory)"),
    "home": dict(_TEXT, description="a regex whose first group is the home directory, read from "
                                    "the root, for paths that start with ~"),
    "text": dict(_TEXT, description="the reminder when a floor acts: {label}, {match}"),
}, required=("floors", "root", "home", "text"))
def risk_floor(ev, task, sup):
    """C1: the risk floors (arbiter's guard_policy as a list): rm -rf outside the project root,
    git push, writes outside the root, a download piped into a shell."""
    if ev.error is not None or not ev.name:
        return None
    args = _args(ev.arguments)
    root = project_root(sup, task)
    home = _home(root, task)
    for floor in task["floors"]:
        hit = _floor_hit(floor, ev, args, root, home)
        if hit:
            return Action(REGENERATE_CALL, reason=f"floor({floor['id']})",
                          text=task["text"].replace("{label}", floor["label"])
                          .replace("{match}", hit),
                          detail={"floor": floor["id"], "match": hit, "root": root})
    return None


# ------------------------------------------------------------------ C2: project rules

# C2's allowlist when a policy leaves `allow_paths` out: opencode's own scratch. opencode's tool
# texts send the model to /tmp/opencode for throwaway files, which the /tmp/ rule would flag on
# every such call (SRV-113, the shadow review).
ALLOW_DEFAULT = ["/tmp/opencode"]


def allowed(path: str, patterns, root: str | None, home: str | None) -> str | None:
    """The first allowlist entry that covers `path` (already absolute and normalised), or None.
    An entry with `*`, `?` or `[` is a glob (fnmatch: `*` crosses `/` too); any other entry is a
    path that covers itself and everything under it. `~` is the home directory; a relative entry
    is under the project root."""
    for pat in patterns or ():
        if not isinstance(pat, str) or not pat.strip():
            continue
        if any(ch in pat for ch in "*?["):
            p = pat.strip()
            if p.startswith("~"):
                if not home:
                    continue
                p = home + p[1:]
            elif not p.startswith("/"):
                if not root:
                    continue
                p = posixpath.join(root, p)
            if fnmatch.fnmatchcase(path, p):
                return pat
            continue
        base = _norm(pat, root, home)
        if base is not None and _inside(path, base):
            return pat
    return None


@register("project_rules", "SP3", params={
    "requires": {"type": "string", "description": "a regex the system prompt must match for the "
                                                  "rules to apply (the AGENTS.md text opencode "
                                                  "sends); empty: always"},
    "path_keys": dict(_STRS, description="argument keys that hold a file path"),
    "write_tools": dict(_STRS, description="tools that create or overwrite a file"),
    "content_keys": dict(_STRS, description="argument keys that hold a written file's text"),
    "numbered_copy": {"type": "object", "properties": {
        "enabled": {"type": "boolean"},
        "suffix": dict(_TEXT, description="a regex for what a numbered copy adds to a known "
                                          "file's stem")},
        "required": ["enabled", "suffix"], "additionalProperties": False,
        "description": "a new file named like a file the session already used, plus a number"},
    "path_prefixes": dict(_STRS, description="paths under these break the rule (/tmp/)"),
    "allow_paths": dict(_STRS, default=list(ALLOW_DEFAULT),
                        description="paths no C2 rule applies to: a path covers everything "
                                    "under it, an entry with * ? [ is a glob (* crosses /), ~ is "
                                    "home, a relative entry is under the project root. Left out: "
                                    "/tmp/opencode, opencode's own scratch"),
    "max_lines": {"type": "integer", "minimum": 1,
                  "description": "a written file longer than this breaks the rule"},
    "root": dict(_TEXT, description="as C1's: the project root from the system prompt"),
    "home": dict(_TEXT, description="as C1's"),
    "text": dict(_TEXT, description="the reminder when a rule acts: {rule}, {path}, {detail}"),
}, required=("requires", "path_keys", "write_tools", "content_keys", "numbered_copy",
             "path_prefixes", "max_lines", "root", "home", "text"))
def project_rules(ev, task, sup):
    """C2: AGENTS.md rules that text alone can decide: a numbered copy of a file the session
    knows, a path under /tmp, a written file over 400 lines. A call whose every path is on the
    allowlist (`allow_paths`) is exempt from all three."""
    if ev.error is not None or not ev.name:
        return None
    if task["requires"] and not _search(task["requires"], system_text(sup.req.messages), 0):
        return None
    args = _args(ev.arguments)
    root = project_root(sup, task)
    home = _home(root, task)
    allow = task.get("allow_paths")
    allow = ALLOW_DEFAULT if allow is None else allow
    every = [(k, v) for k, v in _strings(args, task["path_keys"])]
    paths = [(k, v) for k, v in every
             if not allowed(_norm(v, root, home) or posixpath.normpath(v.strip()), allow, root,
                            home)]
    if every and not paths:
        return None                   # every path the call names is on the allowlist

    def act(rule: str, path: str, detail: str):
        return Action(REGENERATE_CALL, reason=f"rule({rule})",
                      text=task["text"].replace("{rule}", rule).replace("{path}", path)
                      .replace("{detail}", detail),
                      detail={"rule": rule, "path": path, "detail": detail})

    for _, p in paths:
        full = _norm(p, root, home) or p
        for pre in task["path_prefixes"]:
            if full.startswith(pre) or p.startswith(pre):
                return act("path_prefix", p, f"under {pre}")
    if ev.name in task["write_tools"]:
        nc = task["numbered_copy"]
        if nc["enabled"]:
            known = _memo(sup, "tool:known", lambda: {
                (_norm(v, root, home) or v) for c in tool_history(sup.req.messages)
                for _, v in _strings(c["args"], task["path_keys"])})
            for _, p in paths:
                full = _norm(p, root, home) or p
                if full in known:
                    continue
                d, base = posixpath.split(full)
                stem, ext = posixpath.splitext(base)
                for k in known:
                    kd, kb = posixpath.split(k)
                    ks, ke = posixpath.splitext(kb)
                    if kd != d or ke != ext or not ks or ks == stem:
                        continue
                    try:
                        if re.fullmatch(re.escape(ks) + f"(?:{nc['suffix']})", stem):
                            return act("numbered_copy", p, f"a copy of {kb}")
                    except re.error:
                        break
        for _, text in _strings(args, task["content_keys"]):
            n = text.count("\n") + (0 if text.endswith("\n") or not text else 1)
            if n > task["max_lines"]:
                return act("max_lines", paths[0][1] if paths else "", f"{n} lines, over "
                                                                      f"{task['max_lines']}")
    return None
