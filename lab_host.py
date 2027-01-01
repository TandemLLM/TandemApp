"""The TandemLLM Lab host: an engine-ext-v1 3.4 extension that runs Lab plugins inside the engine.

Standard library only, as the contract asks. The engine hosts one extension; this is the one the
Lab uses. It reads the Lab state (`TANDEM_LAB_DIR`, default `~/.tandem/lab`), starts every enabled
plugin that has an `engine/ext.py`, serves their routes under `/v1/lab/<id>/`, and serves
`/v1/lab/*` itself (status, a plugin, hot enable and disable, skills).

A Lab plugin is routes, knobs, models and health. The request-path hooks (plan, prompt, supervisor,
extras, follow_ups, finish) answer the headless value in this version.

Unlike the contract's closed start, the Lab host never refuses to start: a state it cannot read or
a plugin that will not load leaves the engine running with fewer plugins, and says why in
`/v1/lab/status` and in `/health`.
"""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import re
import sys
import threading
import tomllib

EXT_API = "3.4"
NAME = "tandem-lab"
VERSION = "0.1.0"

LAB_PREFIX = "/v1/lab"
#: the engine's own access rule for the Lab's writes: the one its setup routes use (the admin
#: token or session, or a trusted-local caller). The Lab adds no rule to the engine.
WRITE_RULE = "setup"
ATTRS = ("routes", "models", "knobs")
HOT_LINE = re.compile(r"^HOT\s*=\s*True\s*$", re.M)
ID_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
#: ids the host's own routes live under: a plugin may not take them
RESERVED_IDS = ("status", "skills", "plugins", "lab", "host")
#: request-path hooks one plugin alone may own (two plans or two prompts cannot be combined)
SINGLE_OWNER_HOOKS = ("plan", "prompt", "supervisor")
#: request-path hooks every plugin that defines them answers
SHARED_HOOKS = ("extras", "follow_ups", "finish")
HOOK_NAMES = SINGLE_OWNER_HOOKS + SHARED_HOOKS
_FAIL = object()


class LabError(Exception):
    """Why a plugin did not load."""


# ----------------------------------------------------------------------------- the state on disk
def lab_dir() -> str:
    return os.environ.get("TANDEM_LAB_DIR") or os.path.expanduser("~/.tandem/lab")


def read_state(root: str) -> dict:
    try:
        with open(os.path.join(root, "state.json"), "r", encoding="utf-8") as fh:
            state = json.load(fh)
    except FileNotFoundError:
        return {"version": 1, "epoch": "default", "plugins": {}}
    except (OSError, ValueError) as exc:
        raise LabError(f"state.json is unreadable: {exc}") from None
    if not isinstance(state, dict) or not isinstance(state.get("plugins"), dict):
        raise LabError("state.json is not a Lab state")
    # a plugin id becomes a path and a route prefix: anything that is not lower-kebab-case, and any
    # id the host's own routes live under, is ignored, never opened and never routed
    state["plugins"] = {pid: entry for pid, entry in state["plugins"].items()
                        if isinstance(pid, str) and ID_RE.match(pid) and pid not in RESERVED_IDS
                        and isinstance(entry, dict)}
    state.setdefault("epoch", "default")
    return state


