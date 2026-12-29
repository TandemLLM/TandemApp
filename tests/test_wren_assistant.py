"""Wren's model on demand when Chat is turned on (`proxy/wren_assistant.py`).

A fresh install downloads no model; the Chat switch is the explicit ask that fetches Wren
(Qwen3.5-2B, about 4.3 GB) from the selected TandemLLM engine:

  1  no TandemLLM backend: nothing is asked                      test_skips_without_engine
  2  downloading -> present -> load: the install, the status polls and the load
                                                                  test_download_then_load
  3  a model already on the engine is loaded without polling     test_already_present
  4  an older engine (404) or a refusal is skipped, not an error test_unsupported_and_refused
  5  a failed download is reported                               test_failed_download
  6  the background wrapper runs run() and records its state     test_background_wrapper
"""

from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from proxy import wren_assistant  # noqa: E402
from scriptmode import run as script_run  # noqa: E402


class Fake:
    """Records each (method, path) and answers from a script of (status, body)."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, svc, b, method, path, body=None, timeout=None):
        self.calls.append((method, path, body))
        return self.answers.pop(0) if self.answers else (200, b"{}")


def _engine(svc=None, fleet=None):
    return {"kind": "tandemllm", "url": "http://127.0.0.1:8000/v1"}


def test_skips_without_engine():
    calls = Fake([])
    out = wren_assistant.run(None, None, select=lambda s, f: {"kind": "openai"},
                             call=calls, sleep=lambda s: None, log=lambda m: None)
    assert out == "skipped" and not calls.calls


def test_download_then_load():
    calls = Fake([(200, b'{"state": "downloading"}'),
                  (200, b'{"model_install": {"state": "downloading"}}'),
                  (200, b'{"model_install": {"state": "present"}}'),
                  (200, b'{"state": "loaded"}')])
    out = wren_assistant.run(None, None, select=_engine, call=calls, sleep=lambda s: None,
                             log=lambda m: None)
    assert out == "ready", out
    assert [(c[0], c[1]) for c in calls.calls] == [
        ("POST", "/v1/setup/assistant/install"), ("GET", "/v1/setup/assistant/status"),
        ("GET", "/v1/setup/assistant/status"), ("POST", "/v1/setup/assistant/load")]


def test_already_present():
    calls = Fake([(200, b'{"state": "present"}'), (200, b'{"state": "loaded"}')])
    out = wren_assistant.run(None, None, select=_engine, call=calls, sleep=lambda s: None,
                             log=lambda m: None)
    assert out == "ready", out
    assert [c[1] for c in calls.calls] == ["/v1/setup/assistant/install",
                                          "/v1/setup/assistant/load"]


def test_unsupported_and_refused():
    calls = Fake([(404, b"{}")])
    assert wren_assistant.run(None, None, select=_engine, call=calls, sleep=lambda s: None,
                              log=lambda m: None) == "unsupported"
    calls = Fake([(403, b'{"error": {"code": "setup_locked"}}')])
    assert wren_assistant.run(None, None, select=_engine, call=calls, sleep=lambda s: None,
                              log=lambda m: None) == "refused"


def test_failed_download():
    calls = Fake([(200, b'{"state": "downloading"}'),
                  (200, b'{"model_install": {"state": "failed", "error": "network down"}}')])
    out = wren_assistant.run(None, None, select=_engine, call=calls, sleep=lambda s: None,
                             log=lambda m: None)
    assert out == "failed", out


def test_background_wrapper():
    calls = Fake([(200, b'{"state": "present"}'), (200, b'{"state": "loaded"}')])
    t = wren_assistant.ensure_wren(None, None, select=_engine, call=calls, sleep=lambda s: None,
                                   log=lambda m: None)
    t.join(5)
    assert wren_assistant.STATE["state"] == "ready", wren_assistant.STATE


if __name__ == "__main__":
    script_run(globals())
