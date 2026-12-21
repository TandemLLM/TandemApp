"""The knobs the conductor and the proxy read (#108): the environment (prefix TANDEM_ENGINE_, legacy
fallback QWEN38_) with the defaults below.

TandemApp never imports the engine (SRV-747). The engine's registry (engine/settings.py) reads the
same live environment with the same prefixes, so in an engine that runs the conductor in its process
a name reads the same here as there: tests/test_knobs_standalone.py holds these defaults equal to
the registry's, and app/tests/test_knobs.py reads them without the engine. The shadow reader's and
the narrator's slot knobs (SHADOW_* but the deferred questions' SHADOW_ASK and SHADOW_ASK_IDLE_S,
NARRATOR_DEVICE, NARRATOR_DIR) are the engine's own, read from engine/settings.py.
"""

from __future__ import annotations

import os
from typing import Mapping

PREFIX = "TANDEM_ENGINE_"
LEGACY_PREFIX = "QWEN38_"
LEGACY_PREFIXES: tuple[str, ...] = (LEGACY_PREFIX,)
KNOB_PREFIXES: tuple[str, ...] = (PREFIX, *LEGACY_PREFIXES)
#: Fleet/installer variables that share the TANDEM_ENGINE_ prefix but are NOT engine tuning knobs.
NON_KNOB_ENV: frozenset[str] = frozenset({"TANDEM_ENGINE_INSTALL_SH", "TANDEM_ENGINE_REF"})

#: name -> default, as engine/settings.py KNOBS has them: the conductor's and the proxy's reads
DEFAULTS: dict[str, str] = {
    "CLIENT_CWD": "note", "CONDUCTOR_FIT": "model", "FAIL_OPEN": "general", "MEMORY_ROUTES": "auto",
    "MODEL_NAME": "", "NARRATOR_MODEL": "", "NOTE_ANCHOR": "on", "NOTE_DEDUP": "parts",
    "NOTES_HEAD": "off", "NOTES_HEAD_ORDER": "memory", "SHADOW_ASK": "idle", "SHADOW_ASK_IDLE_S": "5",
    "PACKAGE_HOLD": "pick", "LIBRARY_HOLD": "message", "SESSION_GENERATIONS": "on",
    "STATUS_CLIENTS": "open-webui", "TANDEM_SCRATCH": "", "TANDEM_URL": "", "TOOL_FIT": "on",
}

_MISSING = object()


def strip_knob_prefix(key: str) -> str | None:
    """Return the bare knob name when `key` uses `TANDEM_ENGINE_` or legacy `QWEN38_`, else None."""
    if key in NON_KNOB_ENV:
        return None
    for pfx in KNOB_PREFIXES:
        if key.startswith(pfx):
            return key[len(pfx):]
    return None


def canonical_knob_env(env: Mapping[str, str]) -> dict[str, str]:
    """Bare knob name -> value from `env`, with `TANDEM_ENGINE_*` winning over legacy `QWEN38_*`."""
    out: dict[str, str] = {}
    for pfx in reversed(KNOB_PREFIXES):
        for k, v in env.items():
            if k not in NON_KNOB_ENV and k.startswith(pfx):
                out[k[len(pfx):]] = v
    return out


class StandaloneSettings:
    """`EngineSettings.get` over the names above, for a process without the engine."""

    prefix = PREFIX
    legacy_prefixes = LEGACY_PREFIXES

    def get(self, name: str, default=_MISSING):
        if default is _MISSING:
            if name not in DEFAULTS:
                raise KeyError(f"{self.prefix}{name} is not a knob the conductor or the proxy reads (tandemapp/knobs.py)")
            default = DEFAULTS[name]
        key = self.prefix + name
        if key in os.environ:
            return os.environ[key]
        for lp in self.legacy_prefixes:
            lkey = lp + name
            if lkey in os.environ:
                return os.environ[lkey]
        return default

    def is_set(self, name: str) -> bool:
        if (self.prefix + name) in os.environ:
            return True
        return any((lp + name) in os.environ for lp in self.legacy_prefixes)


SETTINGS = StandaloneSettings()
