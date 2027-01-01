"""TandemLLM Lab: plugin management, the engine relay, panels and the patch stack.

The protocol is `LAB-PROTOCOL.md`; the app/engine contract is `lab/INTERFACE.md`. This module is
the **app** side:

    /v1/dashboard/lab/*     management (list, describe, registry, install, enable, disable,
                            uninstall, engine status, config): reads need the dashboard rule,
                            writes are same-origin and need the `lab_write` rule (trust: admin and
                            owner, see proxy/authz.py)
    /v1/engine/lab/*        relay to the engine's /v1/lab/* (same rules; the backend's key only)
    /dashboard/lab/<id>/app/<file>   a plugin's panel files, from plugins/<id>/app/ only

The Lab directory (`TANDEM_LAB_DIR`, default `~/.tandem/lab`): state.json (the app writes it),
config.json (engine_repo, engine_unit, backend_id), safe-mode, audit.log and plugins/<id>/.
The engine's Lab host reads state.json; the app restarts the engine only through
`systemctl --user` (a runner object, so tests never touch systemd), polls the backend's /health,
and falls back to `safe-mode` and a rollback when the engine does not come back.

Patch plugins live on the engine checkout's `lab/stack` branch: one commit per enabled patch in
enable order, applied with `git apply --3way`; the Lab keeps the base branch/commit in
`stack.json` (its own bookkeeping beside state.json) and reverts with `git revert`.
"""

from __future__ import annotations

import contextlib
import datetime
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

from tandemapp import auth as auth_mod

PREFIX = "/v1/dashboard/lab"
RELAY = "/v1/engine/lab"
ENGINE = "/v1/lab"
PANELS = "/dashboard/lab/"

#: the engine Lab host's own id regex, exactly: lower-kebab-case, no doubled or leading dash
ID_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
UNIT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@-]{0,99}(?:\.service)?$")
KINDS = ("app", "extension", "patch", "mixed")
RELOADS = ("none", "hot", "restart")
#: plugin.version: MAJOR.MINOR.PATCH with an optional -suffix/+build (it reaches drop-in comments)
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
#: control characters never belong in a manifest string (they reach drop-ins, pages and audit)
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
#: ids the Lab host serves itself or uses as a path prefix; a plugin may not take them
RESERVED_IDS = frozenset({"status", "skills", "plugins", "lab", "host"})
DEFAULT_REGISTRY = "https://raw.githubusercontent.com/TandemLLM/TandemPlugins/main/lab/index.json"
#: engine files no plugin may patch (the protocol's section 5.3: no shared files)
SHARED_PATHS = ("engine/settings.py", "server/app.py", "NOTICE")
SHARED_GLOBS = (re.compile(r"^engine/models/[^/]+/knobs\.py$"), re.compile(r"^docs/reference/"))
#: leak scan: home paths, LAN addresses; e-mail addresses are scanned in code/patch files only
#: (README/CREDITS legitimately credit authors)
HOME_RE = re.compile(r"/(?:home|Users)/[A-Za-z0-9._-]+/")
LAN_RE = re.compile(r"\b(?:10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})\b")
MAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
EMAIL_FILES = ("engine/", "app/", "tests/", "lab.toml")
MAX_BODY = 2 * 1024 * 1024
#: `[ui] element`: the one custom element a panel registers. A tag outside this shape (uppercase, a
#: dot, a name the page itself uses) is refused: the panel frame creates exactly this element.
ELEMENT_RE = re.compile(r"^lab-[a-z0-9]+(?:-[a-z0-9]+)*$")
#: environment names a plugin's [env] may not set: the loader, the interpreter, the search path, and
#: the engine's own and the Lab's variables (a drop-in would otherwise rewrite how the engine starts)
ENV_BLOCKED = (re.compile(r"^LD_"), re.compile(r"^PYTHON"), re.compile(r"^PATH$"),
               re.compile(r"^QSE_"), re.compile(r"^TANDEM_"))
#: git, for anything the Lab runs on a repository it did not write: no hook, no symlink, no submodule
GIT_SAFE = ("-c", "core.hooksPath=/dev/null", "-c", "core.symlinks=false")
#: git, on the engine checkout itself: no hook (its own hooks are the user's), symlinks untouched
GIT_SAFE_ENGINE = ("-c", "core.hooksPath=/dev/null",)
#: a cloned plugin repository: at most this many bytes in all, and this many in one file
MAX_CLONE_BYTES = 256 * 1024 * 1024
MAX_FILE_BYTES = 32 * 1024 * 1024
#: the Lab asks the registry for newer plugin versions at most this often (TANDEM_LAB_UPDATE_CHECK=off
#: turns the check off)
UPDATE_CHECK_S = 24 * 3600
#: the panel files a plugin may serve: scripts, styles, data, images and fonts. Markup is not served
#: (an .html or .svg file would run or draw in the controller's origin)
PANEL_MIME = {".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
              ".css": "text/css; charset=utf-8", ".json": "application/json", ".map": "application/json",
              ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
              ".webp": "image/webp", ".woff": "font/woff", ".woff2": "font/woff2",
              ".txt": "text/plain; charset=utf-8"}


class LabError(Exception):
    """A refusal the route answers as `{"error": {"type": kind, "message": ...}}`."""

    def __init__(self, status: int, kind: str, message: str, **facts):
        super().__init__(message)
        self.status, self.kind, self.message, self.facts = status, kind, message, facts

    def body(self) -> dict:
        return {"error": {"type": self.kind, "message": self.message, **self.facts}}


# ---------------------------------------------------------------------------- the Lab directory
def lab_root() -> str:
    return os.path.expanduser(os.environ.get("TANDEM_LAB_DIR") or "~/.tandem/lab")


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mkdir(path: str) -> None:
    os.makedirs(path, mode=0o700, exist_ok=True)


def _atomic_write(path: str, data: bytes, mode: int | None = None) -> None:
    _mkdir(os.path.dirname(path))
    tmp = f"{path}.tmp-{os.getpid()}-{threading.get_ident()}"
    with open(tmp, "wb") as fh:
        fh.write(data)
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