def update_state(root: str, change) -> dict:
    """Read the state under a file lock, let `change(state)` edit it, write it atomically."""
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, "state.lock"), "a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            state = read_state(root)
            change(state)
            tmp = os.path.join(root, "state.json.tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(state, fh, indent=2, sort_keys=True)
                fh.write("\n")
            os.replace(tmp, os.path.join(root, "state.json"))
            return state
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def is_hot(root: str, pid: str) -> bool:
    """Whether the plugin says it can be loaded and unloaded while the engine runs (a line
    `HOT = True` in its module), read without importing it."""
    try:
        with open(os.path.join(root, "plugins", pid, "engine", "ext.py"), "r", encoding="utf-8") as fh:
            return bool(HOT_LINE.search(fh.read()))
    except OSError:
        return False


# ----------------------------------------------------------------------------- a loaded plugin
class Plugin:
    def __init__(self, pid: str, obj, module):
        self.id, self.obj, self.module = pid, obj, module
        self.errors: dict[str, int] = {}
        self.lock = threading.Lock()
        self.hooks = {name for name in HOOK_NAMES if callable(getattr(obj, name, None))}

    def count(self, what: str, exc: BaseException, host) -> None:
        with self.lock:
            self.errors[what] = self.errors.get(what, 0) + 1
        try:
            host.log(f"[lab] {self.id}: {what} failed: {exc!r}")
        except Exception:                                          # noqa: BLE001
            pass

    def call(self, name: str, host, *args):
        """One of the plugin's hooks, open: a raise is logged and counted and `_FAIL` comes back.
        A Refusal passes: it is an answer, and only `plan` may raise one."""
        try:
            return getattr(self.obj, name)(*args)
        except Exception as exc:                                   # noqa: BLE001
            if isinstance(exc, getattr(host, "Refusal", ())):
                raise
            self.count(name, exc, host)
            return _FAIL

    def health(self, host) -> dict:
        try:
            out = self.obj.health()
            return out if isinstance(out, dict) else {}
        except Exception as exc:                                   # noqa: BLE001
            self.count("health", exc, host)
            return {}

    def stop(self, host) -> None:
        fn = getattr(self.obj, "stop", None)
        if callable(fn):
            try:
                fn()
            except Exception as exc:                               # noqa: BLE001
                self.count("stop", exc, host)


def _module_name(pid: str) -> str:
    return "tandem_lab_plugin_" + re.sub(r"[^0-9A-Za-z_]", "_", pid)


def _forget(name: str) -> None:
    """Drop a plugin's modules from sys.modules: ext.py and every sibling imported through it. A
    later enable imports the files again, so a reinstalled plugin's edits are not ignored, and a
    load that failed leaves nothing behind."""
    for mod in [k for k in sys.modules if k == name or k.startswith(name + ".")]:
        sys.modules.pop(mod, None)


def load_plugin(host, root: str, pid: str):
    path = os.path.join(root, "plugins", pid, "engine", "ext.py")
    if not os.path.isfile(path):
        raise LabError("no engine/ext.py")
    name = _module_name(pid)
    _forget(name)                                   # a hot re-enable starts from the files
    # a package: the plugin's own modules (engine/*.py) import as siblings of ext.py
    spec = importlib.util.spec_from_file_location(name, path, submodule_search_locations=[os.path.dirname(path)])
    if spec is None or spec.loader is None:
        raise LabError("engine/ext.py is not a Python module")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException as exc:                                   # noqa: BLE001
        _forget(name)
        raise LabError(f"engine/ext.py does not import: {exc!r}") from None
    for attr in ("EXT_API", "NAME", "VERSION", "start"):
        if not hasattr(module, attr):
            raise LabError(f"engine/ext.py has no {attr}")
    if str(module.EXT_API).split(".")[0] != EXT_API.split(".")[0]:
        raise LabError(f"the plugin speaks engine-ext-v1 {module.EXT_API}; this host speaks {EXT_API}")
    try:
        obj = module.start(host)
    except BaseException as exc:                                   # noqa: BLE001
        raise LabError(f"start failed: {exc!r}") from None
    for attr in ATTRS:
        if not isinstance(getattr(obj, attr, None), list):
            raise LabError(f"{attr} is not a list")
    if not callable(getattr(obj, "health", None)):
        raise LabError("health is missing")
    want = f"{LAB_PREFIX}/{pid}/"
    for route in obj.routes:
        prefix = route.get("prefix") if isinstance(route, dict) else None
        if not isinstance(prefix, str) or not prefix.startswith(want) or not callable(route.get("handler")):
            raise LabError(f"a route is not {{method, prefix, handler}} under {want}: {route!r}")
    return Plugin(pid, obj, module)


# ----------------------------------------------------------------------------- the extension
def _json(status: int, body) -> tuple:
    return status, {"Content-Type": "application/json"}, body


def _not_found(path: str) -> tuple:
    return _json(404, {"error": {"type": "not_found", "message": f"no route {path}"}})


def _front_matter(text: str) -> dict:
    """`name` and `description` of a SKILL.md front matter, without a YAML parser."""
    out: dict[str, str] = {}
    if not text.startswith("---"):
        return out
    end = text.find("\n---", 3)
    if end < 0:
        return out
    for line in text[3:end].splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip() in ("name", "description"):
            out[key.strip()] = value.strip().strip('"')
    return out


class Lab:
    def __init__(self, host):
        self.host = host
        self.root = lab_dir()
        self.lock = threading.RLock()
        self.plugins: dict[str, Plugin] = {}
        self.load_errors: dict[str, str] = {}
        self.state_error: str | None = None
        self.safe_mode = False
        self.reload()

    # ------------------------------------------------------------------ loading
    def reload(self) -> None:
        """Bring the loaded plugins in line with the state on disk. The plugin code (import, start,
        stop) runs outside the lock, so a slow plugin cannot stall a request-path hook; the lock is
        held only for the reads and the swaps."""
        with self.lock:
            self.safe_mode = os.path.exists(os.path.join(self.root, "safe-mode"))
            try:
                state = read_state(self.root)
                self.state_error = None
            except LabError as exc:
                self.state_error = str(exc)
                state = {"plugins": {}}
            wanted = {pid for pid, entry in state["plugins"].items()
                      if isinstance(entry, dict) and entry.get("enabled") and not self.safe_mode
                      and os.path.isfile(os.path.join(self.root, "plugins", pid, "engine", "ext.py"))}
            gone = [pid for pid in self.plugins if pid not in wanted]
        for pid in gone:
            with self.lock:
                plugin = self.plugins.pop(pid, None)
            if plugin is not None:
                plugin.stop(self.host)
                _forget(_module_name(pid))
        for pid in self._load_order(wanted):
            with self.lock:
                if pid in self.plugins:
                    continue
                others = dict(self.plugins)
            try:
                plugin = load_plugin(self.host, self.root, pid)
                clash = self._clash(plugin, others)
                if clash:
                    plugin.stop(self.host)
                    raise LabError(clash)
                with self.lock:
                    self.plugins[pid] = plugin
                    self.load_errors.pop(pid, None)
            except LabError as exc:
                _forget(_module_name(pid))
                with self.lock:
                    self.load_errors[pid] = str(exc)
                self._log(f"[lab] {pid} not loaded: {exc}")

    def _needs(self, pid: str) -> list[str]:
        """The plugins `pid`'s manifest says it needs (an unreadable manifest needs nothing)."""
        try:
            with open(os.path.join(self.root, "plugins", pid, "lab.toml"), "rb") as fh:
                return [str(n) for n in ((tomllib.load(fh).get("plugin") or {}).get("needs") or [])]
        except (OSError, ValueError):
            return []

    def _load_order(self, wanted: set[str]) -> list[str]:
        """Dependency order: a plugin's enabled `needs` load before it; ties by id; a cycle falls
        back to id order and the import fails with a load error."""
        needs = {pid: [n for n in self._needs(pid) if n in wanted] for pid in wanted}
        out: list[str] = []
        done: set[str] = set()

        def visit(pid: str, stack: set[str]) -> None:
            if pid in done or pid in stack:
                return
            stack.add(pid)
            for n in sorted(needs.get(pid, [])):
                visit(n, stack)
            stack.discard(pid)
            done.add(pid)
            out.append(pid)

        for pid in sorted(wanted):
            visit(pid, set())
        return out

    def _clash(self, plugin: Plugin, others: dict | None = None) -> str | None:
        with self.lock:
            loaded = dict(self.plugins) if others is None else others
        for hook in SINGLE_OWNER_HOOKS:
            if hook in plugin.hooks:
                owner = next((p.id for p in loaded.values() if hook in p.hooks), None)
                if owner is not None:
                    return f"the hook {hook} is already owned by {owner}; one plugin alone may own it"
        return None

    def _owner(self, hook: str) -> Plugin | None:
        with self.lock:
            return next((p for p in sorted(self.plugins.values(), key=lambda p: p.id) if hook in p.hooks), None)

    def _shared(self, hook: str, *args) -> list:
        out: list = []
        with self.lock:
            plugins = sorted(self.plugins.values(), key=lambda p: p.id)
        for plugin in plugins:
            if hook in plugin.hooks:
                answer = plugin.call(hook, self.host, *args)
                if isinstance(answer, list):
                    out.extend(answer)
        return out

    def _log(self, line: str) -> None:
        try:
            self.host.log(line)
        except Exception:                                          # noqa: BLE001
            pass

    # ------------------------------------------------------------------ what the engine reads
    @property
    def routes(self) -> list:
        out: list = []
        with self.lock:
            plugins = sorted(self.plugins.values(), key=lambda p: p.id)
        for plugin in plugins:
            for route in plugin.obj.routes:
                out.append({"method": route.get("method") or "*", "prefix": route["prefix"],
                            "handler": self._wrap(plugin, route["handler"])})
        out.append({"method": "GET", "prefix": LAB_PREFIX + "/", "handler": self._get})
        out.append({"method": "POST", "prefix": LAB_PREFIX + "/", "handler": self._post})
        return out

    @property
    def models(self) -> list:
        out: list = []
        with self.lock:
            plugins = sorted(self.plugins.values(), key=lambda p: p.id)
        for plugin in plugins:
            out.extend(m for m in plugin.obj.models if isinstance(m, dict) and m.get("id"))
        return out

    @property
    def knobs(self) -> list:
        out = ["TANDEM_LAB_DIR"]
        with self.lock:
            plugins = sorted(self.plugins.values(), key=lambda p: p.id)
        for plugin in plugins:
            out.extend(str(k) for k in plugin.obj.knobs)
        return out

    def health(self) -> dict:
        with self.lock:
            return {"lab": {"version": VERSION, "safe_mode": self.safe_mode,
                            "state_error": self.state_error, "load_errors": dict(self.load_errors),
                            "plugins": [{"id": p.id, "errors": dict(p.errors),
                                         "health": p.health(self.host)}
                                        for p in sorted(self.plugins.values(), key=lambda p: p.id)]}}

    def plan(self, request):
        owner = self._owner("plan")
        if owner is None:
            return None
        out = owner.call("plan", self.host, request)
        return None if out is _FAIL else out

    def prompt(self, plan, ids, info):
        owner = self._owner("prompt")
        if owner is None:
            return ids
        out = owner.call("prompt", self.host, plan, ids, info)
        return ids if out is _FAIL else out

    def supervisor(self, plan, event):
        owner = self._owner("supervisor")
        if owner is None:
            return None
        out = owner.call("supervisor", self.host, plan, event)
        return None if out is _FAIL else out

    def extras(self, plan, point, info):
        return self._shared("extras", plan, point, info)

    def follow_ups(self, plan, outcome):
        return self._shared("follow_ups", plan, outcome)

    def finish(self, plan, row):
        self._shared("finish", plan, row)
        return None

    def stop(self):
        with self.lock:
            for plugin in list(self.plugins.values()):
                plugin.stop(self.host)
            self.plugins.clear()

    # ------------------------------------------------------------------ the routes
    def _wrap(self, plugin: Plugin, handler):
        def run(request):
            try:
                out = handler(request)
                if not (isinstance(out, tuple) and len(out) == 3):
                    raise TypeError(f"the handler answered {type(out).__name__}, not (status, headers, body)")
                return out
            except Exception as exc:                               # noqa: BLE001
                plugin.count("route", exc, self.host)
                return _json(500, {"error": {"type": "extension_error", "plugin": plugin.id,
                                             "message": f"{type(exc).__name__}: {exc}"[:300]}})
        return run

    @staticmethod
    def _rest(request) -> list:
        return [p for p in (request.path or "").split("/") if p][2:]

    def _get(self, request):
        rest = self._rest(request)
        if rest == ["status"]:
            return _json(200, self.status())
        if rest == ["skills"]:
            return _json(200, self.skills())
        if len(rest) == 2 and rest[0] == "plugins":
            entry = self._describe(rest[1])
            return _json(200, entry) if entry is not None else _not_found(request.path)
        return _not_found(request.path)

    def _post(self, request):
        rest = self._rest(request)
        if len(rest) == 3 and rest[0] == "plugins" and rest[2] in ("enable", "disable"):
            refusal = request.allowed(WRITE_RULE)
            if refusal is not None:
                return refusal
            return self._set_enabled(request, rest[1], rest[2] == "enable")
        return _not_found(request.path)

    def _set_enabled(self, request, pid: str, want: bool):
        try:
            state = read_state(self.root)
        except LabError as exc:
            return _json(500, {"error": {"type": "lab_state", "message": str(exc)}})
        if pid not in state["plugins"]:
            return _not_found(request.path)
        if not is_hot(self.root, pid):
            return _json(409, {"error": {"type": "needs_restart",
                                         "message": f"{pid} is not a hot plugin: the engine has to restart"}})
        # a plugin's own `needs` holds here too: the host is what the engine asks, with or without
        # the app in between
        if want:
            missing = [n for n in self._needs(pid)
                       if not (state["plugins"].get(n) or {}).get("enabled")]
            if missing:
                return _json(409, {"error": {"type": "needs_plugins", "plugin": pid, "needs": missing,
                                             "message": f"{pid} needs {', '.join(missing)} enabled first"}})
        else:
            deps = sorted(q for q, e in state["plugins"].items()
                          if q != pid and isinstance(e, dict) and e.get("enabled") and pid in self._needs(q))
            if deps:
                return _json(409, {"error": {"type": "needs_dependants", "plugin": pid, "dependants": deps,
                                             "message": f"{pid} is needed by {', '.join(deps)}; disable them first"}})

        def change(st):
            st["plugins"][pid]["enabled"] = want

        update_state(self.root, change)
        self.reload()
        with self.lock:
            loaded = pid in self.plugins
        return _json(200, {"id": pid, "enabled": want, "loaded": loaded})

    # ------------------------------------------------------------------ what the routes answer
    def status(self) -> dict:
        # what is loaded is what was loaded at start and at the last enable or disable: a read
        # changes nothing
        with self.lock:
            try:
                state = read_state(self.root)
            except LabError as exc:
                state = {"plugins": {}, "epoch": None}
                self.state_error = str(exc)
            items = []
            for pid, entry in sorted(state["plugins"].items()):
                plugin = self.plugins.get(pid)
                hosted = os.path.isfile(os.path.join(self.root, "plugins", pid, "engine", "ext.py"))
                items.append({
                    "id": pid,
                    "version": entry.get("version") if isinstance(entry, dict) else None,
                    "kind": entry.get("kind") if isinstance(entry, dict) else None,
                    "reload": entry.get("reload") if isinstance(entry, dict) else None,
                    "enabled": bool(entry.get("enabled")) if isinstance(entry, dict) else False,
                    "hosted": hosted,              # False: a patch or app plugin, nothing to load here
                    "hot": is_hot(self.root, pid) if hosted else False,
                    "loaded": plugin is not None,
                    "routes": sorted({r["prefix"] for r in plugin.obj.routes}) if plugin else [],
                    "errors": dict(plugin.errors) if plugin else {},
                    "health": plugin.health(self.host) if plugin else {},
                    "load_error": self.load_errors.get(pid),
                })
            return {"lab": VERSION, "ext_api": EXT_API, "safe_mode": self.safe_mode,
                    "state_error": self.state_error, "plugins": items}

    def _describe(self, pid: str):
        try:
            state = read_state(self.root)
        except LabError:
            return None
        entry = state["plugins"].get(pid)
        if not isinstance(entry, dict):
            return None
        with self.lock:
            plugin = self.plugins.get(pid)
            routes = sorted({r["prefix"] for r in plugin.obj.routes}) if plugin else []
            errors = dict(plugin.errors) if plugin else {}
        out = dict(entry)
        out.update({"id": pid, "hosted": os.path.isfile(os.path.join(self.root, "plugins", pid, "engine", "ext.py")),
                    "hot": is_hot(self.root, pid), "loaded": plugin is not None,
                    "routes": routes,
                    "errors": errors,
                    "load_error": self.load_errors.get(pid)})
        return out

    def skills(self) -> list:
        out = []
        try:
            state = read_state(self.root)
        except LabError:
            return out
        for pid in sorted(state["plugins"]):
            base = os.path.join(self.root, "plugins", pid, "skills")
            if not os.path.isdir(base):
                continue
            for name in sorted(os.listdir(base)):
                path = os.path.join(base, name, "SKILL.md")
                if not os.path.isfile(path):
                    continue
                try:
                    with open(path, "r", encoding="utf-8") as fh:
                        head = _front_matter(fh.read(4096))
                except OSError:
                    continue
                out.append({"plugin": pid, "name": head.get("name") or name,
                            "description": head.get("description") or ""})
        return out


def start(host):
    lab = Lab(host)
    with lab.lock:
        loaded = len(lab.plugins)
        safe_mode, state_error = lab.safe_mode, lab.state_error
    lab._log(f"[lab] {loaded} plugin(s) loaded from {lab.root}"
             + (" (safe mode)" if safe_mode else "")
             + (f"; {state_error}" if state_error else ""))
    return lab
