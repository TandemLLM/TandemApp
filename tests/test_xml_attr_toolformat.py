"""Unit tests for TandemApp `xml_attr` ToolFormat."""

from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from tandemapp import toolformats  # noqa: E402
from tandemapp.toolcall import ToolCallBuffer, call_format, diagnose, parse_tool_calls  # noqa: E402
from tandemapp.toolformats.xml_attr import (  # noqa: E402
    XmlAttrCalls,
    rewrite_xml_attr,
    xml_attr_call,
)

SAMPLE = (
    'Let me write the file.<function name="write_file">'
    '<param name="path">/workspace/a.py</param>'
    '<param name="content"><![CDATA[def f(x):\n    return x < 10 and "</function>"\n]]></param>'
    '<param name="lines">2</param>'
    '</function>'
)
TYPES = {"write_file": {"lines": frozenset({"integer"})}}


def test_tandemapp_xml_attr():
    fmt = toolformats.get("xml_attr")
    assert fmt.name == "xml_attr" and fmt.joins_documents is True
    rew = fmt.rewrite(SAMPLE, eos=True)
    content, calls = parse_tool_calls(rew, eos=True, types=TYPES)
    assert content == "Let me write the file.", repr(content)
    assert len(calls) == 1 and calls[0]["function"]["name"] == "write_file"
    assert json.loads(calls[0]["function"]["arguments"]) == {
        "path": "/workspace/a.py",
        "content": 'def f(x):\n    return x < 10 and "</function>"\n',
        "lines": 2,
    }

    # Self-closing zero-arg and parallel calls
    multi = '<function name="ping"/><function name="glob"><param name="pattern">*.py</param></function>'
    _, mcalls = parse_tool_calls(rewrite_xml_attr(multi, eos=True), eos=True)
    assert [c["function"]["name"] for c in mcalls] == ["ping", "glob"]
    assert xml_attr_call("ping", "") == {"name": "ping", "arguments": {}}

    # Incremental streaming invariance across chunk sizes
    for step in (1, 3, 9, len(SAMPLE)):
        rw = XmlAttrCalls()
        buf = ToolCallBuffer(names=["write_file"], types=TYPES, fmt="xml_attr")
        out = ""
        for i in range(0, len(SAMPLE), step):
            out += "".join(buf.feed(rw.feed(SAMPLE[i:i + step])))
        out += "".join(buf.feed(rw.finish(eos=True)))
        left, _ = buf.finish(eos=True)
        out += left
        assert out == "Let me write the file.", (step, out)
        assert [c["function"]["name"] for c in buf.calls] == ["write_file"]
        assert json.loads(buf.calls[0]["function"]["arguments"])["lines"] == 2

    # Prose <function=foo> and malformed blocks stay literal
    assert rewrite_xml_attr("Use <function=x> in xml.", eos=True) == "Use <function=x> in xml."
    assert "write_file" in call_format("xml_attr", "write_file", "path")
    assert "opener" in diagnose("not a call", "xml_attr")
    assert fmt.open_call_name('<function name="write_file"><param name="x">1') == "write_file"
    assert fmt.open_call_name(' name="write_file"><param name="x">1') == "write_file"

    rw = XmlAttrCalls()
    assert rw.open_len() is None and rw.open_text() is None and rw.drop_open() is False
    assert rw.feed('Hi <function name="bash"><param name="cmd">ls') == "Hi "
    assert rw.open_len() == len('<function name="bash"><param name="cmd">ls')
    assert rw.open_text().startswith('<function name="bash">')
    assert rw.drop_open() is True
    assert rw.open_len() is None and rw.finish(eos=False) == ""


if __name__ == "__main__":
    test_tandemapp_xml_attr()
    print("test_xml_attr_toolformat (TandemApp): all passed")
