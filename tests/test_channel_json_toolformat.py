"""Unit tests for TandemApp `channel_json` ToolFormat."""

from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from tandemapp import toolformats  # noqa: E402
from tandemapp.toolcall import ToolCallBuffer, call_format, diagnose, parse_tool_calls  # noqa: E402
from tandemapp.toolformats.channel_json import (  # noqa: E402
    INVOKE_TAG,
    MSG_CLOSE,
    MSG_OPEN,
    ChannelJsonCalls,
    channel_json_calls,
    rewrite_channel_json,
)

SAMPLE = (
    f"{MSG_OPEN}glob{INVOKE_TAG}"
    f'{{"name":"glob","args":{{"path":"/workspace","pattern":"*"}}}}'
    f"{MSG_CLOSE}"
    f"Let me check the workspace first."
)


def test_tandemapp_channel_json():
    fmt = toolformats.get("channel_json")
    assert fmt.name == "channel_json" and fmt.joins_documents is True
    rew = fmt.rewrite(SAMPLE, eos=True)
    content, calls = parse_tool_calls(rew, eos=True)
    assert content.strip() == "Let me check the workspace first.", repr(content)
    assert len(calls) == 1 and calls[0]["function"]["name"] == "glob"
    assert json.loads(calls[0]["function"]["arguments"]) == {"path": "/workspace", "pattern": "*"}

    # Raw args dict fallback when author is already set
    raw_calls = channel_json_calls("glob", '{"path": "/workspace", "pattern": "*"}')
    assert raw_calls == [{"name": "glob", "arguments": {"path": "/workspace", "pattern": "*"}}]

    # Incremental streaming invariance
    for step in (1, 3, 9, len(SAMPLE)):
        rw = ChannelJsonCalls()
        buf = ToolCallBuffer(names=["glob"], fmt="channel_json")
        out = ""
        for i in range(0, len(SAMPLE), step):
            out += "".join(buf.feed(rw.feed(SAMPLE[i:i + step])))
        out += "".join(buf.feed(rw.finish(eos=True)))
        left, _ = buf.finish(eos=True)
        out += left
        assert out.strip() == "Let me check the workspace first.", (step, out)
        assert [c["function"]["name"] for c in buf.calls] == ["glob"]

    assert "glob" in call_format("channel_json", "glob", "path")
    assert "malformed" in diagnose(f"glob{INVOKE_TAG}{{bad", "channel_json")

    rw = ChannelJsonCalls()
    assert rw.open_len() is None and rw.open_text() is None and rw.drop_open() is False
    assert rw.feed("Hi " + MSG_OPEN + "bash" + INVOKE_TAG + '{"name":"bash","args":{"command":"x') == "Hi "
    assert rw.open_len() == len("bash" + INVOKE_TAG + '{"name":"bash","args":{"command":"x')
    assert rw.open_text().startswith("bash" + INVOKE_TAG)
    assert rw.drop_open() is True
    assert rw.open_len() is None and rw.finish(eos=False) == ""


if __name__ == "__main__":
    test_tandemapp_channel_json()
    print("test_channel_json_toolformat (TandemApp): all passed")
