"""The installer's optional TandemEngine (packaging/tandemapp_install.py): `--with-engine`, the
default-Yes terminal prompt, and the engine installed in zero-model setup mode.

  1  the choice: --with-engine / --no-engine; a terminal is asked (default Yes); no terminal means
     TandemApp only; --dry-run says what it would ask                        test_the_engine_choice
  2  the engine ref: TANDEM_ENGINE_REF, else the engine_commit in the contract PIN
                                                                              test_the_engine_ref
  3  install_engine runs the engine installer with --setup --no-assistant --no-corpus --no-pair
     --yes --no-start at that ref and port, starts setup mode, and keeps a folder already installed
                                                                              test_install_engine
  4  app.env names the local TandemNode agent when the engine is installed   test_app_env_agent
  5  local.json is the descriptor TandemApp's auto-link reads                 test_local_descriptor
"""

from __future__ import annotations

import importlib.util
import io
import os
import socket
import sys
import types
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from proxy import local_autolink  # noqa: E402
from scriptmode import run as script_run  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "tandemapp_install", os.path.join(ROOT, "packaging", "tandemapp_install.py"))
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)


def _args(**kw):
    base = {"with_engine": False, "no_engine": False, "engine_dir": "~/TandemLLM",
            "engine_port": 8000}
    base.update(kw)
    return types.SimpleNamespace(**base)


class _Tty(io.StringIO):
    def isatty(self):
        return True


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_the_engine_choice(monkeypatch):
    assert mod.engine_wanted(_args(with_engine=True), False) is True
    assert mod.engine_wanted(_args(no_engine=True), False) is False
    try:
        mod.engine_wanted(_args(with_engine=True, no_engine=True), False)
    except mod.Stop:
        pass
    else:
        raise AssertionError("both flags must be refused")
    # no terminal: TandemApp only
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert mod.engine_wanted(_args(), False) is False
    # a terminal: Enter (the default) means Yes, n means No
    monkeypatch.setattr(sys, "stdin", _Tty(""))
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    assert mod.engine_wanted(_args(), False) is True
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    assert mod.engine_wanted(_args(), False) is False
    # a dry run says what it would ask and takes the default
    assert mod.engine_wanted(_args(), True) is True


def test_the_engine_ref(tmp_path, monkeypatch):
    monkeypatch.delenv("TANDEM_ENGINE_REF", raising=False)
    pin = tmp_path / "contracts" / "engine-api-v1" / "PIN"
    pin.parent.mkdir(parents=True)
    pin.write_text("engine_commit deadbeefcafe\nengine_api 1.10\n", encoding="utf-8")
    assert mod.engine_ref(str(tmp_path)) == "deadbeefcafe"
    monkeypatch.setenv("TANDEM_ENGINE_REF", "v9.9.9")
    assert mod.engine_ref(str(tmp_path)) == "v9.9.9"
    monkeypatch.delenv("TANDEM_ENGINE_REF")
    assert mod.engine_ref(str(tmp_path / "nothing")) is None


def test_install_engine(tmp_path, monkeypatch):
    port = _free_port()
    record, start_log = tmp_path / "argv.txt", tmp_path / "start.log"
    stub = tmp_path / "install.sh"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        "# supports --no-assistant\n"
        'echo "$@" > "$RECORD"\n'
        'while [ $# -gt 0 ]; do case "$1" in --dir) DIR="$2"; shift 2;; *) shift;; esac; done\n'
        'mkdir -p "$DIR/run/ops" "$DIR/bin"; : > "$DIR/run/ops/serve.env"\n'
        'printf \'#!/bin/sh\\necho "$@" >> "$START_LOG"\\n\' > "$DIR/run/ops/start.sh"\n'
        'chmod +x "$DIR/run/ops/start.sh"\n', encoding="utf-8")
    monkeypatch.setenv("TANDEM_ENGINE_INSTALL_SH", str(stub))
    monkeypatch.setenv("RECORD", str(record))
    monkeypatch.setenv("START_LOG", str(start_log))
    monkeypatch.delenv("TANDEM_ENGINE_REF", raising=False)
    engine_dir = tmp_path / "engine"
    out = mod.install_engine(_args(engine_dir=str(engine_dir), engine_port=port), ROOT,
                             str(tmp_path / "state"), dry=False)
    assert out["installed"] is True, out
    argv = record.read_text(encoding="utf-8").split()
    for flag in ("--setup", "--no-assistant", "--no-corpus", "--no-pair", "--yes", "--no-start"):
        assert flag in argv, (flag, argv)
    assert argv[argv.index("--dir") + 1] == str(engine_dir)
    assert argv[argv.index("--port") + 1] == str(port)
    started = start_log.read_text(encoding="utf-8").split()
    assert started[:2] == ["--setup", "--host"], started
    # a folder already installed is kept: the installer is not run again
    record.unlink()
    again = mod.install_engine(_args(engine_dir=str(engine_dir), engine_port=port), ROOT,
                               str(tmp_path / "state"), dry=False)
    assert again["installed"] is True and "already installed" in again["note"], again
    assert not record.exists()


def test_app_env_agent(tmp_path):
    plain = mod.app_env_text("127.0.0.1", 8080, "off")
    assert "TANDEM_NODE_AGENT=off" in plain
    agent = mod.app_env_text("127.0.0.1", 8080, "off", node_agent=True,
                             node_secret=str(tmp_path / "node" / "secret"))
    assert "TANDEM_NODE_AGENT=http://127.0.0.1:7700" in agent
    assert f"TANDEM_NODE_SECRET={tmp_path / 'node' / 'secret'}" in agent
    assert "TANDEM_CHAT=off" in agent and "TANDEM_CONDUCTOR=off" in agent


def test_local_descriptor(tmp_path):
    path = mod.write_local_descriptor(str(tmp_path), 8000)
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    desc = local_autolink.read_local_descriptor(path)
    assert desc is not None and desc["url"] == "http://127.0.0.1:8000/v1", desc


if __name__ == "__main__":
    script_run(globals())