@contextlib.contextmanager
def _file_lock(root: str, name: str):
    _mkdir(root)
    with open(os.path.join(root, name), "a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _read_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as exc:
        raise LabError(500, "lab_state", f"{os.path.basename(path)} is unreadable: {exc}") from None


def _state_path(root: str) -> str:
    return os.path.join(root, "state.json")


def _config_path(root: str) -> str:
    return os.path.join(root, "config.json")


def read_state(root: str | None = None) -> dict:
    root = root or lab_root()
    st = _read_json(_state_path(root), {"version": 1, "epoch": "default", "plugins": {}})
    if not isinstance(st, dict) or not isinstance(st.get("plugins"), dict):
        raise LabError(500, "lab_state", "state.json is not a Lab state")
    st.setdefault("version", 1)
    st.setdefault("epoch", "default")
    return st


def update_state(root: str | None, change) -> dict:
    """Read state.json under a file lock, let `change(state)` edit it, write it atomically."""
    root = root or lab_root()
    with _file_lock(root, "state.lock"):
        st = read_state(root)
        change(st)
        data = json.dumps(st, indent=2, sort_keys=True).encode() + b"\n"
        _atomic_write(_state_path(root), data, mode=0o600)
        return st


def read_config(root: str | None = None) -> dict:
    root = root or lab_root()
    cfg = _read_json(_config_path(root), {})
    if not isinstance(cfg, dict):
        cfg = {}
    return {
        "engine_repo": str(cfg.get("engine_repo") or ""),
        "engine_unit": str(cfg.get("engine_unit") or ""),
        "backend_id": str(cfg.get("backend_id") or ""),
        "engine_python": str(cfg.get("engine_python") or ""),
    }


def write_config(root: str, cfg: dict) -> dict:
    out = {k: str(cfg.get(k) or "") for k in ("engine_repo", "engine_unit", "backend_id", "engine_python")}
    data = json.dumps(out, indent=2, sort_keys=True).encode() + b"\n"
    _atomic_write(_config_path(root), data, mode=0o600)
    return out


def audit(root: str, actor: str, action: str, pid: str = "", version: str = "", outcome: str = "",
          **extra) -> None:
    line = {"ts": _now(), "actor": actor or "unknown", "action": action, "id": pid or "",
            "version": version or "", "outcome": outcome or ""}
    line.update({k: v for k, v in extra.items() if v is not None})
    try:
        _mkdir(root)
        with open(os.path.join(root, "audit.log"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, sort_keys=True) + "\n")
    except OSError:
        pass


def audit_lines(root: str, pid: str | None = None, limit: int = 200) -> list[dict]:
    out: list[dict] = []
    try:
        with open(os.path.join(root, "audit.log"), "r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if pid is None or row.get("id") == pid:
                    out.append(row)
    except OSError:
        return []
    return out[-limit:]


# ---------------------------------------------------------------------------- the registry
def registry_index(root: str | None = None, *, url: str | None = None, timeout: float = 15.0) -> dict:
    """The registry index (index.json), fetched and cached in `<lab>/registry.json`."""
    root = root or lab_root()
    url = url or os.environ.get("TANDEM_LAB_REGISTRY_URL") or DEFAULT_REGISTRY
    cache = os.path.join(root, "registry.json")
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            doc = json.loads(resp.read(4 * 1024 * 1024))
        items = doc.get("plugins") if isinstance(doc, dict) else doc
        if not isinstance(items, list):
            raise ValueError("no plugin list")
        out = {"plugins": [p for p in items if isinstance(p, dict)], "fetched_at": _now(),
               "cached": False, "source": url}
        _atomic_write(cache, (json.dumps(out, indent=2) + "\n").encode())
        return out
    except Exception as exc:  # noqa: BLE001
        cached = _read_json(cache, None)
        if isinstance(cached, dict) and isinstance(cached.get("plugins"), list):
            cached = {**cached, "cached": True, "error": f"{type(exc).__name__}: {exc}"}
            return cached
        raise LabError(502, "registry_unreachable", f"the registry index could not be fetched: {exc}") from None


# ---------------------------------------------------------------------------- manifests & validation
def _manifest_path(plugin_dir: str) -> str:
    return os.path.join(plugin_dir, "lab.toml")


def load_manifest(plugin_dir: str) -> dict:
    path = _manifest_path(plugin_dir)
    try:
        with open(path, "rb") as fh:
            doc = tomllib.load(fh)
    except FileNotFoundError:
        raise LabError(400, "bad_plugin", "lab.toml is missing") from None
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise LabError(400, "bad_plugin", f"lab.toml is not valid TOML: {exc}") from None
    if not isinstance(doc, dict) or not isinstance(doc.get("plugin"), dict):
        raise LabError(400, "bad_plugin", "lab.toml has no [plugin] table")
    return doc


def _plugin_files(plugin_dir: str) -> list[str]:
    out: list[str] = []
    for base, dirs, files in os.walk(plugin_dir):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", "node_modules")]
        for name in files:
            rel = os.path.relpath(os.path.join(base, name), plugin_dir)
            out.append(rel.replace(os.sep, "/"))
    return sorted(out)


def _git_apply_probe(text: str) -> dict:
    """What git itself says a patch touches: the files from `git apply --numstat`, the new files
    and modes from `git apply --summary` (in a temp dir, no repository). Quoted headers,
    renames/copies, binary entries, symlinks/gitlinks and summary lines git's parser does not
    explain are errors: the shared-file and path checks must use these names, never a regex over
    the `diff --git` lines the patch claims."""
    tmp = tempfile.mkdtemp(prefix="lab-patch-")
    try:
        path = os.path.join(tmp, "p.patch")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"

        def run(flag: str) -> tuple[int, str, str]:
            proc = subprocess.run(["git", *GIT_SAFE, "apply", flag, "--", path], cwd=tmp, capture_output=True,
                                  text=True, timeout=30, check=False, env=env)
            return proc.returncode, proc.stdout or "", proc.stderr or ""

        files: list[str] = []
        new_files: list[str] = []
        errors: list[str] = []
        rc, out, err = run("--numstat")
        if rc != 0:
            return {"files": [], "new_files": [],
                    "errors": [f"git cannot parse the patch: {(err or out).strip()[:300]}"]}
        for line in out.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) != 3:
                errors.append("git's numstat line is not understood")
                continue
            added, deleted, name = parts
            if '"' in name:
                errors.append(f"git reports a quoted path ({name[:80]}): quoted headers are not allowed")
                continue
            if " => " in name or "{" in name or "}" in name:
                errors.append(f"renames and copies are not allowed ({name[:80]})")
                continue
            files.append(name)
            if added == "-" or deleted == "-":
                errors.append(f"{name}: binary patches are not allowed")
        rc, out, err = run("--summary")
        if rc != 0:
            errors.append("git cannot summarise the patch")
        else:
            for line in out.splitlines():
                line = line.strip()
                if not line:
                    continue
                m = re.match(r"^(create|delete) mode (\d+) (.+)$", line)
                if m:
                    kind, mode, name = m.groups()
                    if mode != "100644":
                        errors.append(f"{name}: mode {mode} is not a regular 100644 file "
                                      f"(symlinks, gitlinks and executable modes are refused)")
                    if kind == "create":
                        new_files.append(name)
                    continue
                if line.startswith(("rename ", "copy ", "mode change ")):
                    errors.append(f"{line[:80]}: renames, copies and mode changes are not allowed")
                    continue
                errors.append(f"git's summary line is not understood: {line[:80]}")
        return {"files": files, "new_files": new_files, "errors": errors}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def patch_files(text: str) -> list[str]:
    """The engine files a git patch touches, as git itself reads them."""
    return _git_apply_probe(text)["files"]


def patch_new_files(text: str) -> list[str]:
    """Files a patch creates (git apply --summary `create mode`), for staging them."""
    return _git_apply_probe(text)["new_files"]


def _is_shared(path: str) -> bool:
    if path in SHARED_PATHS:
        return True
    return any(rx.search(path) for rx in SHARED_GLOBS)


def validate_patch(path: str, *, label: str | None = None) -> tuple[list[str], str]:
    """(files, text) of a patch: names and modes from git, then the protocol checks (no shared
    files, no path escapes, no quoted headers, no renames/binaries/symlinks)."""
    label = label or os.path.basename(path)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as exc:
        raise LabError(400, "bad_plugin", f"{label}: {exc}") from None
    if not text.strip():
        raise LabError(400, "bad_plugin", f"{label}: the patch is empty")
    errors: list[str] = []
    if "GIT binary patch" in text or re.search(r"^Binary files .* differ$", text, re.M):
        errors.append("binary patches are not allowed")
    if re.search(r"^(?:rename from|rename to|copy from|copy to|similarity index)\b", text, re.M):
        errors.append("renames/copies are not allowed; patch the file in place")
    probe = _git_apply_probe(text)
    errors.extend(probe["errors"])
    files = probe["files"]
    if not files and not errors:
        errors.append("the patch touches no files")
    # quoted diff headers are never accepted, even when git manages to read them
    for m in re.finditer(r"^diff --git (.*)$", text, re.M):
        if '"' in m.group(1):
            errors.append(f"quoted diff header is not allowed: {m.group(1)[:100]}")
    # an unquoted header must agree with git's own list (anything else is not understood)
    heads = [m.group(2) for m in re.finditer(r"^diff --git a/(.+?) b/(.+?)\s*$", text, re.M)]
    if not errors and sorted(heads) != sorted(files):
        errors.append("the diff headers do not match git's own file list")
    for f in files:
        if f.startswith("/") or ".." in f.split("/"):
            errors.append(f"{f}: path leaves the engine checkout")
        if _is_shared(f):
            errors.append(f"{f}: {f} is a shared engine file (protocol 5.3)")
    if errors:
        uniq = list(dict.fromkeys(errors))
        raise LabError(400, "bad_plugin", f"{label}: " + "; ".join(uniq[:6]), errors=uniq[:20])
    return files, text


def _scan_leaks(plugin_dir: str, files: list[str]) -> list[str]:
    bad: list[str] = []
    for rel in files:
        if rel.endswith((".png", ".jpg", ".jpeg", ".gif", ".woff", ".woff2", ".ttf", ".otf", ".ico")):
            continue
        try:
            with open(os.path.join(plugin_dir, rel), "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        if HOME_RE.search(text):
            bad.append(f"{rel}: an absolute home path")
        if LAN_RE.search(text):
            bad.append(f"{rel}: a LAN address")
        if rel.startswith(EMAIL_FILES) and MAIL_RE.search(text):
            bad.append(f"{rel}: an e-mail address")
    return bad


def _env_of(plugin_dir: str, manifest: dict) -> dict:
    env: dict[str, str] = {}
    m = manifest.get("env")
    if isinstance(m, dict):
        env.update({str(k): str(v) for k, v in m.items()})
    path = os.path.join(plugin_dir, "engine", "env.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            extra = json.load(fh)
        if isinstance(extra, dict):
            env.update({str(k): str(v) for k, v in extra.items()})
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        raise LabError(400, "bad_plugin", f"engine/env.json is unreadable: {exc}") from None
    return env


def _tests_cmd(manifest: dict, key: str) -> str | None:
    """The command a plugin's `[tests]` table names for `unit` or `verify`, or None."""
    tests = manifest.get("tests")
    if not isinstance(tests, dict):
        return None
    v = tests.get(key)
    return v if isinstance(v, str) and v.strip() else None


def _manifest_strings(obj, where: str = "manifest"):
    """Every string (and key) of a manifest, with a path for the error message."""
    if isinstance(obj, str):
        yield where, obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield f"{where}.{k}", str(k)
            yield from _manifest_strings(v, f"{where}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _manifest_strings(v, f"{where}[{i}]")


def validate_plugin(plugin_dir: str, *, compute: bool = False) -> dict:
    """Validate a plugin directory against the protocol; returns its facts.

    Raises LabError(400, "bad_plugin", ...) with the first problem, and a list in `facts["errors"]`.
    """
    manifest = load_manifest(plugin_dir)
    plug = manifest.get("plugin") or {}
    errors: list[str] = []
    pid = str(plug.get("id") or "")
    if not ID_RE.match(pid):
        errors.append("plugin.id must be lower-kebab-case")
    elif pid in RESERVED_IDS:
        errors.append(f"plugin.id {pid!r} is reserved by the Lab host")
    for key in ("name", "summary"):
        if not isinstance(plug.get(key), str) or not plug.get(key).strip():
            errors.append(f"plugin.{key} is required")
    ver = plug.get("version")
    if not isinstance(ver, str) or not VERSION_RE.match(ver):
        errors.append("plugin.version must be MAJOR.MINOR.PATCH with an optional -suffix "
                      "(e.g. 0.1.0 or 0.1.0-rc1)")
    for where, value in _manifest_strings(manifest):
        if CONTROL_RE.search(value):
            errors.append(f"a manifest string contains a control character ({where})")
            break
    needs = plug.get("needs")
    if needs is not None and (not isinstance(needs, list) or not all(
            isinstance(n, str) and ID_RE.match(n) and n not in RESERVED_IDS and n != pid for n in needs)):
        errors.append("plugin.needs must be a list of other plugin ids (lower-kebab-case)")
    kind = str(plug.get("kind") or "")
    if kind not in KINDS:
        errors.append("plugin.kind must be one of app, extension, patch")
    reload = manifest.get("reload") or {}
    rclass = str(reload.get("class") or "")
    if rclass and rclass not in RELOADS:
        errors.append("reload.class must be one of none, hot, restart")
    tests_m = manifest.get("tests")
    if tests_m is not None and not isinstance(tests_m, dict):
        errors.append("tests must be a table")
    elif isinstance(tests_m, dict):
        for key in ("unit", "verify"):
            v = tests_m.get(key)
            if v is not None and (not isinstance(v, str) or not v.strip()):
                errors.append(f"tests.{key} must be a non-empty command string")
    files = _plugin_files(plugin_dir)
    for base, dirs, names in os.walk(plugin_dir, followlinks=False):
        for n in list(dirs) + names:
            if os.path.islink(os.path.join(base, n)):
                errors.append("symlinks are not allowed in a plugin: "
                              + os.path.relpath(os.path.join(base, n), plugin_dir))
                break
    has_patch = False
    patch_files_on_disk = [f for f in files if re.fullmatch(r"engine/[^/]+\.patch", f)]
    if ID_RE.match(pid):
        for f in patch_files_on_disk:
            if f != f"engine/{pid}.patch":
                errors.append(f"{f}: a plugin's patch is engine/{pid}.patch, and no other patch file")
        has_patch = f"engine/{pid}.patch" in files
    else:
        has_patch = bool(patch_files_on_disk)      # the id is wrong already; the patch is reported with it
    has_ext = "engine/ext.py" in files
    has_app = "app/panel.js" in files
    if kind == "patch" and not has_patch:
        errors.append("a patch plugin needs engine/<id>.patch")
    if kind == "extension" and not has_ext:
        errors.append("an extension plugin needs engine/ext.py")
    if kind == "app" and not has_app:
        errors.append("an app plugin needs app/panel.js")
    if kind == "mixed" and not (has_patch or has_ext or has_app):
        errors.append("a mixed plugin needs at least one of app/panel.js, engine/ext.py, engine/<id>.patch")
    ui = manifest.get("ui") if isinstance(manifest.get("ui"), dict) else {}
    if has_app and not ELEMENT_RE.match(str(ui.get("element") or "")):
        errors.append("a plugin with app/panel.js needs [ui] element = \"lab-<lower-kebab-case>\"")
    for need in ("README.md", "CREDITS.md"):
        if need not in files:
            errors.append(f"{need} is required")
    patch_text = ""
    pfiles: list[str] = []
    if has_patch:
        # exactly the file install and enable apply: engine/<id>.patch
        ppath = os.path.join(plugin_dir, f"engine/{pid}.patch" if ID_RE.match(pid) else patch_files_on_disk[0])
        try:
            pfiles, patch_text = validate_patch(ppath, label=os.path.basename(ppath))
        except LabError as exc:
            errors.append(exc.message)
    if not rclass:
        rclass = "restart" if (has_patch or has_ext) else "none"
    if has_patch and rclass != "restart":
        errors.append("a patch plugin is restart-class")
    env = _env_of(plugin_dir, manifest)
    if not (has_patch or has_ext):
        env = {}      # an app-only plugin has no engine environment: [env] is ignored, never a drop-in
    for k, v in env.items():
        if not ENV_NAME_RE.match(k):
            errors.append(f"env knob name {k!r} is not a variable name")
        elif any(rx.match(k) for rx in ENV_BLOCKED):
            errors.append(f"env knob {k} is reserved (LD_*, PYTHON*, PATH, QSE_*, TANDEM_*)")
        if CONTROL_RE.search(str(v)):
            errors.append(f"env knob {k} has a control character")
    if env:
        rclass = "restart" if (has_patch or has_ext) else rclass
    errors.extend(_scan_leaks(plugin_dir, files))
    if errors:
        raise LabError(400, "bad_plugin", "; ".join(errors[:6]), errors=errors[:20])
    return {
        "id": pid,
        "manifest": manifest,
        "plugin": plug,
        "kind": kind,
        "reload": rclass,
        "files": files,
        "patch_files": pfiles,
        "patch_text": patch_text,
        "has_patch": has_patch,
        "has_ext": has_ext,
        "has_app": has_app,
        "needs": [n for n in (plug.get("needs") or []) if isinstance(n, str)],
        "env": env,
    }


# ---------------------------------------------------------------------------- systemd & the Lab host
def _engine_pid(repo: str | None) -> int | None:
    """The server pid recorded in <repo>/logs/engine.pid, only when it is this checkout's
    server/app.py (never some other process a stale pid file names)."""
    if not repo:
        return None
    try:
        with open(os.path.join(repo, "logs", "engine.pid"), "r", encoding="utf-8") as fh:
            pid = int(fh.read().strip())
    except (OSError, ValueError):
        return None
    if pid <= 1:
        return None
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            cmd = fh.read().replace(b"\x00", b" ").decode("utf-8", "replace")
        cwd = os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return None
    if "server/app.py" not in cmd or os.path.realpath(cwd) != os.path.realpath(repo):
        return None
    return pid


def read_proc_env(pid: int) -> dict[str, str]:
    """The environment of a process, from /proc/<pid>/environ."""
    try:
        with open(f"/proc/{pid}/environ", "rb") as fh:
            raw = fh.read()
    except OSError:
        return {}
    out: dict[str, str] = {}
    for item in raw.split(b"\x00"):
        if b"=" in item:
            k, _, v = item.partition(b"=")
            out[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
    return out


class SystemdRunner:
    """The only thing that talks to systemd; tests replace RUNNER with a fake."""

    def _run(self, argv: list[str], timeout: float = 120.0) -> tuple[int, str]:
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
        except FileNotFoundError:
            return 127, f"{argv[0]} is not installed"
        except subprocess.TimeoutExpired:
            return 124, f"{' '.join(argv)} timed out"
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")

    def daemon_reload(self) -> None:
        code, out = self._run(["systemctl", "--user", "daemon-reload"])
        if code != 0:
            raise LabError(500, "systemd", f"systemctl --user daemon-reload failed: {out.strip()[:400]}")

    def _stop_engine_process(self, repo: str) -> None:
        """Stop the engine server a oneshot/RemainAfterExit unit leaves running across
        `systemctl restart` (measured on the side unit 2026-12-30: Type=oneshot,
        RemainAfterExit=yes, KillMode=process; stop leaves the setsid'd server alive and the start
        script then answers "already healthy", so the restart changes nothing). The start script
        records the server's pid in logs/engine.pid; terminate that (only when its cmdline and cwd
        are this checkout's server/app.py) and let the unit's restart bring it back."""
        pid = _engine_pid(repo)
        if pid is None:
            return
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + 180.0
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(1.0)
        raise LabError(500, "systemd", f"the engine process {pid} did not stop after SIGTERM; not restarting")

    def restart(self, unit: str, repo: str | None = None) -> None:
        if repo:
            self._stop_engine_process(repo)
        # --no-block: the Lab's own /health poll (up to TANDEM_LAB_HEALTH_TIMEOUT, 240 s by
        # default) is the wait, as INTERFACE says. start.sh itself waits up to 600 s for /health,
        # so a blocking restart made a broken plugin take two 10-minute waits before the
        # safe-mode/rollback path could begin (changed 2026-12-30 for the rollback proof).
        code, out = self._run(["systemctl", "--user", "restart", "--no-block", unit], timeout=60.0)
        if code != 0:
            raise LabError(500, "systemd", f"systemctl --user restart {unit} failed: {out.strip()[:400]}")

    def engine_env(self, repo: str | None) -> dict[str, str] | None:
        """The running engine's effective environment, from /proc/<pid>/environ with the same pid
        discovery and cmdline/cwd verification as the restart; None when no such server is found."""
        pid = _engine_pid(repo)
        if pid is None:
            return None
        env = read_proc_env(pid)
        return env or None

    def engine_crashed(self, repo: str | None, marker: dict | None = None) -> bool:
        """Whether the engine's newest log gained a Python traceback since `marker` (the newest log
        before the restart): the health wait ends early and the rollback path starts."""
        return _traceback_in_log(repo, marker)

    def log_tail(self, unit: str, repo: str | None = None, lines: int = 40) -> list[str]:
        """The engine's newest log when the checkout is known, else the unit's journal."""
        out_lines: list[str] = []
        if repo:
            try:
                logs = [os.path.join(repo, "logs", n) for n in os.listdir(os.path.join(repo, "logs"))
                        if n.startswith("engine-") and n.endswith(".log")]
            except OSError:
                logs = []
            if logs:
                try:
                    newest = max(logs, key=os.path.getmtime)
                    with open(newest, "r", encoding="utf-8", errors="replace") as fh:
                        out_lines = [ln for ln in fh.read().splitlines() if ln.strip()][-lines:]
                except OSError:
                    out_lines = []
        if out_lines:
            return out_lines
        code, out = self._run(["journalctl", "--user", "-u", unit, "-n", str(lines), "--no-pager",
                               "-o", "cat"], timeout=20.0)
        if code != 0:
            return [f"journalctl unavailable: {out.strip()[:200]}"]
        return [ln for ln in out.splitlines() if ln.strip()][-lines:]

RUNNER = SystemdRunner()


def _runner(runner=None):
    return runner or RUNNER


def _repo(cfg: dict) -> str | None:
    return ((cfg.get("engine_repo") or "").strip() or None)


def _crash_cb(runner, cfg: dict, marker: dict | None):
    """The predicate _poll_health asks after a health miss: the runner's traceback check."""
    fn = getattr(runner, "engine_crashed", None)
    repo = _repo(cfg)
    if fn is None or not repo:
        return None
    return lambda: bool(fn(repo, marker))


def _systemd_dir() -> str:
    return os.environ.get("TANDEM_LAB_SYSTEMD_DIR") or os.path.expanduser("~/.config/systemd/user")


def _unit_name(cfg: dict) -> str:
    unit = (cfg.get("engine_unit") or "").strip()
    if not unit:
        raise LabError(409, "not_configured", "engine_unit is not configured (POST /v1/dashboard/lab/config)")
    if not UNIT_RE.match(unit):
        raise LabError(409, "not_configured", f"engine_unit {unit!r} is not a systemd unit name")
    return unit if unit.endswith(".service") else unit + ".service"


#: where the engine keeps its serve.env: the checkout's ops/ first, then an installed tree's run/ops/
SERVE_ENV_RELS = ("ops/serve.env", "run/ops/serve.env")


def _serve_env_rel(repo: str) -> str | None:
    """The serve.env this checkout has, as a path relative to it (None: neither place has one)."""
    for rel in SERVE_ENV_RELS:
        if os.path.isfile(os.path.join(repo, rel)):
            return rel
    return None


def _serve_env_path(cfg: dict) -> str:
    repo = (cfg.get("engine_repo") or "").strip()
    if not repo:
        raise LabError(409, "not_configured", "engine_repo is not configured (POST /v1/dashboard/lab/config)")
    rel = _serve_env_rel(repo)
    if rel is None:
        raise LabError(409, "serve_env", "the engine checkout has no ops/serve.env or run/ops/serve.env")
    return os.path.join(repo, rel)


def host_on(cfg: dict) -> bool:
    """Whether the engine's start script currently sets QSE_EXT=lab_host (and the repo has one)."""
    try:
        path = _serve_env_path(cfg)
    except LabError:
        return False
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return False
    return any(ln.strip() == "QSE_EXT=lab_host" for ln in lines)


def _rewrite_env_text(text: str, on: bool) -> tuple[str, bool]:
    """The serve.env text with the engine-mode QSE_EXT line set to lab_host (or back), or
    unchanged when there is no such line; (text, found)."""
    lines = text.splitlines(keepends=True)
    target = "QSE_EXT=lab_host" if on else "QSE_EXT="
    found = False
    out: list[str] = []
    # the engine-mode branch's line is the LAST line whose stripped text is `QSE_EXT=` (chat mode
    # above it sets QSE_EXT=${QSE_EXT:-tandemapp.engine_ext}); enabling turns that line into
    # QSE_EXT=lab_host, disabling turns the last QSE_EXT=lab_host back.
    if on:
        for i in range(len(lines) - 1, -1, -1):
            if lines[i].strip() == "QSE_EXT=":
                indent = lines[i][: len(lines[i]) - len(lines[i].lstrip())]
                nl = lines[i][len(lines[i].rstrip("\r\n")):]
                lines[i] = indent + "QSE_EXT=lab_host" + nl
                found = True
                break
    else:
        for i in range(len(lines) - 1, -1, -1):
            if lines[i].strip() == "QSE_EXT=lab_host":
                indent = lines[i][: len(lines[i]) - len(lines[i].lstrip())]
                nl = lines[i][len(lines[i].rstrip("\r\n")):]
                lines[i] = indent + "QSE_EXT=" + nl
                found = True
                break
    return "".join(lines), found


def _serve_env_is_lab_only(repo: str) -> bool:
    """True when the checkout's serve.env differs from HEAD only by the Lab host's one line
    (or not at all), so the Lab's own switch does not count as a dirty checkout."""
    rel = _serve_env_rel(repo)
    if rel is None:
        return False
    code, base = _git_raw(repo, ["show", f"HEAD:{rel}"])
    if code != 0:
        return False
    try:
        with open(os.path.join(repo, rel), "r", encoding="utf-8", errors="surrogateescape") as fh:
            work = fh.read()
    except OSError:
        return False
    host, _ = _rewrite_env_text(base, True)
    return work in (base, host)


def _rewrite_serve_env(cfg: dict, on: bool) -> bool:
    """Rewrite the one engine-mode `QSE_EXT=` line to `QSE_EXT=lab_host` (or back). Byte-exact
    otherwise; enabling and disabling leaves the file as it was."""
    path = _serve_env_path(cfg)
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError as exc:
        raise LabError(409, "serve_env", f"the engine's serve.env is not readable: {exc}") from None
    text = data.decode("utf-8", errors="surrogateescape")
    out_text, found = _rewrite_env_text(text, on)
    if not found:
        if on:
            raise LabError(409, "serve_env", "no engine-mode `QSE_EXT=` line found in the engine's serve.env; "
                                            "cannot switch the Lab host on")
        return False
    out = out_text.encode("utf-8", errors="surrogateescape")
    if out == data:
        return False
    _atomic_write(path, out)
    return True


def _lab_host_src() -> str | None:
    app_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cands = [os.environ.get("TANDEM_LAB_HOST_SRC") or "", os.path.join(lab_root(), "lab_host.py"),
             os.path.join(app_root, "lab_host.py"), os.path.join(app_root, "lab", "host", "lab_host.py"),
             os.path.normpath(os.path.join(app_root, "..", "..", "lab", "host", "lab_host.py")),
             os.path.normpath(os.path.join(app_root, "..", "lab", "host", "lab_host.py"))]
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


def _ensure_lab_host(cfg: dict, root: str) -> None:
    """Copy lab_host.py into the engine checkout root when it is not already there (inert when
    the Lab host is off). The engine's own copy, when present, is left alone; a copy this Lab
    installed is recorded in host.json (path + sha256) so disabling the host can remove it again."""
    repo = (cfg.get("engine_repo") or "").strip()
    if not repo:
        raise LabError(409, "not_configured", "engine_repo is not configured")
    dest = os.path.join(repo, "lab_host.py")
    if os.path.isfile(dest):
        return
    src = _lab_host_src()
    if not src:
        raise LabError(500, "lab_host_missing",
                       "lab_host.py is not in the engine checkout and no source was found "
                       "(set TANDEM_LAB_HOST_SRC or put lab_host.py in the Lab directory)")
    shutil.copyfile(src, dest)
    os.chmod(dest, 0o644)
    try:
        with open(dest, "rb") as fh:
            sha = hashlib.sha256(fh.read()).hexdigest()
        marker = {"repo": os.path.realpath(repo), "path": dest, "sha256": sha}
        _atomic_write(os.path.join(root, "host.json"), (json.dumps(marker, indent=2) + "\n").encode(), mode=0o600)
    except OSError:
        pass


def _remove_installed_lab_host(root: str) -> None:
    """Remove the lab_host.py this Lab installed (host.json's path + sha256), never a pre-existing
    file: a file whose bytes changed is the engine's now and stays."""
    marker = _read_json(os.path.join(root, "host.json"), None)
    if not isinstance(marker, dict):
        return
    path, sha = marker.get("path"), marker.get("sha256")
    try:
        if isinstance(path, str) and isinstance(sha, str) and os.path.isfile(path):
            with open(path, "rb") as fh:
                if hashlib.sha256(fh.read()).hexdigest() == sha:
                    os.remove(path)
    except OSError:
        pass
    try:
        os.remove(os.path.join(root, "host.json"))
    except OSError:
        pass

def _dropin_dir(cfg: dict) -> str:
    unit = _unit_name(cfg).removesuffix(".service")
    return os.path.join(_systemd_dir(), unit + ".service.d")


def _dropin_path(cfg: dict, name: str) -> str:
    return os.path.join(_dropin_dir(cfg), name)


def _env_escape(value: str) -> str:
    # a drop-in line is a systemd unit line: `%` starts a specifier there, and `%%` is one percent
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").replace("%", "%%")


def _write_dropin(cfg: dict, name: str, title: str, env: dict) -> str:
    path = _dropin_path(cfg, name)
    title = CONTROL_RE.sub(" ", str(title))       # never a newline or other control in a drop-in
    lines = [f"# TandemLLM Lab: {title}", "[Service]"]
    for k, v in env.items():
        lines.append(f'Environment="{_env_escape(k)}={_env_escape(v)}"')
    _mkdir(os.path.dirname(path))
    _atomic_write(path, ("\n".join(lines) + "\n").encode(), mode=0o644)
    return path


def _remove_dropin(cfg: dict, name: str) -> bool:
    path = _dropin_path(cfg, name)
    try:
        os.remove(path)
        return True
    except FileNotFoundError:
        return False


def _plugin_dropin(cfg: dict, pid: str, version: str, env: dict) -> str | None:
    name = f"50-lab-{pid}.conf"
    if not env:
        _remove_dropin(cfg, name)
        return None
    return _write_dropin(cfg, name, f"{pid} {version}", env)


def _host_dropin(cfg: dict, root: str) -> None:
    _write_dropin(cfg, "50-lab-host.conf", "lab host", {"TANDEM_LAB_DIR": root})


def set_host(cfg: dict, root: str, on: bool) -> bool:
    """Switch the Lab host on/off: serve.env's QSE_EXT line, lab_host.py, and the host drop-in."""
    changed = _rewrite_serve_env(cfg, on)
    if on:
        _ensure_lab_host(cfg, root)
        _host_dropin(cfg, root)
    else:
        _remove_dropin(cfg, "50-lab-host.conf")
        _remove_installed_lab_host(root)
    return changed


# ---------------------------------------------------------------------------- engine access
def _backend(svc, cfg: dict) -> dict:
    """The backend the Lab talks to: config.backend_id else the first enabled TandemEngine."""
    try:
        backends = [b for b in svc.cfg.backends() if b.get("enabled") and b.get("kind") == "tandemllm"]
    except Exception:  # noqa: BLE001
        backends = []
    if not backends:
        raise LabError(503, "no_backend", "no enabled TandemEngine backend is configured")
    want = (cfg.get("backend_id") or "").strip()
    if want:
        for b in backends:
            if b.get("id") == want:
                return b
        raise LabError(503, "no_backend", f"configured backend {want!r} is not an enabled TandemEngine backend")
    return backends[0]


def _base_url(url: str) -> str:
    base = url.rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    return base


def _key(svc, bid: str):
    try:
        return svc.cfg.key_for(bid)
    except Exception:  # noqa: BLE001
        return None


class _StripKeyOnCrossOriginRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            old, target = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
            if (old.scheme, old.netloc) != (target.scheme, target.netloc):
                new.remove_header("Authorization")
        return new


_OPENER = urllib.request.build_opener(_StripKeyOnCrossOriginRedirect())


def _engine_call(svc, cfg: dict, method: str, path: str, body=None, *, timeout: float = 60.0):
    """Call the engine's /v1/lab/<path>; (status, doc) or LabError(502) when unreachable."""
    backend = _backend(svc, cfg)
    target = _base_url(backend["url"]) + ENGINE + path
    raw = json.dumps(body).encode() if body is not None else None
    headers = {"Accept": "application/json"}
    if raw is not None:
        headers["Content-Type"] = "application/json"
    key = _key(svc, backend["id"])
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(target, data=raw, headers=headers, method=method)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read(16 * 1024 * 1024) or b"{}")
    except urllib.error.HTTPError as exc:
        data = exc.read(16 * 1024 * 1024) if exc.fp is not None else b""
        try:
            return exc.code, json.loads(data or b"{}")
        except ValueError:
            return exc.code, {"error": {"type": "bad_gateway", "message": f"non-JSON answer ({exc.code})"}}
    except Exception as exc:  # noqa: BLE001
        raise LabError(502, "engine_unreachable", f"the engine backend {backend['id']!r} is unreachable: {exc}") from None


def _health_url(svc, cfg: dict) -> str:
    backend = _backend(svc, cfg)
    return _base_url(backend["url"]) + "/health"


def _health_ok(svc, cfg: dict, timeout: float = 3.0) -> bool:
    try:
        req = urllib.request.Request(_health_url(svc, cfg), headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return False
            doc = json.loads(resp.read(64 * 1024) or b"{}")
            return isinstance(doc, dict) and doc.get("status") == "ok"
    except Exception:  # noqa: BLE001
        return False


def _log_marker(repo: str | None) -> dict:
    """The newest engine log before a restart (path and size): tracebacks already in it are from
    an earlier attempt and must not end the new wait."""
    if not repo:
        return {"path": "", "size": 0}
    try:
        logs = [os.path.join(repo, "logs", n) for n in os.listdir(os.path.join(repo, "logs"))
                if n.startswith("engine-") and n.endswith(".log")]
        if not logs:
            return {"path": "", "size": 0}
        newest = max(logs, key=os.path.getmtime)
        return {"path": newest, "size": os.path.getsize(newest)}
    except OSError:
        return {"path": "", "size": 0}


def _traceback_in_log(repo: str | None, marker: dict | None) -> bool:
    """True when the engine's newest log has gained a Python traceback since `marker` (a fresh log
    or appended bytes): a start that raised can be rolled back without waiting out the timeout."""
    if not repo:
        return False
    marker = marker or {}
    try:
        logs = [os.path.join(repo, "logs", n) for n in os.listdir(os.path.join(repo, "logs"))
                if n.startswith("engine-") and n.endswith(".log")]
        if not logs:
            return False
        newest = max(logs, key=os.path.getmtime)
        size = os.path.getsize(newest)
        if newest == marker.get("path"):
            start = int(marker.get("size", 0))
            if size <= start:
                return False
        else:
            start = max(0, size - 256 * 1024)
        with open(newest, "rb") as fh:
            fh.seek(start)
            data = fh.read(1024 * 1024)
    except OSError:
        return False
    return b"Traceback (most recent call last):" in data


def _poll_health(svc, cfg: dict, *, timeout: float | None = None, interval: float | None = None,
                 crashed=None) -> bool:
    """Wait for the backend's /health. `crashed`, when given, is asked after each health miss: a
    new engine log with a Python traceback ends the wait early (the caller goes to the rollback
    path); the timeouts stay for the case with no traceback."""
    timeout = float(os.environ.get("TANDEM_LAB_HEALTH_TIMEOUT", "240")) if timeout is None else timeout
    interval = float(os.environ.get("TANDEM_LAB_HEALTH_INTERVAL", "2")) if interval is None else interval
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if _health_ok(svc, cfg):
            return True
        if crashed is not None and crashed():
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(max(0.01, min(interval, deadline - time.monotonic())))


def _in_flight(svc, cfg: dict) -> dict:
    """Best-effort: what is running on the engine right now (for the confirm_restart refusal).

    Read from the engine's /health (`inflight: {waiting, running}`), a small JSON answer. The
    live view (/v1/dashboard/live) is a streaming response: reading it blocked a real enable
    request for minutes on the side engine (measured 2026-12-30), so it is not used here."""
    try:
        backend = _backend(svc, cfg)
    except LabError:
        return {"backend": None, "requests": None, "note": "no engine backend is configured"}
    url = _base_url(backend["url"]) + "/health"
    try:
        headers = {"Accept": "application/json"}
        key = _key(svc, backend["id"])
        if key:
            headers["Authorization"] = f"Bearer {key}"
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=4.0) as resp:
            doc = json.loads(resp.read(256 * 1024) or b"{}")
        n = None
        if isinstance(doc, dict):
            inflight = doc.get("inflight")
            if isinstance(inflight, dict):
                vals = (inflight.get("running"), inflight.get("waiting"))
                if all(isinstance(v, int) for v in vals):
                    n = sum(vals)
            elif isinstance(doc.get("in_flight"), int):
                n = doc["in_flight"]
        return {"backend": backend["id"], "requests": n, "source": "/health",
                "note": "restarting the engine interrupts every request in flight"}
    except Exception as exc:  # noqa: BLE001
        return {"backend": backend["id"], "requests": None,
                "note": f"restarting the engine interrupts every request in flight (engine /health: {type(exc).__name__})"}


# ---------------------------------------------------------------------------- git & the patch stack
def _git_env() -> dict:
    """git's environment for the Lab's own commits on the engine checkout: who they are is the
    operator's choice (TANDEM_LAB_GIT_NAME and TANDEM_LAB_GIT_EMAIL), and a neutral Lab identity
    when nothing is set. No person's name or address is written into this file."""
    env = dict(os.environ)
    name = (os.environ.get("TANDEM_LAB_GIT_NAME") or "").strip() or "TandemLLM Lab"
    email = (os.environ.get("TANDEM_LAB_GIT_EMAIL") or "").strip() or "lab@tandemllm.invalid"
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
                "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email})
    return env


def _git_raw(repo: str, args: list[str], *, timeout: float = 60.0) -> tuple[int, str]:
    """git stdout, unstripped (for file contents such as `show HEAD:ops/serve.env`)."""
    try:
        proc = subprocess.run(["git", *GIT_SAFE_ENGINE, *args], cwd=repo, capture_output=True, text=True,
                              timeout=timeout, check=False, env=_git_env())
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return 127, ""
    return proc.returncode, proc.stdout or ""


def _git(repo: str, args: list[str], *, timeout: float = 120.0, check: bool = True) -> tuple[int, str]:
    try:
        proc = subprocess.run(["git", *GIT_SAFE_ENGINE, *args], cwd=repo, capture_output=True, text=True,
                              timeout=timeout, check=False, env=_git_env())
    except FileNotFoundError:
        raise LabError(500, "git", "git is not installed") from None
    except subprocess.TimeoutExpired:
        raise LabError(500, "git", f"git {' '.join(args[:3])} timed out") from None
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if check and proc.returncode != 0:
        raise LabError(409, "git", f"git {' '.join(args[:2])} failed: {out[:600]}")
    return proc.returncode, out


def _require_repo(cfg: dict) -> str:
    repo = (cfg.get("engine_repo") or "").strip()
    if not repo:
        raise LabError(409, "not_configured", "engine_repo is not configured (POST /v1/dashboard/lab/config)")
    if not os.path.isdir(repo) or not os.path.isdir(os.path.join(repo, ".git")):
        raise LabError(409, "not_configured", f"engine_repo {repo!r} is not a git checkout")
    return repo


def _dirty_tracked(repo: str) -> str:
    code, out = _git(repo, ["status", "--porcelain", "--untracked-files=no"], check=False)
    return out if code == 0 else ""


def _require_clean(repo: str) -> None:
    dirty = _dirty_tracked(repo)
    if not dirty:
        return
    bad: list[str] = []
    for ln in dirty.splitlines():
        parts = ln.strip().split(None, 1)
        path = parts[1].strip() if len(parts) == 2 else ln.strip()
        if path in SERVE_ENV_RELS and _serve_env_is_lab_only(repo):
            continue        # the Lab's own QSE_EXT=lab_host switch, not the user's change
        bad.append(path)
    if bad:
        names = ", ".join(bad[:8])
        raise LabError(409, "engine_dirty", f"the engine checkout has uncommitted changes: {names}")


def _branch(repo: str) -> str:
    code, out = _git(repo, ["symbolic-ref", "--short", "HEAD"], check=False)
    return out if code == 0 else ""


def _rev(repo: str, ref: str = "HEAD") -> str:
    code, out = _git(repo, ["rev-parse", ref], check=False)
    return out if code == 0 else ""


def _stack_path(root: str) -> str:
    return os.path.join(root, "stack.json")


def _read_stack(root: str) -> dict | None:
    doc = _read_json(_stack_path(root), None)
    return doc if isinstance(doc, dict) else None


def _write_stack(root: str, doc: dict | None) -> None:
    if doc is None:
        try:
            os.remove(_stack_path(root))
        except FileNotFoundError:
            pass
        return
    _atomic_write(_stack_path(root), (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode(), mode=0o600)


def _existing_patches(root: str, state: dict, pid: str) -> list[tuple[str, str]]:
    """[(id, patch path)] of the enabled patch plugins other than pid, in stack order."""
    stack = _read_stack(root) or {}
    order = [p for p in (stack.get("order") or []) if p != pid]
    out = []
    for q in order:
        entry = (state.get("plugins") or {}).get(q) or {}
        path = os.path.join(root, "plugins", q, "engine", f"{q}.patch")
        if entry.get("enabled") and os.path.isfile(path):
            out.append((q, path))
    return out


def _trial_stack(repo: str, root: str, state: dict, pid: str, patch: str, existing: list[tuple[str, str]],
                 run_unit=None):
    """Apply `patch` on a scratch worktree of the stack and test each existing patch's revert.

    Returns (requires, unit_result): the ids the new plugin depends on (their revert fails while
    the new patch is applied), and the result of `run_unit(worktree)` when given (run on the
    worktree with the new patch committed, after the revert checks)."""
    def inner(wt):
        code, out = _git(wt, ["apply", "--3way", patch], check=False)
        if code != 0:
            raise LabError(409, "merge_conflict", f"the patch does not merge onto the stack: {out[:600]}")
        with open(patch, "r", encoding="utf-8", errors="replace") as fh:
            ptext = fh.read()
        _add_paths(wt, ptext)
        _git(wt, ["commit", "-m", f"lab: trial {pid}"])
        requires: list[str] = []
        for q, qpath in existing:
            _git(wt, ["reset", "--hard", "HEAD"], check=False)
            rc, qout = _git(wt, ["apply", "-R", "--3way", qpath], check=False)
            if rc != 0:
                requires.append(q)
            _git(wt, ["reset", "--hard", "HEAD"], check=False)
        unit = run_unit(wt) if run_unit is not None else None
        return requires, unit
    return _with_worktree(repo, root, inner)


def _add_paths(repo: str, text: str) -> None:
    """Stage only the files the patch touches (never ops/serve.env, lab_host.py or anything the
    user left in the checkout)."""
    files = list(dict.fromkeys(patch_files(text) + patch_new_files(text)))
    if files:
        _git(repo, ["add", "--", *files])


def _commit_files(repo: str, commit: str) -> list[str]:
    code, out = _git(repo, ["diff-tree", "--no-commit-id", "--name-only", "-r", commit], check=False)
    return [ln.strip() for ln in out.splitlines() if ln.strip()] if code == 0 else []


def _apply_patch_commit(repo: str, root: str, pid: str, patch: str, text: str, version: str) -> tuple[str, str]:
    """Apply + commit one plugin patch on lab/stack; (commit, previous tip)."""
    prev = _rev(repo, "HEAD")
    code, out = _git(repo, ["apply", "--3way", patch], check=False)
    if code != 0:
        _git(repo, ["reset", "--hard", prev], check=False)
        for f in patch_new_files(text):
            try:
                os.remove(os.path.join(repo, f))
            except OSError:
                pass
        raise LabError(409, "merge_conflict", f"the patch does not apply: {out[:600]}")
    try:
        _add_paths(repo, text)
        _git(repo, ["commit", "-m", f"lab: {pid} {version}"])
    except LabError:
        _git(repo, ["reset", "--hard", prev], check=False)
        for f in patch_new_files(text):
            try:
                os.remove(os.path.join(repo, f))
            except OSError:
                pass
        raise
    return _rev(repo, "HEAD"), prev


def _revert_patch_commit(repo: str, commit: str) -> str:
    prev = _rev(repo, "HEAD")
    code, out = _git(repo, ["revert", "--no-commit", commit], check=False)
    if code != 0:
        _git(repo, ["revert", "--abort"], check=False)
        _git(repo, ["reset", "--hard", prev], check=False)
        raise LabError(409, "revert_conflict", f"the plugin cannot be reverted with the current stack: {out[:600]}")
    try:
        # `git revert --no-commit` already wrote the revert (including a deleted file the patch
        # created) into the index: commit that as it stands. `git add -- <path>` on a deleted path
        # fails ("pathspec ... did not match any files"), which blocked a real disable on the side
        # engine (measured 2026-12-30: the expert-reduction patch adds tests/test_moe_topk_alpha.py).
        _git(repo, ["commit", "-m", f"lab: revert {commit[:9]}"])
    except LabError:
        _git(repo, ["reset", "--hard", prev], check=False)
        raise
    return _rev(repo, "HEAD")


def _prepare_stack(repo: str, root: str) -> dict:
    """Make the checkout sit on lab/stack (creating it from the base branch when needed)."""
    _require_clean(repo)
    stack = _read_stack(root)
    branch = _branch(repo)
    if stack is None:
        if branch == "lab/stack":
            raise LabError(409, "stack_state", "lab/stack exists but the Lab stack state is missing; "
                                               "check the engine checkout by hand")
        base_commit = _rev(repo, "HEAD")
        # a detached HEAD (e.g. origin/main, as the side engine is pinned) is a base too: the Lab
        # records that there is no branch and returns the checkout to the same commit when done
        stack = {"base_branch": branch, "base_commit": base_commit, "tip": base_commit, "order": []}
        _git(repo, ["checkout", "-b", "lab/stack", base_commit])
        _write_stack(root, stack)
        return stack
    if branch == "lab/stack":
        if _rev(repo, "HEAD") != stack.get("tip"):
            raise LabError(409, "stack_moved", "the engine's lab/stack branch moved since the Lab last wrote it")
        return stack
    if not branch:
        if stack.get("base_branch") or _rev(repo, "HEAD") != stack.get("base_commit"):
            raise LabError(409, "base_moved", "the engine checkout is detached at a commit other than "
                                              "the Lab stack's base; re-validation is not implemented")
        _git(repo, ["checkout", "lab/stack"])
        if _rev(repo, "HEAD") != stack.get("tip"):
            raise LabError(409, "stack_moved", "the engine's lab/stack branch moved since the Lab last wrote it")
        return stack
    if branch == stack.get("base_branch"):
        if _rev(repo, "HEAD") != stack.get("base_commit"):
            raise LabError(409, "base_moved", "the engine's base branch moved since the Lab stack was made; "
                                              "re-validation is not implemented — reset the checkout or clear the stack")
        _git(repo, ["checkout", "lab/stack"])
        if _rev(repo, "HEAD") != stack.get("tip"):
            raise LabError(409, "stack_moved", "the engine's lab/stack branch moved since the Lab last wrote it")
        return stack
    raise LabError(409, "stack_state", f"the engine checkout is on {branch!r}; expected "
                                       f"{stack.get('base_branch')!r} or 'lab/stack' (re-validation after an upgrade is not implemented)")


def _maybe_teardown_stack(repo: str, root: str) -> None:
    """When no patch plugin remains enabled, return the checkout to its base branch."""
    stack = _read_stack(root)
    if not stack or stack.get("order"):
        return
    base_branch, base_commit = stack.get("base_branch"), stack.get("base_commit")
    if not base_commit:
        return
    if _rev(repo, "HEAD") != _rev(repo, "lab/stack"):
        _git(repo, ["checkout", "lab/stack"])
    if base_branch:
        _git(repo, ["checkout", base_branch])
    else:
        _git(repo, ["checkout", "--detach", base_commit])     # the base was a detached commit
    if _rev(repo, "HEAD") == base_commit:
        _git(repo, ["branch", "-D", "lab/stack"], check=False)
    _write_stack(root, None)


# ---------------------------------------------------------------------------- plugin tests
_TESTS_TIMEOUT = 300.0


def _tail(text: str, limit: int = 2000) -> str:
    text = (text or "").strip()
    return text[-limit:]


def _not_run(reason: str) -> dict:
    return {"status": "not run", "command": "", "code": None, "output": "", "reason": reason}


def _result_status(entry: dict | None) -> tuple[bool | None, str]:
    st = (entry or {}).get("status") or "not run"
    return (True if st == "passed" else False if st == "failed" else None), st


def _results(root: str) -> dict:
    doc = _read_json(os.path.join(root, "tests.json"), {})
    return doc if isinstance(doc, dict) else {}


def _save_result(root: str, pid: str, key: str, result: dict) -> None:
    doc = _results(root)
    slot = doc.get(pid) if isinstance(doc.get(pid), dict) else {}
    slot = dict(slot)
    slot[key] = result
    doc[pid] = slot
    try:
        _atomic_write(os.path.join(root, "tests.json"),
                      (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode(), mode=0o600)
    except OSError:
        pass


def _drop_results(root: str, pid: str) -> None:
    doc = _results(root)
    if pid in doc:
        doc.pop(pid, None)
        try:
            _atomic_write(os.path.join(root, "tests.json"),
                          (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode(), mode=0o600)
        except OSError:
            pass


def _plugin_results(root: str, pid: str) -> dict:
    doc = _results(root)
    slot = doc.get(pid) if isinstance(doc.get(pid), dict) else {}
    return {"unit": slot.get("unit") or _not_run("tests.unit has not run"),
            "verify": slot.get("verify") or _not_run("tests.verify has not run")}


def _test_env(plugin_dir: str, engine_url: str, tmpbin: str) -> dict:
    """The environment a plugin's test command gets: the interpreter's directory first on PATH, the
    plugin and the engine it is for, CPU only, and nothing else of the app's process. A plugin's
    code never sees the proxy's secrets, tokens or session state."""
    return {
        "PATH": tmpbin + os.pathsep + "/usr/local/bin:/usr/bin:/bin",
        "HOME": os.path.expanduser("~"),
        "LANG": "C.UTF-8",
        "TMPDIR": tempfile.gettempdir(),
        "TANDEM_LAB_PLUGIN_DIR": str(plugin_dir),
        "TANDEM_LAB_ENGINE": engine_url or "",
        "CUDA_VISIBLE_DEVICES": "",
    }


def _run_manifest_tests(interpreter: str, command: str, plugin_dir: str, engine_url: str, cwd: str,
                        *, timeout: float = _TESTS_TIMEOUT) -> dict:
    """Run a manifest test command in `cwd` (the scratch worktree) with the configured interpreter:
    `python` and `python3` on PATH point at it; TANDEM_LAB_PLUGIN_DIR and TANDEM_LAB_ENGINE name
    the plugin and the engine; CUDA_VISIBLE_DEVICES is empty (CPU only); the environment is
    `_test_env`'s and nothing more; timeout 300 s. Never raises for a failing command: the result
    carries status, command, exit code and the output tail."""
    tmpbin = tempfile.mkdtemp(prefix="lab-bin-")
    try:
        for name in ("python", "python3"):
            link = os.path.join(tmpbin, name)
            try:
                os.symlink(interpreter, link)
            except OSError:
                shutil.copyfile(interpreter, link)
                os.chmod(link, 0o755)
        env = _test_env(plugin_dir, engine_url, tmpbin)
        t0 = time.time()
        try:
            proc = subprocess.run(["/bin/bash", "-c", command], cwd=cwd, env=env, capture_output=True,
                                  text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            out = (exc.stdout or "") + (exc.stderr or "")
            if isinstance(out, bytes):
                out = out.decode("utf-8", "replace")
            return {"status": "failed", "command": command, "code": 124, "output": _tail(out),
                    "reason": f"timed out after {timeout:.0f} s", "seconds": round(time.time() - t0, 1)}
        except OSError as exc:
            return {"status": "failed", "command": command, "code": None,
                    "output": _tail(f"{type(exc).__name__}: {exc}"),
                    "reason": "the test command could not be started"}
        out = (proc.stdout or "") + (proc.stderr or "")
        return {"status": "passed" if proc.returncode == 0 else "failed", "command": command,
                "code": proc.returncode, "output": _tail(out), "seconds": round(time.time() - t0, 1)}
    finally:
        shutil.rmtree(tmpbin, ignore_errors=True)


def _with_worktree(repo: str, root: str, fn):
    """Run `fn(worktree_path)` on a detached scratch worktree at the stack tip (or HEAD), then
    remove it."""
    tmp = tempfile.mkdtemp(prefix="lab-trial-")
    wt = os.path.join(tmp, "wt")
    try:
        stack = _read_stack(root) or {}
        _git(repo, ["worktree", "add", "--detach", wt, stack.get("tip") or "HEAD"], timeout=180.0)
        return fn(wt)
    finally:
        _git(repo, ["worktree", "remove", "--force", wt], check=False)
        _git(repo, ["worktree", "prune"], check=False)
        shutil.rmtree(tmp, ignore_errors=True)


def _engine_base(svc, cfg: dict) -> str:
    """The engine's base URL (no /v1) for TANDEM_LAB_ENGINE; '' when no backend is configured."""
    try:
        backend = _backend(svc, cfg)
    except LabError:
        return ""
    return _base_url(str(backend.get("url") or ""))


def _stored_verify(root: str, pid: str) -> dict:
    """The plugin's saved tests.verify result. Enabling runs no plugin code, so it is what the
    last on-request run left (or 'not run')."""
    return _plugin_results(root, pid).get("verify") or _not_run("tests.verify has not run")


# ---------------------------------------------------------------------------- plugin install
def _plugin_dir(root: str, pid: str) -> str:
    return os.path.join(root, "plugins", pid)


def _valid_url(url: str) -> str:
    """An https URL whose host resolves to public addresses. file://, a plain path, credentials in
    the URL, loopback, link-local and private addresses are refused: an install must not reach the
    box's own services or the LAN."""
    url = (url or "").strip()
    if not url:
        raise LabError(400, "bad_request", "url is required")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise LabError(400, "bad_request", "install from an https URL")
    if parts.username or parts.password:
        raise LabError(400, "bad_request", "the URL may not carry credentials")
    try:
        port = parts.port or 443
    except ValueError:
        raise LabError(400, "bad_request", "the URL's port is not a number") from None
    try:
        infos = socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise LabError(400, "bad_request", f"the host {parts.hostname!r} does not resolve: {exc}") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        mapped = getattr(ip, "ipv4_mapped", None)          # ::ffff:10.0.0.1 is 10.0.0.1
        if not ip.is_global or (mapped is not None and not mapped.is_global):
            raise LabError(400, "bad_request",
                           f"the host {parts.hostname} resolves to the non-public address {ip}")
    return url


def _check_size(root: str, what: str) -> None:
    """Refuse a cloned repository that is too large in all or in one file (a plugin is text)."""
    total = 0
    for base, _dirs, names in os.walk(root):
        for n in names:
            path = os.path.join(base, n)
            try:
                size = os.lstat(path).st_size
            except OSError:
                continue
            if size > MAX_FILE_BYTES:
                raise LabError(413, "too_large", f"{what}: {os.path.relpath(path, root)} is {size} bytes "
                                                f"(the limit for one file is {MAX_FILE_BYTES})")
            total += size
            if total > MAX_CLONE_BYTES:
                raise LabError(413, "too_large", f"{what} is larger than {MAX_CLONE_BYTES} bytes")


def _dir_bytes(root: str) -> int:
    total = 0
    for base, _dirs, names in os.walk(root):
        for n in names:
            try:
                total += os.lstat(os.path.join(base, n)).st_size
            except OSError:
                pass
    return total


def _clone(url: str, ref: str | None, dest: str) -> None:
    args = [*GIT_SAFE, "clone", "--depth", "1", "--no-recurse-submodules"]
    if ref:
        args += ["--branch", ref]
    args += ["--", url, dest]
    env = dict(os.environ)
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/true"})
    try:
        proc = subprocess.Popen(["git", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    except FileNotFoundError:
        raise LabError(500, "git", "git is not installed") from None
    # the cap holds while the clone runs, not only after it: a repository that grows past it is
    # stopped, so a huge blob cannot fill the disk first
    deadline = time.monotonic() + 300
    over = False
    while True:
        try:
            out, err = proc.communicate(timeout=1)
            break
        except subprocess.TimeoutExpired:
            if os.path.isdir(dest) and _dir_bytes(dest) > MAX_CLONE_BYTES:
                over = True
                proc.kill()
                out, err = proc.communicate()
                break
            if time.monotonic() > deadline:
                proc.kill()
                proc.communicate()
                raise LabError(504, "clone_timeout", "the repository clone timed out") from None
    if over:
        raise LabError(413, "too_large", f"the plugin repository is larger than {MAX_CLONE_BYTES} bytes")
    if proc.returncode != 0:
        raise LabError(400, "clone_failed", f"git clone failed: {(err or out).strip()[:600]}")
    _check_size(dest, "the plugin repository")


def _plugin_src(repo_dir: str, subdir: str | None) -> str:
    """The plugin directory inside a clone: the root, or `subdir` under it, with the same checks
    install makes (no symlink on the way, nothing outside the clone, a lab.toml at the end)."""
    src = repo_dir if not subdir else os.path.join(repo_dir, subdir)
    if subdir:
        cur = repo_dir
        for part in subdir.replace("\\", "/").split("/"):
            cur = os.path.join(cur, part)
            if os.path.islink(cur):
                raise LabError(400, "symlink", f"symlinks are not allowed: the subdir {subdir!r} goes through one")
    if os.path.islink(src):
        raise LabError(400, "symlink", "symlinks are not allowed: the plugin directory is one")
    real_repo, real_src = os.path.realpath(repo_dir), os.path.realpath(src)
    if not (real_src == real_repo or real_src.startswith(real_repo + os.sep)):
        raise LabError(400, "bad_request", "subdir leaves the repository")
    if not os.path.isdir(src):
        raise LabError(400, "bad_plugin", f"no plugin at subdir {subdir!r}")
    if not os.path.isfile(_manifest_path(src)):
        raise LabError(400, "bad_plugin", "no lab.toml at the repository root or the subdir")
    return src


def _source_of(entry: dict) -> tuple[str, str, str]:
    """(url, ref, subdir) an installed plugin came from: the entry's own fields, else its `source`
    line (`url@ref#subdir`) for an entry written before they existed."""
    url = str(entry.get("source_url") or "")
    ref = str(entry.get("source_ref") or "")
    subdir = str(entry.get("source_subdir") or "")
    if not url:
        src = str(entry.get("source") or "")
        if "#" in src:
            src, _, subdir = src.rpartition("#")
        if "@" in src and not src.rsplit("@", 1)[1].count("/"):
            src, _, ref = src.rpartition("@")
        url = src
    return url, ref, subdir


def install_plugin(svc, body: dict, *, actor: str = "local", root: str | None = None) -> dict:
    """Clone, validate and install a plugin disabled. No plugin code runs here: the tests are run
    when the operator asks for them (`POST /plugins/<id>/tests`). Config's engine_repo is used for
    the patch-stack check of a patch plugin."""
    root = root or lab_root()
    cfg = read_config(root)
    if not isinstance(body, dict):
        raise LabError(400, "bad_request", "the body is {url, ref?, subdir?}")
    extra = set(body) - {"url", "ref", "subdir"}
    if extra:
        raise LabError(400, "bad_request", f"unknown fields: {', '.join(sorted(extra))}")
    url = _valid_url(str(body.get("url") or ""))
    ref = body.get("ref")
    subdir = body.get("subdir")
    for key, val in (("ref", ref), ("subdir", subdir)):
        if val is not None and (not isinstance(val, str) or not val.strip()):
            raise LabError(400, "bad_request", f"{key} must be a non-empty string")
    if subdir is not None:
        if subdir.startswith("/") or ".." in subdir.replace("\\", "/").split("/"):
            raise LabError(400, "bad_request", "subdir must stay inside the repository")
    tmp = tempfile.mkdtemp(prefix="lab-install-")
    try:
        repo_dir = os.path.join(tmp, "repo")
        _clone(url, ref, repo_dir)
        src = _plugin_src(repo_dir, subdir)
        facts = validate_plugin(src)
        pid = facts["id"]
        dest = _plugin_dir(root, pid)
        state = read_state(root)
        if os.path.exists(dest) or pid in state["plugins"]:
            raise LabError(409, "conflict", f"plugin {pid!r} is already installed")
        # the stack check (protocol 8.2) for a patch: merges with the stack and the enabled
        # patches stay revertable
        # no repository command runs at install: a plugin is installed in its off state, and its
        # tests are run when the operator asks for them (POST /plugins/<id>/tests)
        unit_result: dict = _not_run("tests.unit has not run (install runs no plugin code)")
        # the stack check (protocol 8.2) for a patch: merges with the stack and the enabled
        # patches stay revertable
        if facts["has_patch"]:
            if not cfg.get("engine_repo"):
                raise LabError(400, "not_configured", "engine_repo must be configured before installing a patch plugin")
            repo = _require_repo(cfg)
            _require_clean(repo)
            existing = _existing_patches(root, state, pid)
            patch_path = os.path.join(src, "engine", f"{pid}.patch")
            _requires, _u = _trial_stack(repo, root, state, pid, patch_path, existing)
        _mkdir(os.path.join(root, "plugins"))
        stage = os.path.join(root, "plugins", f".{pid}.installing")
        if os.path.exists(stage):
            shutil.rmtree(stage)
        # symlinks were refused by validate_plugin above; copy them as links (never dereference)
        shutil.copytree(src, stage, symlinks=True, ignore=shutil.ignore_patterns(".git", "__pycache__", "node_modules"))
        os.replace(stage, dest)
        entry = {
            "version": str((facts["plugin"] or {}).get("version") or ""),
            "kind": facts["kind"],
            "reload": facts["reload"],
            "enabled": False,
            "installed_at": _now(),
            "source": url + (f"@{ref}" if ref else "") + (f"#{subdir.strip('/')}" if subdir else ""),
            "source_url": url, "source_ref": ref or "", "source_subdir": subdir or "",
            "files": facts["patch_files"] if facts["has_patch"] else facts["files"],
            "requires": [],
            "needs": list(facts.get("needs") or []),
        }
        def add(st):
            st["plugins"][pid] = entry
        update_state(root, add)
        _save_result(root, pid, "unit", unit_result)
        _save_result(root, pid, "verify", _not_run("tests.verify has not run"))
        audit(root, actor, "install", pid, entry["version"], "ok", source=entry["source"])
        return {"ok": True, "plugin": plugin_summary(root, pid, facts=facts),
                "tests": {"unit": unit_result, "verify": _not_run("tests.verify has not run")}}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def update_plugin(svc, pid: str, *, actor: str = "local", root: str | None = None) -> dict:
    """Re-install an installed plugin from its own source, in its off state: the plugin must be
    disabled, the new files are validated and replace the old ones in one step, and nothing of the
    plugin runs here."""
    root = root or lab_root()
    state = read_state(root)
    entry = (state["plugins"] or {}).get(pid)
    if entry is None:
        raise LabError(404, "not_found", f"no plugin {pid!r}")
    if entry.get("enabled"):
        raise LabError(409, "enabled", f"disable {pid!r} before updating it", plugin=pid)
    url, ref, subdir = _source_of(entry)
    if not url:
        raise LabError(409, "no_source", f"{pid!r} has no recorded source to update from", plugin=pid)
    tmp = tempfile.mkdtemp(prefix="lab-update-")
    try:
        repo_dir = os.path.join(tmp, "repo")
        _clone(_valid_url(url), ref or None, repo_dir)
        src = _plugin_src(repo_dir, subdir or None)
        facts = validate_plugin(src)
        if facts["id"] != pid:
            raise LabError(409, "conflict", f"the source now holds plugin {facts['id']!r}, not {pid!r}")
        plugins = os.path.join(root, "plugins")
        dest = _plugin_dir(root, pid)
        stage = os.path.join(plugins, f".{pid}.updating")
        old = os.path.join(plugins, f".{pid}.previous")
        os.makedirs(plugins, exist_ok=True)
        if os.path.isdir(old) and not os.path.exists(dest):
            os.replace(old, dest)        # an update was interrupted between its two renames: the old files are back
        for path in (stage, old):
            if os.path.exists(path):
                shutil.rmtree(path)
        shutil.copytree(src, stage, symlinks=True,
                        ignore=shutil.ignore_patterns(".git", "__pycache__", "node_modules"))
        os.replace(dest, old)
        try:
            os.replace(stage, dest)
        except OSError:
            os.replace(old, dest)        # the old files are back; the update did not happen
            raise
        shutil.rmtree(old, ignore_errors=True)
        old_version = str(entry.get("version") or "")
        new_version = str((facts["plugin"] or {}).get("version") or "")

        def change(st):
            e = st["plugins"][pid]
            e.update({"version": new_version, "kind": facts["kind"], "reload": facts["reload"],
                      "files": facts["patch_files"] if facts["has_patch"] else facts["files"],
                      "needs": list(facts.get("needs") or []), "updated_at": _now(),
                      "source_url": url, "source_ref": ref, "source_subdir": subdir})

        update_state(root, change)
        _drop_results(root, pid)
        known = updates_state(root)        # the registry's newer version is this one now
        if pid in known["updates"] and _version_key(new_version) >= _version_key(known["updates"][pid]):
            del known["updates"][pid]
            _atomic_write(_updates_path(root), (json.dumps(known, indent=2, sort_keys=True) + "\n").encode(),
                          mode=0o600)
        audit(root, actor, "update", pid, new_version, "ok", **{"from": old_version})
        return {"ok": True, "plugin": plugin_summary(root, pid, facts=facts),
                "updated_from": old_version, "updated_to": new_version}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run_plugin_tests(svc, pid: str, *, actor: str = "local", root: str | None = None) -> dict:
    """Run an installed plugin's tests on request: tests.unit in a scratch worktree of the engine
    checkout, and tests.verify when the plugin is enabled, both with the plain environment of
    `_test_env`. Nothing else runs plugin code."""
    root = root or lab_root()
    entry = (read_state(root).get("plugins") or {}).get(pid)
    if not ID_RE.match(pid) or entry is None:
        raise LabError(404, "not_found", f"no plugin {pid!r}")
    cfg = read_config(root)
    facts = plugin_facts(root, pid)
    out = {"id": pid}
    for which in ("unit", "verify"):
        cmd = _tests_cmd(facts["manifest"], which)
        if which == "verify" and not entry.get("enabled"):
            res = _not_run("tests.verify runs on an enabled plugin")
        elif not cmd:
            res = _not_run(f"tests.{which} is not set")
        elif not cfg.get("engine_python"):
            res = _not_run("engine_python is not configured")
        elif not cfg.get("engine_repo"):
            res = _not_run("engine_repo is not configured")
        else:
            try:
                repo = _require_repo(cfg)
                engine_url = _engine_base(svc, cfg)
                res = _with_worktree(repo, root, lambda wt, cmd=cmd: _run_manifest_tests(
                    cfg["engine_python"], cmd, _plugin_dir(root, pid), engine_url, wt))
            except LabError as exc:
                res = _not_run(f"the tests could not start: {exc.message}")
        _save_result(root, pid, which, res)
        out[which] = res
    audit(root, actor, "tests", pid, str((facts["plugin"] or {}).get("version") or ""),
          f"{out['unit'].get('status') or ''}/{out['verify'].get('status') or ''}")
    return out


def _version_key(version: str) -> tuple:
    """A sort key for MAJOR.MINOR.PATCH[-suffix]: a release sorts after its pre-releases, and a
    version that is not that shape sorts before every one."""
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)(?:[-+](.*))?$", str(version or "").strip())
    if not m:
        return (-1, 0, 0, 0, "")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), 0 if m.group(4) else 1, m.group(4) or "")


def _updates_path(root: str) -> str:
    return os.path.join(root, "updates.json")


def updates_state(root: str | None = None) -> dict:
    """The last update check: when it ran, and which installed plugins the registry has newer
    versions of ({id: latest version})."""
    root = root or lab_root()
    doc = _read_json(_updates_path(root), {})
    if not isinstance(doc, dict):
        doc = {}
    updates = doc.get("updates")
    return {"checked_at": str(doc.get("checked_at") or ""),
            "updates": {str(k): str(v) for k, v in updates.items()} if isinstance(updates, dict) else {}}


def check_updates(root: str | None = None, *, url: str | None = None) -> dict:
    """Ask the registry for the plugins' versions and remember which installed ones are behind."""
    root = root or lab_root()
    index = registry_index(root, url=url)
    latest = {}
    for item in index.get("plugins") or []:
        pid, version = str(item.get("id") or ""), str(item.get("version") or "")
        if ID_RE.match(pid) and version:
            latest[pid] = version
    state = read_state(root)
    updates = {}
    for pid, entry in (state.get("plugins") or {}).items():
        want = latest.get(pid)
        if want and _version_key(want) > _version_key(str(entry.get("version") or "")):
            updates[pid] = want
    out = {"checked_at": _now(), "updates": updates}
    _atomic_write(_updates_path(root), (json.dumps(out, indent=2, sort_keys=True) + "\n").encode(), mode=0o600)
    audit(root, "system", "update_check", "", "", "ok", found=len(updates))
    return out


_UPDATE_CHECK: dict = {"started": False}
_UPDATE_LOCK = threading.Lock()


def _update_check_due(root: str) -> bool:
    if (os.environ.get("TANDEM_LAB_UPDATE_CHECK") or "").strip().lower() == "off":
        return False
    try:
        last = datetime.datetime.strptime(updates_state(root)["checked_at"], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc)
    except ValueError:
        return True
    return (datetime.datetime.now(datetime.timezone.utc) - last).total_seconds() >= UPDATE_CHECK_S


def maybe_check_updates(root: str | None = None) -> None:
    """The daily check: one background fetch when the last one is older than a day. It is started
    from a Lab request, never at import, and TANDEM_LAB_UPDATE_CHECK=off turns it off. A check that
    fails still counts as the day's attempt (the known updates stay), so an unreachable registry is
    not asked again on every read."""
    root = root or lab_root()
    with _UPDATE_LOCK:
        if _UPDATE_CHECK["started"] or not _update_check_due(root):
            return
        _UPDATE_CHECK["started"] = True

    def run():
        try:
            check_updates(root)
        except Exception as exc:  # noqa: BLE001
            try:
                doc = updates_state(root)
                doc["checked_at"] = _now()
                _atomic_write(_updates_path(root), (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode(),
                              mode=0o600)
            except Exception:  # noqa: BLE001
                pass
            audit(root, "system", "update_check", "", "", "failed", reason=f"{type(exc).__name__}: {exc}")
        finally:
            with _UPDATE_LOCK:
                _UPDATE_CHECK["started"] = False

    threading.Thread(target=run, name="lab-update-check", daemon=True).start()


# ---------------------------------------------------------------------------- plugin views
def plugin_facts(root: str, pid: str) -> dict:
    dest = _plugin_dir(root, pid)
    if not os.path.isdir(dest):
        raise LabError(404, "not_found", f"no plugin {pid!r}")
    return validate_plugin(dest)


def plugin_summary(root: str, pid: str, *, facts: dict | None = None, engine_env: dict | None = None) -> dict:
    state = read_state(root)
    entry = (state["plugins"] or {}).get(pid)
    if entry is None:
        raise LabError(404, "not_found", f"no plugin {pid!r}")
    facts = facts or plugin_facts(root, pid)
    plug = facts["plugin"] or {}
    ui = facts["manifest"].get("ui") if isinstance(facts["manifest"].get("ui"), dict) else {}
    ks = knob_status(facts, engine_env)
    enabled = bool(entry.get("enabled"))
    results = _plugin_results(root, pid)
    upd = updates_state(root)
    latest = str((upd["updates"] or {}).get(pid) or "")
    return {
        "id": pid,
        "name": str(plug.get("name") or pid),
        "version": str(entry.get("version") or plug.get("version") or ""),
        "summary": str(plug.get("summary") or ""),
        "kind": entry.get("kind") or facts["kind"],
        "reload": entry.get("reload") or facts["reload"],
        "enabled": bool(entry.get("enabled")),
        "installed_at": entry.get("installed_at") or "",
        "source": entry.get("source") or "",
        "files": entry.get("files") or facts["files"],
        "requires": list(entry.get("requires") or []),
        "needs": list(facts.get("needs") or []),
        "stack_commit": entry.get("stack_commit") or "",
        "panel": bool(facts["has_app"]),
        "ui_element": str(ui.get("element") or "") if facts["has_app"] else "",
        "has_patch": facts["has_patch"],
        "has_ext": facts["has_ext"],
        "has_app": facts["has_app"],
        "env": sorted((facts.get("env") or {}).keys()),
        "knobs": ks["knobs"],
        "env_ok": ks["env_ok"] if enabled else None,
        "missing": ks["missing"] if enabled else [],
        "verify_ok": _result_status(results["verify"])[0],
        "verify": results["verify"],
        "unit": {k: results["unit"].get(k) for k in ("status", "command", "code")},
        "update_available": bool(latest),
        "latest_version": latest,
        "last_checked": upd["checked_at"],
    }


def list_plugins(root: str | None = None, engine_env: dict | None = None) -> dict:
    root = root or lab_root()
    state = read_state(root)
    out = []
    for pid in sorted(state.get("plugins") or {}):
        if not os.path.isdir(_plugin_dir(root, pid)):
            continue
        try:
            out.append(plugin_summary(root, pid, engine_env=engine_env))
        except LabError as exc:
            out.append({"id": pid, "name": pid, "error": exc.message, "requires": [], "enabled": bool(
                (state["plugins"].get(pid) or {}).get("enabled"))})
    return {"plugins": out, "epoch": state.get("epoch", "default"), "lab_dir": root}


def _skills(root: str, pid: str) -> list[dict]:
    base = os.path.join(_plugin_dir(root, pid), "skills")
    out = []
    if not os.path.isdir(base):
        return out
    for name in sorted(os.listdir(base)):
        path = os.path.join(base, name, "SKILL.md")
        if not os.path.isfile(path):
            continue
        head = {}
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read(4096)
            if text.startswith("---"):
                end = text.find("\n---", 3)
                if end > 0:
                    for line in text[3:end].splitlines():
                        key, sep, value = line.partition(":")
                        if sep and key.strip() in ("name", "description"):
                            head[key.strip()] = value.strip().strip('"')
        except OSError:
            continue
        out.append({"name": head.get("name") or name, "description": head.get("description") or "",
                    "path": f"skills/{name}/SKILL.md"})
    return out


def _read_text(root: str, pid: str, name: str, limit: int = 400_000) -> str:
    try:
        with open(os.path.join(_plugin_dir(root, pid), name), "r", encoding="utf-8", errors="replace") as fh:
            return fh.read(limit)
    except OSError:
        return ""


def describe_plugin(root: str, pid: str, engine_env: dict | None = None) -> dict:
    """The detail view: manifest, README, credits, paper, skills, files, audit lines."""
    if not ID_RE.match(pid):
        raise LabError(404, "not_found", "no such plugin")
    facts = plugin_facts(root, pid)
    summary = plugin_summary(root, pid, facts=facts, engine_env=engine_env)
    manifest = facts["manifest"]
    plug = facts["plugin"] or {}
    paper = plug.get("paper") if isinstance(plug.get("paper"), dict) else None
    entry = (read_state(root)["plugins"] or {}).get(pid) or {}
    return {
        "plugin": summary,
        "manifest": manifest,
        "readme": _read_text(root, pid, "README.md"),
        "credits": _read_text(root, pid, "CREDITS.md"),
        "paper": paper,
        "skills": _skills(root, pid),
        "files": facts["files"],
        "audit": audit_lines(root, pid),
        "tests": _plugin_results(root, pid),
        "stack_commit": entry.get("stack_commit") or "",
        "requires": list(entry.get("requires") or []),
    }


# ---------------------------------------------------------------------------- enable / disable
def _read_engine_env(runner, cfg: dict) -> dict | None:
    """The engine's effective environment via the runner (None: not configured / not found)."""
    repo = _repo(cfg)
    if not repo:
        return None
    try:
        env = runner.engine_env(repo)
    except Exception:  # noqa: BLE001
        return None
    return env if isinstance(env, dict) else None


def knob_status(facts: dict, env: dict | None) -> dict:
    """The plugin's [env] knobs against the engine's effective environment.

    env_ok: True when every declared knob has its declared value; False when a knob is missing or
    different; None when there are knobs and the engine's environment could not be read (or when
    there are no knobs and no environment was supplied)."""
    knobs = {str(k): str(v) for k, v in (facts.get("env") or {}).items()}
    if not knobs:
        return {"env_ok": True if env is not None else None, "knobs": knobs, "missing": [], "effective": {}}
    if env is None:
        return {"env_ok": None, "knobs": knobs, "missing": sorted(knobs), "effective": None}
    missing = sorted(k for k, v in knobs.items() if str(env.get(k)) != v)
    return {"env_ok": not missing, "knobs": knobs, "missing": missing,
            "effective": {k: env.get(k) for k in knobs}}


def _verify_engine(runner, svc, cfg: dict, facts: dict, crashed=None) -> tuple[bool, dict]:
    """After a restart: the backend answers /health AND the plugin's knobs are in the engine's
    effective environment (read from /proc/<pid>/environ, the same discovery as the restart).
    `crashed` (a traceback in the new engine log) ends the health wait early."""
    healthy = _poll_health(svc, cfg, crashed=crashed)
    env = _read_engine_env(runner, cfg) if healthy else None
    st = knob_status(facts, env)
    if st["knobs"]:
        if st["env_ok"] is None:
            st["env_ok"] = False          # knobs declared, environment unknown: not proven effective
        env_ok = bool(st["env_ok"])
    else:
        env_ok = True                     # nothing to verify in the environment
    st.update({"healthy": healthy, "env_ok": env_ok})
    return bool(healthy and env_ok), st


def _update_entry(root: str, pid: str, **changes) -> dict:
    out: dict = {}

    def change(st):
        entry = st["plugins"].setdefault(pid, {})
        entry.update(changes)
        out.update(entry)
    update_state(root, change)
    return out


def _bump_epoch(root: str, pid: str, manifest: dict, *, on: bool) -> None:
    declared = ""
    st = manifest.get("state") if isinstance(manifest, dict) else None
    if isinstance(st, dict):
        declared = str(st.get("epoch") or "")
    if not declared:
        return
    value = f"{declared}-{pid}-{int(time.time())}" if on else f"{declared}-off-{int(time.time())}"

    def change(state):
        state["epoch"] = value
    update_state(root, change)


def _plugin_manifest(root: str, pid: str) -> tuple[dict, dict]:
    facts = plugin_facts(root, pid)
    return facts, facts["manifest"]


def _needs_engine(facts: dict) -> bool:
    return bool(facts["has_patch"] or facts["has_ext"])


def _needs_restart(facts: dict, cfg: dict, *, host_on_now: bool) -> bool:
    if facts["has_patch"]:
        return True
    if not facts["has_ext"]:
        return False
    if facts["env"]:
        return True
    if facts["reload"] != "hot":
        return True
    return not host_on_now


def _confirm_message(pid: str, facts: dict, svinfo: dict) -> str:
    what = "patching the engine checkout and restarting" if facts["has_patch"] else "restarting the engine"
    n = svinfo.get("requests")
    now = f"{n} request(s) in flight" if isinstance(n, int) else "work in flight (engine /health unavailable)"
    return (f"enabling {pid!r} means {what} the engine; this interrupts {now}. "
            f"Pass confirm_restart=true to proceed.")


def enable_plugin(svc, pid: str, *, confirm_restart: bool = False, runner=None, root: str | None = None,
                  actor: str = "local", cfg: dict | None = None) -> dict:
    root = root or lab_root()
    cfg = cfg or read_config(root)
    runner = _runner(runner)
    state = read_state(root)
    entry = (state["plugins"] or {}).get(pid)
    if entry is None:
        raise LabError(404, "not_found", f"no plugin {pid!r}")
    facts = plugin_facts(root, pid)
    if entry.get("enabled"):
        return {"id": pid, "enabled": True, "restarted": False, "already": True, "reload": facts["reload"]}
    missing = [n for n in (facts.get("needs") or []) if not (state["plugins"].get(n) or {}).get("enabled")]
    if missing:
        audit(root, actor, "enable", pid, entry.get("version", ""), "refused", reason="needs_plugins")
        raise LabError(409, "needs_plugins", f"{pid} needs {', '.join(missing)} enabled first", plugin=pid,
                       needs=missing)
    for n in facts.get("needs") or []:
        # a needed plugin with an engine part has to be loaded there, not only switched on
        if not plugin_facts(root, n)["has_ext"]:
            continue
        try:
            st = _ENGINE_STATUS(svc, root)
        except LabError:
            continue                      # the engine cannot be asked: the enable itself will tell
        if not st.get("lab_host"):
            continue                      # no Lab host yet: this enable switches it on and restarts
        p = next((x for x in ((st.get("status") or {}).get("plugins") or []) if x.get("id") == n), None)
        if p is None or not p.get("loaded"):
            raise LabError(409, "needs_plugins",
                           f"{pid} needs {n} loaded in the engine, and it is not: "
                           f"{(p or {}).get('load_error') or 'not loaded'}", plugin=pid, needs=[n])
    host_on_now = host_on(cfg)
    restart = _needs_restart(facts, cfg, host_on_now=host_on_now)
    if restart and not confirm_restart:
        info = _in_flight(svc, cfg)
        audit(root, actor, "enable", pid, entry.get("version", ""), "refused", reason="needs_confirmation")
        raise LabError(409, "needs_confirmation", _confirm_message(pid, facts, info), plugin=pid,
                       reload=facts["reload"], confirm_restart=True, in_flight=info)
    version = str(entry.get("version") or facts["plugin"].get("version") or "")
    is_patch = facts["has_patch"]
    unit = ""
    if restart:
        unit = _unit_name(cfg)
    env_changed = False
    host_changed = False
    stack_changed = False
    patch_path = os.path.join(_plugin_dir(root, pid), "engine", f"{pid}.patch")
    requires: list[str] = []
    commit = ""
    old_entry = dict(entry)
    old_stack = _read_stack(root)
    old_epoch = state.get("epoch", "default")
    old_host = host_on_now
    try:
        if is_patch:
            repo = _require_repo(cfg)
            _require_clean(repo)
            stack = _prepare_stack(repo, root)
            existing = _existing_patches(root, state, pid)
            patch_text = facts["patch_text"]
            requires, _unit_unused = _trial_stack(repo, root, state, pid, patch_path, existing)
            commit, prev = _apply_patch_commit(repo, root, pid, patch_path, patch_text, version)
            stack_changed = True
            stack["order"] = [p for p in (stack.get("order") or []) if p != pid] + [pid]
            stack["tip"] = commit
            _write_stack(root, stack)
            _update_entry(root, pid, stack_commit=commit, files=facts["patch_files"], requires=requires)
        if facts["env"] and _needs_engine(facts):
            env_changed = bool(_plugin_dropin(cfg, pid, version, facts["env"]))
        if _needs_engine(facts) and not old_host:
            host_changed = set_host(cfg, root, True)
        if restart and not old_host and not host_changed and _needs_engine(facts):
            set_host(cfg, root, True)
        _bump_epoch(root, pid, facts["manifest"], on=True)
        _update_entry(root, pid, enabled=True, needs=list(facts.get("needs") or []))
        kstat: dict = {"env_ok": True, "knobs": dict(facts["env"]), "missing": [], "effective": {}}
        if restart:
            marker = _log_marker(_repo(cfg))
            try:
                runner.daemon_reload()
                runner.restart(unit, _repo(cfg))
                ok, kstat = _verify_engine(runner, svc, cfg, facts, crashed=_crash_cb(runner, cfg, marker))
            except LabError:
                ok, kstat = False, {"healthy": False, "env_ok": False, "knobs": dict(facts["env"]),
                                    "missing": sorted(facts["env"]), "effective": None}
            if not ok:
                # safe mode: the engine's Lab host loads no plugin, then one more restart
                _atomic_write(_safe_mode_path(root), b"")
                marker = _log_marker(_repo(cfg))
                try:
                    runner.restart(unit, _repo(cfg))
                    ok, kstat = _verify_engine(runner, svc, cfg, facts, crashed=_crash_cb(runner, cfg, marker))
                except LabError:
                    ok = False
                # a failed restart rolls the enable back, whether or not safe mode brought the engine
                # up: the plugin is what kept it down, and it is not left enabled
                logs = runner.log_tail(unit, _repo(cfg))
                rolled_back = _rollback_enable(svc, root, cfg, pid, old_entry, old_stack, old_epoch, old_host,
                                               facts, runner, unit,
                                               patch_text=(facts["patch_text"] if is_patch else ""))
                back = _restart_without_safe_mode(svc, root, cfg, runner, unit) if rolled_back else "down"
                audit(root, actor, "enable", pid, version, "rolled_back", reason="engine_unhealthy",
                      safe_mode=(back != "normal"))
                if not rolled_back:
                    raise LabError(503, "rollback_failed",
                                   f"the engine did not come back after enabling {pid!r}, and the rollback did "
                                   f"not finish: {pid!r} may still be enabled. Safe mode is on (the Lab host "
                                   f"loads no plugin). Last log lines follow.",
                                   plugin=pid, logs=logs, rolled_back=False, safe_mode=True, env_ok=False,
                                   knobs=kstat.get("knobs"), missing=kstat.get("missing"))
                if back == "down":
                    raise LabError(503, "engine_unhealthy",
                                   f"the engine did not come back after enabling {pid!r}; the enable was rolled "
                                   f"back and safe mode is on (the Lab host loads no plugin). Last log lines "
                                   f"follow.",
                                   plugin=pid, logs=logs, rolled_back=True, safe_mode=True, env_ok=False,
                                   knobs=kstat.get("knobs"), missing=kstat.get("missing"))
                if back == "safe":
                    raise LabError(503, "engine_unhealthy",
                                   f"the engine came back only in safe mode after enabling {pid!r}; the enable "
                                   f"was rolled back and the Lab host loads no plugin until safe mode is "
                                   f"cleared. Last log lines follow.",
                                   plugin=pid, logs=logs, rolled_back=True, safe_mode=True, env_ok=False,
                                   knobs=kstat.get("knobs"), missing=kstat.get("missing"))
                if kstat.get("healthy") and kstat.get("env_ok") is False:
                    missing = ", ".join(kstat.get("missing") or []) or "the plugin's knobs"
                    raise LabError(503, "knobs_missing",
                                   f"the engine came back after enabling {pid!r} but its environment lacks "
                                   f"{missing}; the enable was rolled back and the engine is back without it. "
                                   f"Last log lines follow.",
                                   plugin=pid, logs=logs, rolled_back=True, safe_mode=False, env_ok=False,
                                   knobs=kstat.get("knobs"), missing=kstat.get("missing"),
                                   effective=kstat.get("effective"))
                raise LabError(503, "engine_unhealthy",
                               f"the engine came back only without {pid!r}; the enable was rolled back and the "
                               f"engine is back without it. Last log lines follow.",
                               plugin=pid, logs=logs, rolled_back=True, safe_mode=False, env_ok=False,
                               knobs=kstat.get("knobs"), missing=kstat.get("missing"))
            engine_status = {}
            try:
                _, engine_status = _engine_call(svc, cfg, "GET", "/status")
            except LabError:
                engine_status = {}
            loaded = None
            for p in (engine_status.get("plugins") or []) if isinstance(engine_status, dict) else []:
                if isinstance(p, dict) and p.get("id") == pid:
                    loaded = bool(p.get("loaded"))
            verify = _stored_verify(root, pid)
            verify_ok, _vstatus = _result_status(verify)
            audit(root, actor, "enable", pid, version, "ok", restarted=True, loaded=loaded,
                  verify=verify.get("status"))
            return {"id": pid, "enabled": True, "restarted": True, "reload": facts["reload"],
                    "loaded": loaded, "requires": requires, "stack_commit": commit,
                    "env_ok": bool(kstat.get("env_ok")), "knobs": kstat.get("knobs", dict(facts["env"])),
                    "effective": kstat.get("effective"), "verify_ok": verify_ok, "verify": verify,
                    "tests": _plugin_results(root, pid),
                    "engine": engine_status if isinstance(engine_status, dict) else None}
        if facts["has_ext"]:
            # hot enable (the Lab host is already on)
            code, doc = _engine_call(svc, cfg, "POST", f"/plugins/{pid}/enable", {})
            if code != 200:
                _rollback_enable(svc, root, cfg, pid, old_entry, old_stack, old_epoch, old_host,
                                 facts, runner, unit, patch_text="")
                raise LabError(code, (doc.get("error") or {}).get("type") or "engine_refused",
                               (doc.get("error") or {}).get("message") or f"the engine answered HTTP {code}",
                               plugin=pid, engine=doc)
            loaded = None
            for p in (doc.get("plugins") or []) if isinstance(doc, dict) else []:
                if isinstance(p, dict) and p.get("id") == pid:
                    loaded = bool(p.get("loaded"))
            verify = _stored_verify(root, pid)
            verify_ok, _vstatus = _result_status(verify)
            audit(root, actor, "enable", pid, version, "ok", restarted=False, loaded=loaded,
                  verify=verify.get("status"))
            return {"id": pid, "enabled": True, "restarted": False, "reload": facts["reload"],
                    "loaded": loaded, "env_ok": True, "knobs": dict(facts["env"]), "effective": {},
                    "verify_ok": verify_ok, "verify": verify, "tests": _plugin_results(root, pid),
                    "engine": doc}
        verify = _stored_verify(root, pid)
        verify_ok, _vstatus = _result_status(verify)
        audit(root, actor, "enable", pid, version, "ok", restarted=False, verify=verify.get("status"))
        return {"id": pid, "enabled": True, "restarted": False, "reload": facts["reload"],
                "env_ok": True, "knobs": dict(facts["env"]), "effective": {},
                "verify_ok": verify_ok, "verify": verify, "tests": _plugin_results(root, pid)}
    except LabError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise LabError(500, "lab_error", f"{type(exc).__name__}: {exc}") from None


def _safe_mode_path(root: str) -> str:
    return os.path.join(root, "safe-mode")


def _restart_without_safe_mode(svc, root: str, cfg: dict, runner, unit: str) -> str:
    """After a rollback: the engine leaves safe mode only when it comes back without it. "normal"
    when it is back and normal; otherwise safe mode stays on (the Lab host loads no plugin) and the
    engine is restarted once more in it: "safe" when it answers then, "down" when it does not."""
    try:
        try:
            os.remove(_safe_mode_path(root))
        except OSError:
            pass
        runner.daemon_reload()
        runner.restart(unit, _repo(cfg))
        if _poll_health(svc, cfg):
            return "normal"
    except LabError:
        pass
    _atomic_write(_safe_mode_path(root), b"")
    try:
        runner.restart(unit, _repo(cfg))
        return "safe" if _poll_health(svc, cfg) else "down"
    except LabError:
        return "down"


def _rollback_enable(svc, root: str, cfg: dict, pid: str, old_entry: dict, old_stack: dict | None,
                     old_epoch: str, old_host: bool, facts: dict, runner, unit: str, *, patch_text: str) -> bool:
    """Undo an enable that left the engine unhealthy. The state goes first, so the plugin is off
    again whatever else fails; the stack, the drop-in and the host follow as far as they can.
    True when the state was restored."""
    restored = False
    try:
        def restore(st):
            if old_entry:
                st["plugins"][pid] = old_entry
            else:
                st["plugins"].pop(pid, None)
            st["epoch"] = old_epoch
        update_state(root, restore)
        restored = True
    except Exception:  # noqa: BLE001
        audit(root, "system", "enable", pid, "", "rollback_failed")
    try:
        if facts["has_patch"]:
            repo = _require_repo(cfg)
            now = _read_stack(root)
            cur = _rev(repo, "HEAD")
            if now and cur == (now.get("tip") or ""):
                target = (old_stack or {}).get("tip") or now.get("base_commit")
                if target:
                    _git(repo, ["reset", "--hard", target], check=False)
                    for f in patch_new_files(patch_text):
                        try:
                            os.remove(os.path.join(repo, f))
                        except OSError:
                            pass
                if old_stack:
                    _write_stack(root, old_stack)
                else:
                    now["tip"] = target or now.get("tip")
                    now["order"] = [q for q in (now.get("order") or []) if q != pid]
                    _write_stack(root, now)
                    _maybe_teardown_stack(repo, root)
            elif old_stack:
                _write_stack(root, old_stack)
        if facts["env"] and _needs_engine(facts):
            if old_entry.get("enabled"):
                _plugin_dropin(cfg, pid, old_entry.get("version", ""), facts["env"])
            else:
                _remove_dropin(cfg, f"50-lab-{pid}.conf")
        if _needs_engine(facts) and not old_host:
            try:
                set_host(cfg, root, False)
            except LabError:
                pass
    except Exception:  # noqa: BLE001
        audit(root, "system", "enable", pid, "", "rollback_incomplete")
    return restored


def _needs_of(root: str | None, q: str, entry: dict) -> list:
    """The plugins `q` needs: the state entry's list, else its manifest's (an entry written before
    the key existed)."""
    if "needs" in entry:
        return list(entry.get("needs") or [])
    if root is None:
        return []
    try:
        return list(plugin_facts(root, q).get("needs") or [])
    except LabError:
        return []


def _depends_on(state: dict, root: str | None, q: str, other: str) -> bool:
    """Does plugin `q` need `other` (the stack's `requires` or the manifest's `needs`)?"""
    e = (state.get("plugins") or {}).get(q) or {}
    return other in (e.get("requires") or []) or other in _needs_of(root, q, e)


def _dependants(state: dict, pid: str, root: str | None = None) -> list[str]:
    """Enabled plugins that cannot stay on without `pid`, directly or through another plugin."""
    out: set[str] = set()
    frontier = {pid}
    while frontier:
        q = frontier.pop()
        for other, e in (state.get("plugins") or {}).items():
            if other == pid or other in out or not e.get("enabled"):
                continue
            if _depends_on(state, root, other, q):
                out.add(other)
                frontier.add(other)
    return sorted(out)


def _cascade_order(state: dict, deps: list[str], root: str | None, rank: dict) -> list[str]:
    """The dependants in the order they go: a plugin before the ones it needs, so no refusal meets
    the cascade; among those ready, reverse stack order so the stack unwinds cleanly."""
    remaining = set(deps)
    order: list[str] = []
    while remaining:
        ready = sorted((q for q in remaining
                        if not any(_depends_on(state, root, o, q) for o in remaining if o != q)),
                       key=lambda q: (-rank.get(q, 0), q))
        if not ready:                     # a cycle: id order; the refusals will say what is left
            ready = sorted(remaining)
        order.extend(ready)
        remaining -= set(ready)
    return order


def disable_plugin(svc, pid: str, *, confirm_restart: bool = False, cascade: bool = False, runner=None,
                   root: str | None = None, actor: str = "local", cfg: dict | None = None) -> dict:
    root = root or lab_root()
    cfg = cfg or read_config(root)
    runner = _runner(runner)
    state = read_state(root)
    entry = (state["plugins"] or {}).get(pid)
    if entry is None:
        raise LabError(404, "not_found", f"no plugin {pid!r}")
    facts = plugin_facts(root, pid)
    if not entry.get("enabled"):
        return {"id": pid, "enabled": False, "restarted": False, "already": True, "reload": facts["reload"]}
    deps = _dependants(state, pid, root)
    if deps and not cascade:
        raise LabError(409, "needs_dependants",
                       f"{pid!r} is required by enabled plugin(s) {', '.join(deps)}; disable them first "
                       f"or pass cascade=true to disable all of them", plugin=pid, dependants=deps)
    order: list[str] = []
    if cascade:
        # dependants first (a plugin before the ones it needs, reverse stack order inside that),
        # then pid
        stack = _read_stack(root) or {}
        rank = {q: i for i, q in enumerate(stack.get("order") or [])}
        order = _cascade_order(state, deps, root, rank) + [pid]
    else:
        order = [pid]
    # decide what needs a restart before changing anything
    host_on_now = host_on(cfg)
    remaining = [q for q, e in (state.get("plugins") or {}).items()
                 if e.get("enabled") and q not in order]
    host_needed_after = any((plugin_facts(root, q)["has_patch"] or plugin_facts(root, q)["has_ext"])
                            for q in remaining)
    will_turn_off_host = host_on_now and not host_needed_after
    restart_any = will_turn_off_host or any(_needs_restart(plugin_facts(root, q), cfg, host_on_now=host_on_now)
                                            for q in order)
    if restart_any and not confirm_restart:
        info = _in_flight(svc, cfg)
        audit(root, actor, "disable", pid, entry.get("version", ""), "refused", reason="needs_confirmation")
        n = info.get("requests")
        now = (f"({n} request(s) in flight)") if isinstance(n, int) else "(work in flight; engine /health unavailable)"
        raise LabError(409, "needs_confirmation",
                       f"disabling {', '.join(order)} means restarting the engine; this interrupts "
                       f"the engine's in-flight work {now}. Pass confirm_restart=true to proceed.",
                       plugin=pid, reload=facts["reload"], confirm_restart=True, in_flight=info,
                       cascade=order)
    # snapshot for rollback
    snap = {q: dict((state["plugins"] or {}).get(q) or {}) for q in order}
    old_stack = _read_stack(root)
    old_epoch = state.get("epoch", "default")
    old_host = host_on_now
    unit = _unit_name(cfg) if restart_any else ""
    changed_host = False
    try:
        for q in order:
            qf = plugin_facts(root, q)
            qe = (read_state(root)["plugins"] or {}).get(q) or {}
            version = str(qe.get("version") or qf["plugin"].get("version") or "")
            if qf["has_patch"]:
                repo = _require_repo(cfg)
                _require_clean(repo)
                stack = _prepare_stack(repo, root)
                commit = qe.get("stack_commit") or ""
                if not commit:
                    raise LabError(409, "stack_state", f"{q!r} has no stack_commit recorded")
                _revert_patch_commit(repo, commit)
                stack["order"] = [p for p in (stack.get("order") or []) if p != q]
                stack["tip"] = _rev(repo, "HEAD")
                _write_stack(root, stack)
                _update_entry(root, q, enabled=False, stack_commit="", requires=[])
                _maybe_teardown_stack(repo, root)
            else:
                if qf["has_ext"] and not restart_any:
                    # a hot extension: the Lab host unloads it without a restart
                    code, doc = _engine_call(svc, cfg, "POST", f"/plugins/{q}/disable", {})
                    if code != 200:
                        raise LabError(code, (doc.get("error") or {}).get("type") or "engine_refused",
                                       (doc.get("error") or {}).get("message") or f"the engine answered HTTP {code}",
                                       plugin=q, engine=doc)
                _update_entry(root, q, enabled=False)
            if _needs_engine(qf):
                _remove_dropin(cfg, f"50-lab-{q}.conf")
            _bump_epoch(root, q, qf["manifest"], on=False)
        if will_turn_off_host:
            changed_host = set_host(cfg, root, False)
        if restart_any:
            marker = _log_marker(_repo(cfg))
            try:
                runner.daemon_reload()
                runner.restart(unit, _repo(cfg))
                healthy = _poll_health(svc, cfg, crashed=_crash_cb(runner, cfg, marker))
            except LabError:
                healthy = False
            if not healthy:
                _atomic_write(_safe_mode_path(root), b"")
                marker = _log_marker(_repo(cfg))
                try:
                    runner.restart(unit, _repo(cfg))
                    healthy = _poll_health(svc, cfg, crashed=_crash_cb(runner, cfg, marker))
                except LabError:
                    healthy = False
                # a failed restart rolls the disable back, whether or not safe mode brought the
                # engine up: the plugins are enabled again, not left half switched off
                logs = runner.log_tail(unit, _repo(cfg))
                rolled_back = _rollback_disable(svc, root, cfg, order, snap, old_stack, old_epoch, old_host,
                                                runner, unit)
                back = _restart_without_safe_mode(svc, root, cfg, runner, unit) if rolled_back else "down"
                audit(root, actor, "disable", pid, snap[pid].get("version", ""), "rolled_back",
                      reason="engine_unhealthy", safe_mode=(back != "normal"))
                if not rolled_back:
                    raise LabError(503, "rollback_failed",
                                   f"the engine did not come back after disabling {', '.join(order)}, and the "
                                   f"rollback did not finish: they may still be disabled. Safe mode is on (the "
                                   f"Lab host loads no plugin). Last log lines follow.",
                                   plugin=pid, logs=logs, rolled_back=False, safe_mode=True)
                if back == "down":
                    raise LabError(503, "engine_unhealthy",
                                   f"the engine did not come back after disabling {', '.join(order)}; the "
                                   f"disable was rolled back and safe mode is on (the Lab host loads no "
                                   f"plugin). Last log lines follow.",
                                   plugin=pid, logs=logs, rolled_back=True, safe_mode=True)
                if back == "safe":
                    raise LabError(503, "engine_unhealthy",
                                   f"the engine came back only in safe mode after disabling {', '.join(order)}; "
                                   f"the disable was rolled back and the Lab host loads no plugin until safe "
                                   f"mode is cleared. Last log lines follow.",
                                   plugin=pid, logs=logs, rolled_back=True, safe_mode=True)
                raise LabError(503, "engine_unhealthy",
                               f"the engine came back only with {', '.join(order)} enabled again; the disable "
                               f"was rolled back. Last log lines follow.",
                               plugin=pid, logs=logs, rolled_back=True, safe_mode=False)
        for q in order:
            _save_result(root, q, "verify", _not_run("the plugin is disabled"))
            audit(root, actor, "disable", q, str((snap[q] or {}).get("version") or ""), "ok",
                  restarted=restart_any)
        return {"id": pid, "enabled": False, "restarted": restart_any, "reload": facts["reload"],
                "disabled": order, "host_changed": changed_host}
    except LabError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise LabError(500, "lab_error", f"{type(exc).__name__}: {exc}") from None


def _rollback_disable(svc, root: str, cfg: dict, order: list[str], snap: dict, old_stack: dict | None,
                      old_epoch: str, old_host: bool, runner, unit: str) -> bool:
    """Undo a disable that left the engine unhealthy. The state goes first, so the plugins are
    enabled again whatever else fails; their patches, drop-ins and the host follow as far as they
    can. True when the state was restored."""
    restored = False
    try:
        def restore(st):
            for q, e in snap.items():
                if e:
                    st["plugins"][q] = {**e, "enabled": True, "stack_commit": ""}
            st["epoch"] = old_epoch
        update_state(root, restore)
        restored = True
    except Exception:  # noqa: BLE001
        audit(root, "system", "disable", ",".join(order), "", "rollback_failed")
    try:
        for q in reversed(order):
            qf = plugin_facts(root, q)
            qe = snap.get(q) or {}
            if qf["has_patch"]:
                repo = _require_repo(cfg)
                _prepare_stack(repo, root)      # a failed disable may already have torn it down
                patch = os.path.join(_plugin_dir(root, q), "engine", f"{q}.patch")
                text = qf["patch_text"]
                commit, _prev = _apply_patch_commit(repo, root, q, patch, text, str(qe.get("version") or ""))
                stack = _read_stack(root) or {"base_branch": "", "base_commit": "", "order": []}
                if q not in (stack.get("order") or []):
                    stack["order"] = list(stack.get("order") or []) + [q]
                stack["tip"] = commit
                _write_stack(root, stack)
                _update_entry(root, q, stack_commit=commit, requires=list(qe.get("requires") or []))
            elif qe.get("requires"):
                _update_entry(root, q, requires=list(qe.get("requires") or []))
            if qf["env"] and _needs_engine(qf):
                _plugin_dropin(cfg, q, str(qe.get("version") or ""), qf["env"])
        if old_host:
            set_host(cfg, root, True)
    except Exception:  # noqa: BLE001
        audit(root, "system", "disable", ",".join(order), "", "rollback_incomplete")
    return restored


def uninstall_plugin(root: str | None, pid: str, *, actor: str = "local") -> dict:
    root = root or lab_root()
    if not ID_RE.match(pid):
        raise LabError(404, "not_found", "no such plugin")
    state = read_state(root)
    entry = (state["plugins"] or {}).get(pid)
    if entry is None:
        raise LabError(404, "not_found", f"no plugin {pid!r}")
    if entry.get("enabled"):
        raise LabError(409, "enabled", f"disable {pid!r} before uninstalling it", plugin=pid)
    deps = _dependants(state, pid, root)
    if deps:
        raise LabError(409, "needs_dependants",
                       f"enabled plugin(s) {', '.join(deps)} require {pid!r}", plugin=pid, dependants=deps)
    dest = _plugin_dir(root, pid)
    version = str(entry.get("version") or "")
    def remove(st):
        st["plugins"].pop(pid, None)
    update_state(root, remove)
    shutil.rmtree(dest, ignore_errors=True)
    _drop_results(root, pid)
    audit(root, actor, "uninstall", pid, version, "ok")
    return {"ok": True, "uninstalled": pid}


# ---------------------------------------------------------------------------- config & engine status
def set_config(svc, body: dict, *, actor: str = "local", root: str | None = None) -> dict:
    root = root or lab_root()
    if not isinstance(body, dict) or set(body) - {"engine_repo", "engine_unit", "backend_id", "engine_python"}:
        raise LabError(400, "bad_request", "the body is {engine_repo, engine_unit, backend_id, engine_python}")
    old = read_config(root)
    cfg = dict(old)
    for key in ("engine_repo", "engine_unit", "backend_id", "engine_python"):
        if key in body:
            cfg[key] = str(body.get(key) or "").strip()
    repo = cfg["engine_repo"]
    if repo:
        repo = os.path.expanduser(repo)
        if not os.path.isdir(repo) or not os.path.isdir(os.path.join(repo, ".git")):
            raise LabError(400, "bad_request", f"engine_repo {repo!r} is not a git checkout")
        cfg["engine_repo"] = repo
    unit = cfg["engine_unit"]
    if unit and not UNIT_RE.match(unit):
        raise LabError(400, "bad_request", f"engine_unit {unit!r} is not a systemd unit name")
    bid = cfg["backend_id"]
    if bid:
        ids = {b.get("id") for b in svc.cfg.backends()} if svc is not None else set()
        if bid not in ids:
            raise LabError(400, "bad_request", f"no backend {bid!r}")
    ep = cfg["engine_python"]
    if ep:
        ep = os.path.expanduser(ep)
        if not (os.path.isfile(ep) and os.access(ep, os.X_OK)):
            raise LabError(400, "bad_request", f"engine_python {ep!r} must be an existing executable file")
        cfg["engine_python"] = ep
    saved = write_config(root, cfg)
    audit(root, actor, "config", "", "", "ok", config=saved)
    return {"config": saved}


def engine_status(svc, root: str | None = None) -> dict:
    root = root or lab_root()
    cfg = read_config(root)
    backend = _backend(svc, cfg)
    backend_info = {"id": backend["id"], "label": backend.get("label") or backend["id"],
                    "url": backend.get("url") or ""}
    code, doc = _engine_call(svc, cfg, "GET", "/status")
    base = {"backend": backend_info, "host_on": host_on(cfg), "config": cfg,
            "safe_mode": os.path.exists(os.path.join(root, "safe-mode"))}
    if code == 404:
        # the engine answers but has no Lab host: a state of the Lab, not an error (the page says
        # "the Lab host is not running on this engine"; the browser console stays clean)
        return {**base, "status": None, "lab_host": False,
                "note": "the Lab host is not running on this engine"}
    if code != 200:
        raise LabError(502, "engine_error", f"the engine's /v1/lab/status answered HTTP {code}",
                       engine=doc if isinstance(doc, dict) else None)
    return {**base, "status": doc, "lab_host": True}


#: the module-level function, for a caller inside a function that has a local of the same name
_ENGINE_STATUS = engine_status


# ---------------------------------------------------------------------------- HTTP: management
def _json_err(handler, status: int, kind: str, message: str, **facts) -> None:
    handler._json(status, {"error": {"type": kind, "message": message, **facts}})


def _body(raw: bytes | None) -> dict:
    if not raw:
        return {}
    try:
        doc = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise LabError(400, "bad_request", f"bad JSON: {exc}") from None
    if not isinstance(doc, dict):
        raise LabError(400, "bad_request", "the body must be a JSON object")
    return doc


def _actor(handler) -> str:
    p = getattr(handler, "_principal", None)
    if p is None:
        return "anonymous"
    return str(getattr(p, "name", "") or getattr(p, "kind", "") or "unknown")


#: keys a viewer (a reader without the write right) is not shown: the host's paths, the audit trail,
#: a test's output and where a plugin was installed from (an entry written before the https rule may
#: hold a local path or a URL with credentials)
_HIDDEN_FOR_VIEWER = frozenset({"lab_dir", "config", "audit", "logs", "dir", "path", "engine_repo",
                                "engine_python", "source_path", "source", "source_url", "source_ref",
                                "source_subdir", "output"})

#: an absolute path of the box inside free text (an error message, a reason)
_ABS_PATH_RE = re.compile(r"(?<![\w:])/(?:home|root|tmp|var|usr|opt|srv|etc|mnt|media|Users|private|run|proc|sys)"
                          r"(?:/[^\s'\"`:,;)\]]*)?")


def _hide_paths(obj):
    """A copy of an answer without the host's paths, the audit trail and a test's output, and with
    every remaining free text stripped of absolute paths: what a viewer reads."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in _HIDDEN_FOR_VIEWER:
                continue
            if k == "verify" and isinstance(v, dict):
                out[k] = {x: _hide_paths(v.get(x)) for x in ("status", "code", "reason")}
            elif k == "unit" and isinstance(v, dict):
                out[k] = {x: _hide_paths(v.get(x)) for x in ("status",)}
            else:
                out[k] = _hide_paths(v)
        return out
    if isinstance(obj, list):
        return [_hide_paths(v) for v in obj]
    if isinstance(obj, str):
        return _ABS_PATH_RE.sub("<path>", obj)
    return obj


@contextlib.contextmanager
def _operation_lock(root: str):
    """One Lab operation at a time (install, update, enable, disable, uninstall, config, tests): a
    second one is refused, not queued behind an engine restart."""
    _mkdir(root)
    with open(os.path.join(root, "operation.lock"), "a+", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise LabError(409, "busy", "another Lab operation is running; wait for it to finish") from None
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def handle(handler, svc, method: str, path: str, raw: bytes | None) -> None:
    """`/v1/dashboard/lab/*` (the gate has already checked the route's permission)."""
    sub = [urllib.parse.unquote(p) for p in path[len(PREFIX):].split("/") if p]
    if method == "GET":
        if not handler._allowed("dashboard"):
            return
    else:
        bad = auth_mod.same_origin(handler.headers)
        if bad is not None:
            return _json_err(handler, bad[0], bad[1], "cross-site or cross-origin Lab changes are not allowed")
        if not handler._allowed("lab_write"):
            return
    root = lab_root()
    viewer = method == "GET" and not handler._may("lab_write")
    try:
        if method == "GET":
            maybe_check_updates(root)
        code, doc = _route(handler, svc, method, sub, raw, root)
    except LabError as exc:
        code, doc = exc.status, exc.body()
    except Exception as exc:  # noqa: BLE001
        code, doc = 500, {"error": {"type": "lab_error", "message": f"{type(exc).__name__}: {exc}"}}
    if viewer:                 # an error answer names paths as much as a successful one
        doc = _hide_paths(doc)
    return handler._json(code, doc, extra_headers=(("Cache-Control", "no-store"),))


def _route(handler, svc, method: str, sub: list[str], raw: bytes | None, root: str) -> tuple[int, dict]:
    actor = _actor(handler)
    if sub[:1] == ["plugins"] and len(sub) >= 2 and not ID_RE.match(sub[1]):
        raise LabError(404, "not_found", f"no plugin {sub[1]!r}")
    if method == "GET":
        if sub == ["plugins"]:
            return 200, list_plugins(root, engine_env=_read_engine_env(RUNNER, read_config(root)))
        if len(sub) == 2 and sub[0] == "plugins":
            return 200, describe_plugin(root, sub[1], engine_env=_read_engine_env(RUNNER, read_config(root)))
        if sub == ["registry"]:
            return 200, registry_index(root)
        if sub == ["engine"]:
            return 200, engine_status(svc, root)
        if sub == ["updates"]:
            return 200, updates_state(root)
        raise LabError(404, "not_found", f"no route {method} {PREFIX}/" + "/".join(sub))
    with _operation_lock(root):
        if method == "POST" and sub == ["install"]:
            return 200, install_plugin(svc, _body(raw), actor=actor, root=root)
        if method == "POST" and sub == ["config"]:
            return 200, set_config(svc, _body(raw), actor=actor, root=root)
        if method == "POST" and sub == ["updates", "check"]:
            return 200, check_updates(root)
        if method == "POST" and len(sub) == 3 and sub[0] == "plugins" and sub[2] in ("enable", "disable", "update", "tests"):
            pid, action = sub[1], sub[2]
            body = _body(raw)
            if action in ("enable", "disable"):
                if set(body) - {"confirm_restart", "cascade"}:
                    raise LabError(400, "bad_request", "the body is {confirm_restart?, cascade?}")
                confirm = body.get("confirm_restart") is True
                if action == "enable":
                    if "cascade" in body:
                        raise LabError(400, "bad_request", "cascade only applies to disable")
                    return 200, enable_plugin(svc, pid, confirm_restart=confirm, root=root, actor=actor)
                cascade = body.get("cascade") is True
                return 200, disable_plugin(svc, pid, confirm_restart=confirm, cascade=cascade, root=root, actor=actor)
            if body:
                raise LabError(400, "bad_request", f"{action} takes no body")
            if action == "update":
                return 200, update_plugin(svc, pid, actor=actor, root=root)
            return 200, run_plugin_tests(svc, pid, actor=actor, root=root)
        if method == "DELETE" and len(sub) == 2 and sub[0] == "plugins":
            return 200, uninstall_plugin(root, sub[1], actor=actor)
    raise LabError(404, "not_found", f"no route {method} {PREFIX}/" + "/".join(sub))


# ---------------------------------------------------------------------------- HTTP: relay
class _Resp:
    def __init__(self, status, headers, body):
        self.status, self.headers, self.body = status, headers, body


def _pick_relay_backend(svc, backend_id: str | None, cfg: dict) -> dict:
    try:
        backends = [b for b in svc.cfg.backends() if b.get("enabled") and b.get("kind") == "tandemllm"]
    except Exception:  # noqa: BLE001
        backends = []
    want = backend_id or (cfg.get("backend_id") or "").strip()
    if want:
        for b in backends:
            if b.get("id") == want:
                return b
        raise LabError(503, "no_backend", f"backend {want!r} is not an enabled TandemEngine backend")
    if not backends:
        raise LabError(503, "no_backend", "no enabled TandemEngine backend is configured")
    return backends[0]


#: the Lab host's own switch of a plugin under the running engine
_HOST_SWITCH_RE = re.compile(r"^/plugins/[^/]+/(?:enable|disable)$")


def handle_engine(handler, svc, method: str, path: str, raw: bytes | None) -> None:
    """`/v1/engine/lab/*` → the engine's `/v1/lab/*` (like the live-weights relay). The Lab host's
    own enable and disable switch a plugin under the running engine, so they take the Lab's
    operation lock: they cannot land in the middle of an app-side enable, disable or update."""
    if method != "GET" and _HOST_SWITCH_RE.match(path[len(RELAY):]):
        try:
            with _operation_lock(lab_root()):
                return _relay(handler, svc, method, path, raw)
        except LabError as exc:
            return _json_err(handler, exc.status, exc.kind, exc.message)
    return _relay(handler, svc, method, path, raw)


def _relay(handler, svc, method: str, path: str, raw: bytes | None) -> None:
    """`/v1/engine/lab/*` → the engine's `/v1/lab/*` (like the live-weights relay)."""
    sub = [urllib.parse.unquote(p) for p in path[len(RELAY):].split("/") if p]
    if any(s in (".", "..") or "/" in s or "\\" in s or "\x00" in s for s in sub):
        return _json_err(handler, 400, "bad_request",
                         "a Lab relay path may not contain '.', '..' or an escaped slash")
    is_read = method == "GET"
    if not is_read:
        bad = auth_mod.same_origin(handler.headers)
        if bad is not None:
            return _json_err(handler, bad[0], bad[1], "cross-site or cross-origin Lab writes are not allowed")
    if not handler._allowed("dashboard" if is_read else "lab_write"):
        return
    root = lab_root()
    cfg = read_config(root)
    qs = urllib.parse.parse_qsl(urllib.parse.urlsplit(handler.path).query, keep_blank_values=True)
    backend_id = None
    fwd = []
    for k, v in qs:
        if k == "backend" and backend_id is None:
            backend_id = v or None
        else:
            fwd.append((k, v))
    try:
        backend = _pick_relay_backend(svc, backend_id, cfg)
    except LabError as exc:
        return handler._json(exc.status, exc.body(), extra_headers=(("Cache-Control", "no-store"),))
    # re-quote every decoded segment: a segment is one path segment, never a slash or a dot-segment
    target = _base_url(backend["url"]) + ENGINE + ("/" + "/".join(urllib.parse.quote(x, safe="") for x in sub) if sub else "")
    if fwd:
        target += "?" + urllib.parse.urlencode(fwd)
    headers = {"Accept": "application/json"}
    # a DELETE carries no body: the engine reads none for it (the Lab's own routes take their
    # arguments in the path)
    has_body = raw is not None and method in ("POST", "PUT", "PATCH")
    if has_body:
        headers["Content-Type"] = "application/json"
    key = _key(svc, backend["id"])
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(target, data=raw if has_body else None, headers=headers, method=method)
    try:
        with _OPENER.open(req, timeout=120.0) as resp:
            status, data = resp.status, resp.read(16 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        status = exc.code
        data = exc.read(16 * 1024 * 1024) if exc.fp is not None else b""
    except Exception as exc:  # noqa: BLE001
        return _json_err(handler, 502, "engine_unreachable",
                         f"failed to reach engine backend {backend['id']!r}: {exc}")
    if not data:
        data = b"{}"
    try:
        doc = json.loads(data)
    except ValueError:
        return _json_err(handler, 502, "bad_gateway",
                         f"engine backend {backend['id']!r} returned non-JSON response ({status})")
    if is_read and not handler._may("lab_write"):
        doc = _hide_paths(doc)
    return handler._json(status, doc, extra_headers=(("Cache-Control", "no-store"),))


# ---------------------------------------------------------------------------- HTTP: plugin panels
#: the app's bridge, the one script a panel frame runs: it loads the plugin's panel module inside
#: the sandboxed frame (an opaque origin), puts the panel's element into the frame, and forwards
#: the panel's calls to its own Lab routes to the page, which makes them with the page's session.
_BRIDGE_JS = r"""// TandemLLM Lab panel bridge (served by the app, runs in the plugin's sandboxed frame).
const q = new URLSearchParams(location.search);
// the plugin's id comes from this frame's own path (/dashboard/lab/<id>/frame), not from the query
const id = decodeURIComponent(location.pathname.split('/')[3] || '') || q.get('id') || '';
const tag = q.get('tag') || '';
const v = q.get('v') || '0';
const n = q.get('n') || '0';
const here = new URL(location.href);
const prefix = `/v1/engine/lab/${id}/`;
const parentWin = window.parent;
let seq = 0;
const pending = new Map();
window.addEventListener('message', (ev) => {
  if (ev.source !== parentWin) return;
  const m = ev.data;
  if (!m || m.type !== 'lab-fetch-result' || !pending.has(m.rid)) return;
  const { resolve, reject } = pending.get(m.rid);
  pending.delete(m.rid);
  if (m.error) { reject(new Error(m.error)); return; }
  resolve(new Response(m.body ?? '', { status: m.status, headers: { 'Content-Type': m.contentType || 'application/json' } }));
});
window.fetch = (input, init = {}) => {
  const raw = typeof input === 'string' ? input : (input && input.url) || String(input);
  const u = new URL(raw, here);
  if (u.origin !== here.origin || !u.pathname.startsWith(prefix)) {
    return Promise.reject(new TypeError(`a Lab panel may only call ${prefix}...`));
  }
  const method = String(init.method || (typeof input === 'object' && input && input.method) || 'GET').toUpperCase();
  const body = typeof init.body === 'string' ? init.body : null;
  if (init.body != null && body === null) return Promise.reject(new TypeError('a Lab panel sends string bodies only'));
  const rid = ++seq;
  return new Promise((resolve, reject) => {
    pending.set(rid, { resolve, reject });
    parentWin.postMessage({ type: 'lab-fetch', id, rid, method, path: u.pathname + u.search, body }, '*');
  });
};
import(`/dashboard/lab/${encodeURIComponent(id)}/app/panel.js?v=${encodeURIComponent(v)}&n=${encodeURIComponent(n)}`)
  .then(() => {
    if (!customElements.get(tag)) throw new Error(`the panel module did not register <${tag}>`);
    document.getElementById('lab-slot').appendChild(document.createElement(tag));
    parentWin.postMessage({ type: 'lab-panel', id, state: 'ready' }, '*');
  })
  .catch((err) => parentWin.postMessage({ type: 'lab-panel', id, state: 'error', message: String((err && err.message) || err) }, '*'));
"""


def _send(handler, status: int, ctype: str, data: bytes, extra=()) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    for name, value in extra:
        handler.send_header(name, value)
    handler.end_headers()
    try:
        handler.wfile.write(data)
    except (BrokenPipeError, ConnectionResetError):
        pass


def _origin(handler) -> str | None:
    """The page's own origin (scheme://host[:port]) from the request, or None when the Host header
    is not a plain host: the frame's Content-Security-Policy names it."""
    host = str(handler.headers.get("Host") or "")
    if not re.fullmatch(r"(?:\[[0-9A-Fa-f:]+\]|[A-Za-z0-9.\-]+)(?::\d{1,5})?", host):
        return None
    proto = str(handler.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    return f"{'https' if proto == 'https' else 'http'}://{host}"


def _panel_query(handler) -> dict:
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(getattr(handler, "path", "") or "").query)
    return {k: (v[0] if v else "") for k, v in query.items()}


def _plugin_enabled(pid: str) -> bool:
    try:
        return bool(((read_state(lab_root())["plugins"] or {}).get(pid) or {}).get("enabled"))
    except LabError:
        return False


def _plugin_element(pid: str) -> str:
    """The element the plugin's manifest names for its panel ("" when it names none)."""
    try:
        ui = load_manifest(_plugin_dir(lab_root(), pid)).get("ui") or {}
        return str(ui.get("element") or "") if isinstance(ui, dict) else ""
    except (LabError, OSError):
        return ""


def _serve_frame(handler, pid: str, q: dict) -> None:
    """The sandbox document a plugin's panel runs in: an opaque origin (CSP sandbox, no
    allow-same-origin), no network of its own, and the app's bridge as its only script."""
    tag = q.get("tag") or ""
    origin = _origin(handler)
    if not ELEMENT_RE.match(tag) or tag != _plugin_element(pid) or origin is None:
        return _json_err(handler, 400, "bad_request", "tag must be the plugin's [ui] element")
    csp = (f"sandbox allow-scripts; default-src 'none'; script-src {origin}; style-src {origin} 'unsafe-inline'; "
           f"img-src {origin} data:; font-src {origin} data:; connect-src 'none'; form-action 'none'; "
           f"base-uri 'none'; frame-ancestors 'self'")
    bridge = "/dashboard/lab/" + pid + "/app/_bridge.js?" + urllib.parse.urlencode(
        {"id": pid, "tag": tag, "v": q.get("v") or "0", "n": q.get("n") or "0"})
    html = ("<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
            f"<title>Lab panel: {pid}</title>"
            "<style>html,body{margin:0;height:100%;background:transparent}#lab-slot{height:100%}</style>"
            f"</head><body><div id=\"lab-slot\"></div><script type=\"module\" src=\"{bridge}\"></script>"
            "</body></html>\n").encode()
    _send(handler, 200, "text/html; charset=utf-8", html,
          extra=(("Content-Security-Policy", csp), ("X-Frame-Options", "SAMEORIGIN"),
                 ("Referrer-Policy", "no-referrer")))


def _serve_page(handler, pid: str, q: dict) -> None:
    """The full-page wrapper: a page of the app with nothing but the sandboxed frame in it."""
    tag = q.get("tag") or ""
    if not ELEMENT_RE.match(tag) or tag != _plugin_element(pid):
        return _json_err(handler, 400, "bad_request", "tag must be the plugin's [ui] element")
    src = "/dashboard/lab/" + pid + "/frame?" + urllib.parse.urlencode(
        {"id": pid, "tag": tag, "v": q.get("v") or "0", "n": q.get("n") or "0"})
    html = ("<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
            f"<title>Lab panel: {pid}</title>"
            "<style>html,body{margin:0;height:100%;background:#0b0d10}"
            "iframe{border:0;width:100%;height:100%;display:block}</style>"
            f"</head><body><iframe sandbox=\"allow-scripts\" src=\"{src}\" title=\"Lab panel {pid}\"></iframe>"
            "</body></html>\n").encode()
    _send(handler, 200, "text/html; charset=utf-8", html,
          extra=(("Content-Security-Policy", "default-src 'none'; frame-src 'self'; style-src 'unsafe-inline'"),
                 ("X-Frame-Options", "SAMEORIGIN"), ("Referrer-Policy", "no-referrer")))


def serve_panel(handler, raw_path: str) -> None:
    """`/dashboard/lab/<id>/...`: a plugin's panel frame, the page that embeds it full-screen, the
    bridge script (the app's own), and the plugin's panel files. The plugin must be enabled; the
    files are scripts, styles, data, images and fonts, never markup a plugin wrote."""
    rest = raw_path[len(PANELS):]
    parts = [urllib.parse.unquote(p) for p in rest.split("/")]
    if len(parts) < 2 or not ID_RE.match(parts[0]):
        return _json_err(handler, 404, "not_found", "no such Lab panel file")
    pid, kind = parts[0], parts[1]
    if not _plugin_enabled(pid):
        return _json_err(handler, 404, "not_found", "no such Lab panel file")
    q = _panel_query(handler)
    if kind == "frame" and len(parts) == 2:
        return _serve_frame(handler, pid, q)
    if kind == "page" and len(parts) == 2:
        return _serve_page(handler, pid, q)
    if kind != "app" or len(parts) < 3:
        return _json_err(handler, 404, "not_found", "no such Lab panel file")
    files = parts[2:]
    if any(not f or f in (".", "..") or "/" in f or "\\" in f or "\x00" in f for f in files):
        return _json_err(handler, 404, "not_found", "no such Lab panel file")
    cross = (("Access-Control-Allow-Origin", "*"), ("Cross-Origin-Resource-Policy", "cross-origin"))
    if files == ["_bridge.js"]:
        return _send(handler, 200, "text/javascript; charset=utf-8", _BRIDGE_JS.encode(), extra=cross)
    base = os.path.realpath(os.path.join(lab_root(), "plugins", pid, "app"))
    target = os.path.realpath(os.path.join(base, *files))
    if not (target == base or target.startswith(base + os.sep)) or not os.path.isfile(target):
        return _json_err(handler, 404, "not_found", "no such Lab panel file")
    ctype = PANEL_MIME.get(os.path.splitext(target)[1].lower())
    if ctype is None:          # .html, .svg and anything else: not served
        return _json_err(handler, 404, "not_found", "no such Lab panel file")
    try:
        with open(target, "rb") as fh:
            data = fh.read(16 * 1024 * 1024)
    except OSError:
        return _json_err(handler, 404, "not_found", "no such Lab panel file")
    _send(handler, 200, ctype, data, extra=cross)
