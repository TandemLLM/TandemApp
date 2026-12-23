"""One-click TandemApp self-update from GitHub Releases or the `main` branch.

    up = AppUpdater(fleet)
    GET  /v1/fleet/app/update[?refresh=1]        current install, release & main status, last job
    POST /v1/fleet/app/update/channel {channel}  save preferred channel ("release" | "main")
    POST /v1/fleet/app/update {channel?}         start a one-click self-update job

INSTALL LAYOUTS:

  release    installed via `packaging/install.sh` (`<prefix>/releases/<rid>`, `<prefix>/current`
             symlink). Updates stage a new sibling release, reuse or build the venv, atomically
             swap `<prefix>/current`, restart the service from an isolated detached runner
             (`systemd-run --user` transient unit on Linux, transient LaunchAgent on macOS, or
             detached session for `process` installs), verify `/health` + `/dashboard/` bundle,
             and automatically roll back `<prefix>/current` if the new release fails to come up.
  git        running from a git checkout (`<root>/.git`). Refuses dirty working trees so local
             edits are never clobbered; fetches the release tag or `main` commit from the
             configured repository URL, updates the verified dashboard bundle, restarts the
             service (or reports `restart_required`), and rolls back branch/HEAD + bundle on
             health failure.
  container  running inside Docker or Kubernetes (read-only image): checks GitHub so the UI shows
             whether a newer version exists and explains how to upgrade the image/chart.
  package    installed as a read-only Python package without `<prefix>/current` or `.git`: checks
             GitHub and explains how to upgrade via pip.

CHANNELS:

  release    latest GitHub Release (`tandemapp-<ver>.tar.gz`), verified byte-for-byte against
             `tandemapp-<ver>.tar.gz.sha256` or `SHA256SUMS`. Carries a prebuilt, verified
             `dashboard/dist` so the host needs no Node.js.
  main       tip of `main` resolved to an exact 40-hex commit SHA, downloaded from codeload (or
             fetched via git). Rebuilds `dashboard/dist` with Node.js (20.19+ / 22.12+).
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import plistlib
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from proxy import _version, appsettings, config as config_mod

CONTRACT = "1.0"
CHANNELS = ("release", "main")
SETTING_CHANNEL = "app.update_channel"
DEFAULT_REPO = "TandemLLM/TandemApp"
DEFAULT_API = "https://api.github.com"
DEFAULT_CODELOAD = "https://codeload.github.com"
CHECK_CACHE_S = 300.0
REFRESH_COOLDOWN_S = 15.0
HTTP_TIMEOUT_S = 15.0
DOWNLOAD_TIMEOUT_S = 180.0
MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
MAX_EXTRACT_BYTES = 512 * 1024 * 1024
MAX_EXTRACT_FILES = 15_000
LOG_MAX = 200

REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
GITHUB_AUTH_HOSTS = frozenset({"api.github.com", "github.com", "codeload.github.com"})
ALLOWED_DOWNLOAD_HOSTS = frozenset({
    "github.com",
    "api.github.com",
    "codeload.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "github-releases.githubusercontent.com",
})
_BUILD_ENV_KEEP = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "TMPDIR", "TEMP", "TMP",
    "LANG", "LC_ALL", "LC_CTYPE", "TERM", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "no_proxy", "XDG_CACHE_HOME", "npm_config_cache",
})


class AppUpdateError(Exception):
    def __init__(self, status: int, kind: str, message: str):
        super().__init__(message)
        self.status, self.kind, self.message = status, kind, message


def _app_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _state_dir(fleet) -> str:
    return os.path.dirname(os.path.abspath(fleet.cfg.path))


def _repo(env: dict) -> str:
    raw = (env.get("TANDEM_APP_UPDATE_REPO") or DEFAULT_REPO).strip()
    if not REPO_RE.fullmatch(raw):
        raise AppUpdateError(400, "bad_config",
                             f"TANDEM_APP_UPDATE_REPO must be owner/repo, not {raw!r}")
    return raw


def _api_base(env: dict) -> str:
    raw = (env.get("TANDEM_APP_UPDATE_API") or DEFAULT_API).strip().rstrip("/")
    u = urllib.parse.urlsplit(raw)
    if u.scheme == "https" and u.hostname:
        return raw
    if u.scheme == "http" and config_mod.is_loopback_host(u.hostname or ""):
        return raw
    raise AppUpdateError(400, "bad_config",
                         "TANDEM_APP_UPDATE_API must be an https:// URL (or loopback for tests)")


def _codeload_base(env: dict) -> str:
    raw = (env.get("TANDEM_APP_UPDATE_CODELOAD") or DEFAULT_CODELOAD).strip().rstrip("/")
    u = urllib.parse.urlsplit(raw)
    if u.scheme == "https" and u.hostname:
        return raw
    if u.scheme == "http" and config_mod.is_loopback_host(u.hostname or ""):
        return raw
    raise AppUpdateError(400, "bad_config",
                         "TANDEM_APP_UPDATE_CODELOAD must be an https:// URL")


def _origin_key(url: str) -> tuple[str, str, int | None]:
    u = urllib.parse.urlsplit(url)
    scheme = u.scheme.lower()
    host = (u.hostname or "").lower()
    try:
        port = u.port
    except ValueError:
        port = None
    if port is None:
        port = 443 if scheme == "https" else (80 if scheme == "http" else None)
    return scheme, host, port


def _allowed_url(url: str, env: dict) -> bool:
    u = urllib.parse.urlsplit(url)
    host = (u.hostname or "").lower()
    if not host:
        return False
    if u.scheme == "http" and config_mod.is_loopback_host(host):
        for base in (env.get("TANDEM_APP_UPDATE_API") or "",
                     env.get("TANDEM_APP_UPDATE_CODELOAD") or ""):
            if base and config_mod.is_loopback_host(urllib.parse.urlsplit(base).hostname or ""):
                return True
        return False
    if u.scheme != "https":
        return False
    if host in ALLOWED_DOWNLOAD_HOSTS:
        return True
    for base in (env.get("TANDEM_APP_UPDATE_API") or "",
                 env.get("TANDEM_APP_UPDATE_CODELOAD") or ""):
        if base and (urllib.parse.urlsplit(base).hostname or "").lower() == host:
            return True
    return False


def _safe_link_url(url: object, env: dict) -> str | None:
    if not isinstance(url, str):
        return None
    s = url.strip()
    if not s or len(s) > 512:
        return None
    return s if _allowed_url(s, env) else None


def _allow_auth_host(url: str, env: dict) -> bool:
    """Attach GitHub bearer token ONLY to GitHub API/git origins, never CDN/object storage."""
    u = urllib.parse.urlsplit(url)
    host = (u.hostname or "").lower()
    if u.scheme == "https" and host in GITHUB_AUTH_HOSTS:
        return True
    for base in (env.get("TANDEM_APP_UPDATE_API") or "",
                 env.get("TANDEM_APP_UPDATE_CODELOAD") or ""):
        if base and _origin_key(url) == _origin_key(base):
            return True
    return False


def _sanitized_build_env(env: dict) -> dict[str, str]:
    """Strip controller secrets (`TANDEM_*`, `GITHUB_TOKEN`, etc.) before running `npm ci`."""
    return {k: v for k, v in env.items() if k in _BUILD_ENV_KEEP}


def _version_tuple(v: str | None) -> tuple[int, ...] | None:
    if not v:
        return None
    s = v.strip().lstrip("vV").split("+", 1)[0].split("-", 1)[0]
    parts = s.split(".")
    if not parts or not all(p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def _is_newer_release(current: str | None, latest: str | None) -> bool:
    if not latest:
        return False
    if not current:
        return True
    c = current.strip().lstrip("vV")
    l = latest.strip().lstrip("vV")
    if c == l:
        return False
    ct, lt = _version_tuple(c), _version_tuple(l)
    if ct is not None and lt is not None:
        n = max(len(ct), len(lt))
        ct += (0,) * (n - len(ct))
        lt += (0,) * (n - len(lt))
        if lt != ct:
            return lt > ct
        return ("-" in c or "+" in c) and ("-" not in l and "+" not in l)
    return c != l


def _read_bundle_meta(root: str) -> tuple[str | None, str | None]:
    """Return `(bundle_sha256, commit)` from `dashboard/dist/bundle.json` and `.tandem-commit`."""
    sha, commit = None, None
    bpath = os.path.join(root, "dashboard", "dist", "bundle.json")
    try:
        with open(bpath, encoding="utf-8") as f:
            doc = json.load(f)
        if isinstance(doc, dict):
            s = doc.get("sha256")
            if isinstance(s, str) and s:
                sha = s
            c = doc.get("commit")
            if isinstance(c, str) and SHA40_RE.fullmatch(c.strip().lower()):
                commit = c.strip().lower()
    except (OSError, ValueError):
        pass
    cfile = os.path.join(root, ".tandem-commit")
    try:
        with open(cfile, encoding="utf-8") as f:
            c = f.read(128).strip().lower()
        if SHA40_RE.fullmatch(c):
            commit = c
    except OSError:
        pass
    if commit is None and os.path.exists(os.path.join(root, ".git")):
        rc, out, _ = appsettings._run(["git", "-C", root, "rev-parse", "HEAD"], timeout=3.0)
        if rc == 0 and SHA40_RE.fullmatch(out.strip().lower()):
            commit = out.strip().lower()
    return sha, commit


def detect_node(run=None) -> dict:
    """Check whether Node.js (>= 20.19 or >= 22.12) and npm are available to build `main`."""
    runner = run or appsettings._run
    node_bin = shutil.which("node")
    npm_bin = shutil.which("npm")
    if not node_bin or not npm_bin:
        return {"ok": False, "version": None,
                "why": "Node.js 20.19+ and npm are required to build the dashboard from main"}
    rc, out, _ = runner([node_bin, "--version"], timeout=5.0)
    if rc != 0:
        return {"ok": False, "version": None, "why": "node --version failed"}
    ver = out.strip().lstrip("vV")
    m = re.match(r"^(\d+)\.(\d+)", ver)
    if not m:
        return {"ok": False, "version": ver, "why": f"could not parse Node.js version {ver!r}"}
    maj, min_ = int(m.group(1)), int(m.group(2))
    ok = (maj == 20 and min_ >= 19) or (maj == 22 and min_ >= 12) or maj >= 23
    return {"ok": ok, "version": ver,
            "why": None if ok else
            f"Node.js {ver} is installed, but Vite requires 20.19+ or 22.12+ to build from main"}


def _in_container(env: dict) -> bool:
    if env.get("TANDEM_APP_CONTAINER") == "1":
        return True
    if env.get("KUBERNETES_SERVICE_HOST"):
        return True
    return os.path.exists("/.dockerenv")


def _owns_pid_file(state_dir: str) -> bool:
    """True when `<state_dir>/tandem-app.pid` records this running process's PID (`--service process`)."""
    try:
        with open(os.path.join(state_dir, "tandem-app.pid")) as f:
            return int(f.read(64).strip()) == os.getpid()
    except (OSError, ValueError):
        return False


def detect_install(root: str, state_dir: str, env: dict, service_info: dict, *,
                   run=None) -> dict:
    """Inspect how this TandemApp instance is installed and whether it can self-update."""
    runner = run or appsettings._run
    root_real = os.path.realpath(root)
    version = _version.release() or None
    bundle_sha, commit = _read_bundle_meta(root_real)
    mgr = service_info.get("manager") or "none"
    if mgr == "none" and _owns_pid_file(state_dir):
        mgr = "process"
    unit = service_info.get("unit")
    base = {
        "version": version,
        "commit": commit,
        "short_commit": commit[:8] if commit else None,
        "bundle_sha256": bundle_sha,
        "root": root_real,
        "state_dir": state_dir,
        "service_manager": mgr,
        "unit": unit,
        "install_kind": "package",
        "prefix": None,
        "release_id": None,
        "git_dirty": False,
        "can_self_update": False,
        "why_not": None,
    }
    if _in_container(env):
        base["install_kind"] = "container"
        base["why_not"] = ("Running in a container: pull the new container image or run "
                           "`helm upgrade` instead of self-updating in place.")
        return base

    # 1. Release layout: <prefix>/releases/<rid> with <prefix>/current symlink.
    parent = os.path.dirname(root_real)
    if os.path.basename(parent) == "releases":
        prefix = os.path.dirname(parent)
        cur = os.path.join(prefix, "current")
        if os.path.islink(cur):
            writable = os.access(prefix, os.W_OK) and os.access(parent, os.W_OK)
            base.update(
                install_kind="release",
                prefix=prefix,
                release_id=os.path.basename(root_real),
                can_self_update=writable,
                why_not=None if writable else
                f"No write permission on {prefix}: fix ownership or update with install.sh.",
            )
            return base

    # 2. Git checkout layout: <root>/.git exists.
    if os.path.exists(os.path.join(root_real, ".git")):
        writable = os.access(root_real, os.W_OK)
        git_bin = shutil.which("git")
        dirty = False
        if git_bin:
            rc, out, _ = runner([git_bin, "-C", root_real, "status", "--porcelain"], timeout=5.0)
            dirty = rc == 0 and bool(out.strip())
        why = None
        if not git_bin:
            why = "git is not on PATH; install git or re-install with packaging/install.sh."
        elif not writable:
            why = f"No write permission on {root_real}."
        elif dirty:
            why = ("This git checkout has uncommitted local changes; commit or stash them before "
                   "updating from the app.")
        base.update(
            install_kind="git",
            git_dirty=dirty,
            can_self_update=why is None,
            why_not=why,
        )
        return base

    # 3. Read-only / pip package layout.
    base["install_kind"] = "package"
    base["why_not"] = ("Installed as a standalone Python package outside the release layout: "
                       "update with `pip install --upgrade tandemapp` or install via "
                       "`packaging/install.sh` for one-click updates.")
    return base


# ---------------------------------------------------------------------- GitHub & archive helpers

def _gh_headers(url: str, env: dict, accept: str = "application/vnd.github+json") -> dict[str, str]:
    h = {"User-Agent": f"TandemApp/{_version.release() or '0'}", "Accept": accept}
    tok = (env.get("TANDEM_GITHUB_TOKEN") or env.get("GITHUB_TOKEN") or "").strip()
    if tok and _allow_auth_host(url, env):
        h["Authorization"] = f"Bearer {tok}"
    return h


def _safe_opener(env: dict) -> urllib.request.OpenerDirector:
    class _SafeRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            resolved = urllib.parse.urljoin(req.full_url, newurl)
            if not _allowed_url(resolved, env):
                raise AppUpdateError(400, "disallowed_url",
                                     f"refused redirect to untrusted host: {resolved}")
            nxt = super().redirect_request(req, fp, code, msg, headers, resolved)
            if nxt is not None and (
                _origin_key(resolved) != _origin_key(req.full_url)
                or not _allow_auth_host(resolved, env)
            ):
                nxt.remove_header("Authorization")
            return nxt
    return urllib.request.build_opener(_SafeRedirect())


def _http_get_json(url: str, env: dict, timeout: float = HTTP_TIMEOUT_S) -> dict:
    if not _allowed_url(url, env):
        raise AppUpdateError(400, "disallowed_url", f"refused update URL: {url}")
    req = urllib.request.Request(url, headers=_gh_headers(url, env))
    opener = _safe_opener(env)
    try:
        with opener.open(req, timeout=timeout) as r:
            raw = r.read(2 * 1024 * 1024)
    except AppUpdateError:
        raise
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            body = json.loads(exc.read(4096) or b"{}")
            detail = body.get("message") or ""
        except Exception:                                            # noqa: BLE001
            pass
        msg = f"GitHub returned HTTP {exc.code}" + (f": {detail}" if detail else "")
        raise AppUpdateError(502, "upstream_error", msg) from None
    except (OSError, http.client.HTTPException, urllib.error.URLError) as exc:
        raise AppUpdateError(502, "upstream_error", f"Could not reach GitHub: {exc}") from None
    try:
        doc = json.loads(raw or b"{}")
    except ValueError:
        raise AppUpdateError(502, "upstream_error", "GitHub returned invalid JSON") from None
    if not isinstance(doc, dict):
        raise AppUpdateError(502, "upstream_error", "GitHub returned an unexpected response")
    return doc


def _download_file(url: str, dest: str, env: dict, *, max_bytes: int = MAX_ARCHIVE_BYTES,
                   timeout: float = DOWNLOAD_TIMEOUT_S) -> str:
    """Download `url` to `dest` verifying allowed HTTPS hosts on redirects; return sha256 hex."""
    if not _allowed_url(url, env):
        raise AppUpdateError(400, "disallowed_url", f"refused download URL: {url}")
    opener = _safe_opener(env)
    req = urllib.request.Request(url, headers=_gh_headers(url, env, accept="application/octet-stream"))
    h = hashlib.sha256()
    total = 0
    try:
        with opener.open(req, timeout=timeout) as r, open(dest, "wb") as out:
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise AppUpdateError(502, "archive_too_large",
                                         f"download exceeded {max_bytes // (1024 * 1024)} MiB limit")
                h.update(chunk)
                out.write(chunk)
    except AppUpdateError:
        raise
    except (OSError, http.client.HTTPException, urllib.error.URLError) as exc:
        raise AppUpdateError(502, "download_failed", f"Download failed: {exc}") from None
    return h.hexdigest()


def _parse_sha256(text: str, filename: str) -> str | None:
    """Extract expected sha256 for `filename` from a `.sha256` or `SHA256SUMS` file."""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) == 1 and SHA256_RE.fullmatch(parts[0].lower()):
            return parts[0].lower()
        if len(parts) >= 2 and SHA256_RE.fullmatch(parts[0].lower()):
            name = parts[-1].lstrip("*")
            if os.path.basename(name) == filename:
                return parts[0].lower()
    return None


def safe_extract_tar(archive: str, dest: str) -> str:
    """Safely stream-extract a gzip tar archive into `dest`, returning the extracted top folder.

    Streams member-by-member (avoiding eager `getmembers()` gzip-bomb expansion), and refuses
    path traversal, NUL bytes, absolute paths, symlinks/hardlinks, device/FIFO entries, and
    oversized extractions.
    """
    dest_real = os.path.realpath(dest)
    total_bytes = 0
    count = 0
    tops: set[str] = set()
    try:
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar:
                count += 1
                if count > MAX_EXTRACT_FILES:
                    raise AppUpdateError(502, "bad_archive",
                                         "archive contains too many files")
                raw_name = member.name
                if (not raw_name or "\x00" in raw_name
                        or raw_name.startswith("/") or "\\" in raw_name):
                    raise AppUpdateError(502, "bad_archive",
                                         f"unsafe path in archive: {member.name!r}")
                name = raw_name
                while name.startswith("./"):
                    name = name[2:]
                if name in ("", "."):
                    if member.isdir():
                        continue
                    raise AppUpdateError(502, "bad_archive",
                                         f"unsafe path in archive: {member.name!r}")
                parts = name.rstrip("/").split("/")
                if any(p in ("", ".", "..") for p in parts):
                    raise AppUpdateError(502, "bad_archive",
                                         f"unsafe path traversal in archive: {member.name!r}")
                if member.issym() or member.islnk():
                    raise AppUpdateError(502, "bad_archive",
                                         f"refused link in archive: {member.name!r}")
                if not (member.isdir() or member.isfile()):
                    raise AppUpdateError(502, "bad_archive",
                                         f"refused special entry in archive: {member.name!r}")
                target = os.path.realpath(os.path.join(dest_real, *parts))
                if target != dest_real and not target.startswith(dest_real + os.sep):
                    raise AppUpdateError(502, "bad_archive",
                                         f"path escapes staging directory: {member.name!r}")
                tops.add(parts[0])
                if member.isdir():
                    os.makedirs(target, exist_ok=True)
                    continue
                if member.size < 0 or total_bytes + member.size > MAX_EXTRACT_BYTES:
                    raise AppUpdateError(502, "bad_archive",
                                         "extracted archive exceeds size limit")
                os.makedirs(os.path.dirname(target), exist_ok=True)
                src = tar.extractfile(member)
                if src is None:
                    continue
                with src, open(target, "wb") as out:
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > MAX_EXTRACT_BYTES:
                            raise AppUpdateError(502, "bad_archive",
                                                 "extracted archive exceeds size limit")
                        out.write(chunk)
                os.chmod(target, 0o755 if (member.mode & 0o111) else 0o644)
    except AppUpdateError:
        raise
    except (OSError, tarfile.TarError) as exc:
        raise AppUpdateError(502, "bad_archive", f"Could not extract archive: {exc}") from None
    if len(tops) == 1:
        cand = os.path.join(dest_real, next(iter(tops)))
        if os.path.isdir(cand):
            return cand
    return dest_real


# ---------------------------------------------------------------------- atomic job state file

def job_path(state_dir: str) -> str:
    return os.path.join(state_dir, "run", "app-update.json")


def read_job(state_dir: str) -> dict | None:
    p = job_path(state_dir)
    try:
        with open(p, encoding="utf-8") as f:
            doc = json.load(f)
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError):
        return None


def write_job(state_dir: str, doc: dict) -> None:
    p = job_path(state_dir)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = f"{p}.tmp-{os.getpid()}-{secrets.token_hex(4)}"
    data = json.dumps(doc, ensure_ascii=False, indent=2).encode()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.replace(tmp, p)


def _step_list() -> list[dict]:
    return [
        {"id": "fetch", "label": "Download update", "state": "todo", "detail": None},
        {"id": "prepare", "label": "Verify & build dashboard", "state": "todo", "detail": None},
        {"id": "install", "label": "Stage release & environment", "state": "todo", "detail": None},
        {"id": "restart", "label": "Switch & restart TandemApp", "state": "todo", "detail": None},
        {"id": "verify", "label": "Verify health", "state": "todo", "detail": None},
    ]


# ---------------------------------------------------------------------- controller

class AppUpdater:
    """One per Fleet (accessible via `fleet.app().updater()`)."""

    def __init__(self, fleet, *, clock=None, env=None, root: str | None = None,
                 run=None, http_json=None, download=None, spawn=None):
        self.fleet = fleet
        self.cfg = fleet.cfg
        self.clock = clock or fleet.clock
        self.env = os.environ if env is None else env
        self.root = root or _app_root()
        self.run = run or appsettings._run
        self._http_json = http_json or _http_get_json
        self._download = download or _download_file
        self._spawn = spawn
        self._lock = threading.RLock()
        self._cache: tuple[float, str, dict] | None = None
        self._last_refresh = -1e9
        self._running_thread: threading.Thread | None = None

    def channel(self) -> str:
        saved = self.cfg.setting(SETTING_CHANNEL)
        return saved if saved in CHANNELS else "release"

    def set_channel(self, channel: str, who: str, now: float) -> dict:
        if channel not in CHANNELS:
            raise AppUpdateError(400, "bad_request",
                                 f"channel must be one of {', '.join(CHANNELS)}")
        self.cfg.set_setting(SETTING_CHANNEL, channel, who=who)
        self.fleet.cfg.log_audit(who, "update-channel", "app", SETTING_CHANNEL,
                                 detail={"channel": channel})
        return self.status(now, refresh=False)

    def _service_info(self) -> dict:
        app_settings = getattr(self.fleet, "_app", None)
        if app_settings is not None:
            return app_settings.service()
        return appsettings.service_view(
            platform=sys.platform, env=self.env, run=self.run)

    def _detect(self) -> dict:
        return detect_install(self.root, _state_dir(self.fleet), self.env,
                              self._service_info(), run=self.run)

    def _fetch_channels(self, repo: str, now: float, *, refresh: bool = False,
                        bypass_cooldown: bool = False) -> dict:
        with self._lock:
            if self._cache is not None and self._cache[1] == repo:
                age = now - self._cache[0]
                if not refresh and age < CHECK_CACHE_S:
                    return self._cache[2]
                if refresh and not bypass_cooldown and (now - self._last_refresh) < REFRESH_COOLDOWN_S:
                    return self._cache[2]
            if refresh:
                self._last_refresh = now
        api = _api_base(self.env)
        codeload = _codeload_base(self.env)
        errors: list[str] = []

        rel: dict = {"available": False, "version": None, "tag": None, "published_at": None,
                     "notes_url": None, "asset_name": None, "asset_url": None,
                     "sha256_url": None, "dashboard_url": None, "dashboard_sha256_url": None,
                     "has_sha256": False}
        try:
            doc = self._http_json(f"{api}/repos/{repo}/releases/latest", self.env)
            raw_tag = str(doc.get("tag_name") or "").strip()
            tag = raw_tag if TAG_RE.fullmatch(raw_tag) else ""
            ver = tag.lstrip("vV") if tag else None
            assets = {a.get("name"): a.get("browser_download_url")
                      for a in (doc.get("assets") or [])
                      if isinstance(a, dict) and isinstance(a.get("name"), str)
                      and isinstance(a.get("browser_download_url"), str)
                      and _allowed_url(a["browser_download_url"], self.env)}
            tar_name = f"tandemapp-{ver}.tar.gz" if ver else None
            tar_url = assets.get(tar_name) if tar_name else None
            sha_url = (assets.get(f"{tar_name}.sha256") if tar_name else None) or \
                assets.get("SHA256SUMS")
            dash_name = f"tandemapp-dashboard-{ver}.tar.gz" if ver else None
            dash_url = assets.get(dash_name) if dash_name else None
            dash_sha = (assets.get(f"{dash_name}.sha256") if dash_name else None) or \
                assets.get("SHA256SUMS")
            rel.update(
                available=bool(ver and tar_url),
                version=ver,
                tag=tag or None,
                published_at=doc.get("published_at"),
                notes_url=_safe_link_url(doc.get("html_url"), self.env),
                asset_name=tar_name if tar_url else None,
                asset_url=tar_url,
                sha256_url=sha_url,
                dashboard_url=dash_url,
                dashboard_sha256_url=dash_sha,
                has_sha256=bool(sha_url),
            )
            if raw_tag and not tag:
                errors.append(f"Release tag {raw_tag!r} has an invalid format.")
            elif ver and not tar_url:
                errors.append(f"Release {tag} has no {tar_name} archive attached yet.")
        except AppUpdateError as exc:
            errors.append(f"Release check: {exc.message}")

        main: dict = {"available": False, "commit": None, "short_commit": None,
                      "committed_at": None, "message": None, "url": None, "tarball_url": None}
        try:
            doc = self._http_json(f"{api}/repos/{repo}/commits/main", self.env)
            sha = str(doc.get("sha") or "").strip().lower()
            if SHA40_RE.fullmatch(sha):
                cinfo = doc.get("commit") if isinstance(doc.get("commit"), dict) else {}
                committer = cinfo.get("committer") if isinstance(cinfo.get("committer"), dict) \
                    else {}
                msg = str(cinfo.get("message") or "").splitlines()[0].strip()[:140] or None
                main.update(
                    available=True,
                    commit=sha,
                    short_commit=sha[:8],
                    committed_at=committer.get("date"),
                    message=msg,
                    url=_safe_link_url(doc.get("html_url"), self.env),
                    tarball_url=f"{codeload}/{repo}/tar.gz/{sha}",
                )
        except AppUpdateError as exc:
            errors.append(f"Main branch check: {exc.message}")

        out = {"checked_at": round(now, 3), "release": rel, "main": main,
               "error": " · ".join(errors) if errors else None}
        with self._lock:
            self._cache = (now, repo, out)
        return out

    def _public_channel_views(self, cur: dict, raw: dict) -> dict:
        node = detect_node(self.run)
        rel = dict(raw["release"])
        rel_update = _is_newer_release(cur["version"], rel.get("version"))
        rel_why = None
        if not cur["can_self_update"]:
            rel_why = cur["why_not"]
        elif not rel["available"]:
            rel_why = "Latest release archive is not available yet."
        elif not rel["has_sha256"]:
            rel_why = "Latest release is missing its SHA-256 checksum file."
        rel_view = {
            "available": rel["available"],
            "version": rel["version"],
            "tag": rel["tag"],
            "published_at": rel["published_at"],
            "notes_url": rel["notes_url"],
            "asset_name": rel["asset_name"],
            "has_sha256": rel["has_sha256"],
            "update_available": rel_update,
            "ready": rel_why is None,
            "why_not": rel_why,
        }

        mn = dict(raw["main"])
        mn_update = bool(mn.get("commit") and cur.get("commit") != mn.get("commit"))
        mn_why = None
        if not cur["can_self_update"]:
            mn_why = cur["why_not"]
        elif not mn["available"]:
            mn_why = "Could not resolve the latest commit on main."
        elif not node["ok"]:
            mn_why = node["why"]
        main_view = {
            "available": mn["available"],
            "commit": mn["commit"],
            "short_commit": mn["short_commit"],
            "committed_at": mn["committed_at"],
            "message": mn["message"],
            "url": mn["url"],
            "update_available": mn_update,
            "ready": mn_why is None,
            "needs_node": True,
            "node_version": node["version"],
            "why_not": mn_why,
        }
        return {"release": rel_view, "main": main_view}

    def _active_job(self) -> dict | None:
        with self._lock:
            job = read_job(_state_dir(self.fleet))
            if job is None:
                return None
            if job.get("state") == "running":
                updated = float(job.get("updated_at") or job.get("started_at") or 0)
                in_proc = self._running_thread is not None and self._running_thread.is_alive()
                if not in_proc and self.clock() - updated > 1500.0:
                    job = dict(job, state="failed", ended_at=round(self.clock(), 3),
                               error={"type": "interrupted",
                                      "message": "Update timed out before reporting completion."})
                    write_job(_state_dir(self.fleet), job)
            return job

    def status(self, now: float, *, refresh: bool = False) -> dict:
        repo = _repo(self.env)
        cur = self._detect()
        raw = self._fetch_channels(repo, now, refresh=refresh)
        channels = self._public_channel_views(cur, raw)
        return {
            "contract_version": CONTRACT,
            "repo": repo,
            "channel": self.channel(),
            "current": {k: cur[k] for k in (
                "version", "commit", "short_commit", "bundle_sha256", "install_kind",
                "service_manager", "unit", "git_dirty", "can_self_update", "why_not")},
            "channels": channels,
            "checked_at": raw["checked_at"],
            "check_error": raw["error"],
            "job": self._active_job(),
        }

    # ------------------------------------------------------------------ one-click start

    def start(self, body, who: str, now: float) -> dict:
        if body is not None and not isinstance(body, dict):
            raise AppUpdateError(400, "bad_request", "body must be a JSON object")
        ch = (body or {}).get("channel") or self.channel()
        if ch not in CHANNELS:
            raise AppUpdateError(400, "bad_request",
                                 f"channel must be one of {', '.join(CHANNELS)}")
        if self.fleet._updater is not None and self.fleet._updater.running():
            raise AppUpdateError(409, "busy",
                                 "A fleet update is running; wait for it before updating TandemApp.")
        repo = _repo(self.env)
        cur = self._detect()
        if not cur["can_self_update"]:
            raise AppUpdateError(409, "not_updatable", cur["why_not"] or "Cannot self-update here.")
        raw = self._fetch_channels(repo, now, refresh=True, bypass_cooldown=True)
        views = self._public_channel_views(cur, raw)
        if not views[ch]["ready"]:
            raise AppUpdateError(409, "not_ready",
                                 views[ch]["why_not"] or f"Channel {ch} is not ready.")

        if self.channel() != ch:
            self.cfg.set_setting(SETTING_CHANNEL, ch, who=who)

        target_info = raw["release"] if ch == "release" else raw["main"]
        label = (f"v{target_info['version']}" if ch == "release"
                 else f"main ({target_info['short_commit']})")
        state_dir = _state_dir(self.fleet)

        with self._lock:
            existing = self._active_job()
            if existing and existing.get("state") == "running":
                raise AppUpdateError(409, "busy",
                                     f"An update to {existing.get('target_label')} is already "
                                     f"running.")
            jid = f"appupd-{int(now)}-{secrets.token_hex(3)}"
            job = {
                "id": jid,
                "state": "running",
                "channel": ch,
                "repo": repo,
                "target_label": label,
                "target_version": target_info.get("version"),
                "target_commit": target_info.get("commit"),
                "from_version": cur["version"],
                "from_commit": cur["commit"],
                "by": who,
                "started_at": round(now, 3),
                "updated_at": round(now, 3),
                "ended_at": None,
                "rolled_back": False,
                "restart_required": False,
                "installed_version": None,
                "installed_commit": None,
                "steps": _step_list(),
                "log": [{"t": round(now, 3), "text": f"Starting TandemApp update to {label} ({ch})"}],
                "error": None,
            }
            write_job(state_dir, job)
            t = threading.Thread(
                target=self._run_job,
                args=(jid, repo, ch, cur, dict(target_info)),
                name=f"app-update-{jid}",
                daemon=True,
            )
            self._running_thread = t
            t.start()

        self.fleet.cfg.log_audit(who, "app-update", "app", jid,
                                 detail={"channel": ch, "target": label})
        self.fleet.store.add_event("controller", "host",
                                   f"TandemApp update to {label} started",
                                   f"channel {ch} by {who}")
        return {"contract_version": CONTRACT, "job": job}

    def _update_job(self, mutator) -> dict:
        state_dir = _state_dir(self.fleet)
        with self._lock:
            job = read_job(state_dir) or {}
            mutator(job)
            job["updated_at"] = round(self.clock(), 3)
            if len(job.get("log") or []) > LOG_MAX:
                job["log"] = job["log"][-LOG_MAX:]
            write_job(state_dir, job)
            return job

    def _log(self, text: str) -> None:
        now = round(self.clock(), 3)
        self._update_job(lambda j: j.setdefault("log", []).append({"t": now, "text": text}))

    def _set_step(self, step_id: str, state: str, detail: str | None = None,
                  tracker: list[str] | None = None) -> None:
        if tracker is not None and state == "running":
            tracker[0] = step_id
        def mutate(j: dict) -> None:
            for s in j.get("steps") or []:
                if s["id"] == step_id:
                    s["state"] = state
                    if detail is not None:
                        s["detail"] = detail
                    break
        self._update_job(mutate)

    def _fail_job(self, step_id: str, kind: str, message: str) -> None:
        now = round(self.clock(), 3)
        def mutate(j: dict) -> None:
            marked = False
            for s in j.get("steps") or []:
                if s["id"] == step_id and s["state"] in ("todo", "running"):
                    s["state"] = "failed"
                    s["detail"] = message[:160]
                    marked = True
                    break
            if not marked:
                for s in j.get("steps") or []:
                    if s["state"] == "running":
                        s["state"] = "failed"
                        s["detail"] = message[:160]
                        break
            j["state"] = "failed"
            j["ended_at"] = now
            j["error"] = {"type": kind, "message": message}
            j.setdefault("log", []).append({"t": now, "text": f"FAILED ({kind}): {message}"})
        self._update_job(mutate)

    def _run_job(self, jid: str, repo: str, ch: str, cur: dict, target: dict) -> None:
        stage_root = tempfile.mkdtemp(prefix=f"tandemapp-upd-{jid}-")
        step_ref = ["fetch"]
        try:
            if cur["install_kind"] == "release":
                spec = self._prepare_release_layout(jid, ch, cur, target, stage_root, step_ref)
            elif cur["install_kind"] == "git":
                spec = self._prepare_git_layout(jid, repo, ch, cur, target, stage_root, step_ref)
            else:
                raise AppUpdateError(409, "not_updatable",
                                     f"Unsupported install layout: {cur['install_kind']}")

            self._set_step("restart", "running", "Launching isolated restart & health verifier",
                           step_ref)
            self._log("Handing switch & restart to isolated verifier")
            self._launch_runner(spec)
        except AppUpdateError as exc:
            self._fail_job(step_ref[0], exc.kind, exc.message)
        except Exception as exc:                                     # noqa: BLE001
            self._fail_job(step_ref[0], "internal_error", f"{type(exc).__name__}: {exc}")
        finally:
            shutil.rmtree(stage_root, ignore_errors=True)

    # ------------------------------------------------------------------ prepare: release layout

    def _prepare_release_layout(self, jid: str, ch: str, cur: dict, target: dict,
                                stage_root: str, step_ref: list[str]) -> dict:
        self._set_step("fetch", "running", f"Downloading {ch}", step_ref)
        archive = os.path.join(stage_root, "update.tar.gz")
        if ch == "release":
            asset_url = target["asset_url"]
            asset_name = target["asset_name"]
            sha_url = target["sha256_url"]
            self._log(f"Downloading {asset_name}")
            got_sha = self._download(asset_url, archive, self.env)
            sha_file = os.path.join(stage_root, "checksum.txt")
            self._download(sha_url, sha_file, self.env, max_bytes=256 * 1024)
            with open(sha_file, encoding="utf-8", errors="replace") as f:
                want_sha = _parse_sha256(f.read(), asset_name)
            if not want_sha or want_sha != got_sha:
                raise AppUpdateError(502, "checksum_mismatch",
                                     f"SHA-256 verification failed for {asset_name} "
                                     f"(expected {want_sha or 'none'}, got {got_sha})")
            self._log(f"Verified SHA-256 ({got_sha[:16]}…)")
            self._set_step("fetch", "done", f"SHA-256 verified ({got_sha[:12]})")
        else:
            tar_url = target["tarball_url"]
            sha = target["commit"]
            self._log(f"Downloading main commit {sha[:12]}")
            self._download(tar_url, archive, self.env)
            self._set_step("fetch", "done", f"Downloaded {sha[:12]}")

        self._set_step("prepare", "running", "Extracting archive", step_ref)
        extract_dir = os.path.join(stage_root, "src")
        os.makedirs(extract_dir, exist_ok=True)
        src = safe_extract_tar(archive, extract_dir)

        if not os.path.isfile(os.path.join(src, "proxy", "__main__.py")) or \
                not os.path.isfile(os.path.join(src, "packaging", "linux", "tandem-app.sh")):
            raise AppUpdateError(502, "bad_archive",
                                 "Downloaded archive is not a valid TandemApp tree.")

        if ch == "main" and target.get("commit"):
            with open(os.path.join(src, ".tandem-commit"), "w", encoding="utf-8") as f:
                f.write(target["commit"] + "\n")

        from tandemapp import bundle as bundle_mod
        dist = os.path.join(src, "dashboard", "dist")
        if ch == "release":
            v = bundle_mod.verify(dist)
            if not v["ok"]:
                raise AppUpdateError(502, "bad_bundle",
                                     "Release dashboard bundle failed verification: "
                                     + "; ".join(v["problems"]))
            manifest = bundle_mod.read_manifest(dist) or {}
            self._log(f"Dashboard bundle verified ({str(manifest.get('sha256') or '')[:12]})")
            self._set_step("prepare", "done", "Prebuilt dashboard verified")
        else:
            self._set_step("prepare", "running", "Building dashboard from main (npm ci + build)",
                           step_ref)
            self._log("Building dashboard from main with Node.js")
            rc, out, err = self._run_build(
                [sys.executable, os.path.join(src, "tools", "dashboard_bundle.py"),
                 "build", "--commit", target["commit"]])
            if rc != 0:
                tail = (err or out or "").strip().splitlines()[-8:]
                raise AppUpdateError(500, "build_failed",
                                     "Dashboard build failed: " + " | ".join(tail))
            manifest = bundle_mod.read_manifest(dist) or {}
            self._log(f"Dashboard built ({str(manifest.get('sha256') or '')[:12]})")
            self._set_step("prepare", "done", "Dashboard built & verified")

        self._set_step("install", "running", "Staging sibling release", step_ref)
        inst = self._load_installer()
        try:
            version = inst.read_version(src)
            files = inst.release_files(src)
            digest = inst.tree_hash(src, files)
            rid = inst.release_id(version, digest)
            prefix = cur["prefix"]
            rel_dir = os.path.join(prefix, "releases", rid)
            if not os.path.isdir(rel_dir):
                os.makedirs(os.path.dirname(rel_dir), exist_ok=True)
                inst.copy_release(src, files, rel_dir)
                self._log(f"Staged release {rid} ({len(files)} files)")
            else:
                self._log(f"Release {rid} already staged")

            if ch == "main" and target.get("commit"):
                with open(os.path.join(rel_dir, ".tandem-commit"), "w", encoding="utf-8") as f:
                    f.write(target["commit"] + "\n")

            venv_dir = self._ensure_venv(inst, prefix, src, cur["root"])
        except Exception as exc:
            if hasattr(inst, "Stop") and isinstance(exc, inst.Stop):
                raise AppUpdateError(500, "install_failed", exc.message) from None
            raise

        link = os.path.join(rel_dir, "venv")
        if os.path.realpath(link) != os.path.realpath(venv_dir):
            tmp_link = f"{link}.tmp-{os.getpid()}-{secrets.token_hex(4)}"
            os.symlink(venv_dir, tmp_link)
            os.replace(tmp_link, link)
        self._set_step("install", "done", f"Staged releases/{rid}")

        return {
            "kind": "release",
            "job_id": jid,
            "state_dir": _state_dir(self.fleet),
            "prefix": prefix,
            "release_id": rid,
            "before_release_id": cur["release_id"],
            "old_pid": os.getpid(),
            "expected_version": version,
            "expected_commit": target.get("commit") or manifest.get("commit"),
            "expected_bundle": manifest.get("sha256"),
            "service_manager": cur["service_manager"],
            "unit": cur["unit"],
            "host": self.fleet.bind or "127.0.0.1",
            "port": self.fleet.port or 8080,
            "wait_s": 45.0,
        }

    def _run_build(self, argv: list[str]) -> tuple[int, str, str]:
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=600.0,
                               env=_sanitized_build_env(self.env))
            return r.returncode, r.stdout, r.stderr
        except (OSError, subprocess.SubprocessError) as exc:
            return 127, "", str(exc)

    def _load_installer(self):
        pkg_dir = os.path.join(self.root, "packaging")
        if pkg_dir not in sys.path:
            sys.path.insert(0, pkg_dir)
        import tandemapp_install as inst
        return inst

    def _ensure_venv(self, inst, prefix: str, src: str, current_root: str) -> str:
        deps = inst.deps_of(src)
        cur_venv = os.path.realpath(os.path.join(current_root, "venv"))
        py = os.path.join(cur_venv, "bin", "python")
        class _Args:
            venv = None
            wheels = None
        if os.path.isdir(os.path.join(prefix, "venvs")):
            return inst.ensure_venv(prefix, deps, _Args(), dry=False)
        if os.path.exists(py) and inst.venv_ok(py):
            return cur_venv
        return inst.ensure_venv(prefix, deps, _Args(), dry=False)

    # ------------------------------------------------------------------ prepare: git layout

    def _prepare_git_layout(self, jid: str, repo: str, ch: str, cur: dict, target: dict,
                            stage_root: str, step_ref: list[str]) -> dict:
        root = cur["root"]
        git_bin = shutil.which("git")
        if not git_bin:
            raise AppUpdateError(409, "not_updatable", "git is not installed on PATH.")
        rc, out, _ = self.run([git_bin, "-C", root, "status", "--porcelain"], timeout=10.0)
        if rc != 0 or out.strip():
            raise AppUpdateError(409, "dirty_worktree",
                                 "This git checkout has uncommitted changes; commit or stash them "
                                 "first.")
        rc, prev_head, _ = self.run([git_bin, "-C", root, "rev-parse", "HEAD"], timeout=10.0)
        if rc != 0 or not SHA40_RE.fullmatch(prev_head.strip().lower()):
            raise AppUpdateError(500, "git_error", "Could not read current git HEAD.")
        prev_head = prev_head.strip().lower()
        rc_br, br_out, _ = self.run([git_bin, "-C", root, "symbolic-ref", "--short", "HEAD"],
                                    timeout=5.0)
        prev_branch = br_out.strip() if rc_br == 0 and br_out.strip() else None

        remote_url = f"https://github.com/{repo}.git"
        self._set_step("fetch", "running", "Fetching from GitHub", step_ref)
        if ch == "release":
            tag = target["tag"]
            if not tag or not TAG_RE.fullmatch(tag):
                raise AppUpdateError(502, "bad_tag", f"Invalid release tag: {tag!r}")
            rc, out, err = self.run(
                [git_bin, "-C", root, "fetch", "--no-tags", remote_url,
                 f"refs/tags/{tag}:refs/tags/{tag}"],
                timeout=120.0,
            )
            if rc != 0:
                raise AppUpdateError(502, "git_fetch_failed",
                                     f"git fetch tag {tag} failed: {(err or out).strip()[:200]}")
            target_ref = f"refs/tags/{tag}"
            self._set_step("fetch", "done", f"Fetched tag {tag}")
        else:
            sha = target["commit"]
            if not sha or not SHA40_RE.fullmatch(sha):
                raise AppUpdateError(502, "bad_commit", f"Invalid commit SHA: {sha!r}")
            rc, out, err = self.run(
                [git_bin, "-C", root, "fetch", "--no-tags", remote_url, "refs/heads/main"],
                timeout=120.0,
            )
            if rc != 0:
                raise AppUpdateError(502, "git_fetch_failed",
                                     f"git fetch main failed: {(err or out).strip()[:200]}")
            target_ref = sha
            self._set_step("fetch", "done", f"Fetched main ({sha[:12]})")

        from tandemapp import bundle as bundle_mod
        staged_dist = None
        if ch == "release":
            self._set_step("prepare", "running", "Downloading verified release dashboard bundle",
                           step_ref)
            if target.get("dashboard_url") and target.get("dashboard_sha256_url"):
                d_arc = os.path.join(stage_root, "dashboard.tar.gz")
                d_name = os.path.basename(urllib.parse.urlsplit(target["dashboard_url"]).path)
                got_sha = self._download(target["dashboard_url"], d_arc, self.env)
                s_file = os.path.join(stage_root, "dash.sha256")
                self._download(target["dashboard_sha256_url"], s_file, self.env, max_bytes=256 * 1024)
                with open(s_file, encoding="utf-8", errors="replace") as f:
                    want_sha = _parse_sha256(f.read(), d_name)
                if not want_sha or want_sha != got_sha:
                    raise AppUpdateError(502, "checksum_mismatch",
                                         f"SHA-256 mismatch for {d_name}")
                d_dir = os.path.join(stage_root, "dash-dist")
                os.makedirs(d_dir, exist_ok=True)
                staged_dist = safe_extract_tar(d_arc, d_dir)
            else:
                # Fallback: extract verified dashboard/dist directly from the release archive.
                r_arc = os.path.join(stage_root, "release.tar.gz")
                r_name = target["asset_name"]
                got_sha = self._download(target["asset_url"], r_arc, self.env)
                s_file = os.path.join(stage_root, "rel.sha256")
                self._download(target["sha256_url"], s_file, self.env, max_bytes=256 * 1024)
                with open(s_file, encoding="utf-8", errors="replace") as f:
                    want_sha = _parse_sha256(f.read(), r_name)
                if not want_sha or want_sha != got_sha:
                    raise AppUpdateError(502, "checksum_mismatch",
                                         f"SHA-256 mismatch for {r_name}")
                r_dir = os.path.join(stage_root, "rel-src")
                os.makedirs(r_dir, exist_ok=True)
                top = safe_extract_tar(r_arc, r_dir)
                staged_dist = os.path.join(top, "dashboard", "dist")
            v = bundle_mod.verify(staged_dist)
            if not v["ok"]:
                raise AppUpdateError(502, "bad_bundle",
                                     "Release dashboard bundle failed verification: "
                                     + "; ".join(v["problems"]))
            self._set_step("prepare", "done", "Dashboard bundle verified")
        else:
            self._set_step("prepare", "done", "Will build dashboard after checkout")

        self._set_step("install", "done", f"Ready to switch checkout to {target_ref}")
        return {
            "kind": "git",
            "job_id": jid,
            "state_dir": _state_dir(self.fleet),
            "root": root,
            "channel": ch,
            "target_ref": target_ref,
            "before_head": prev_head,
            "before_branch": prev_branch,
            "old_pid": os.getpid(),
            "expected_version": target.get("version"),
            "expected_commit": target.get("commit"),
            "staged_dist": staged_dist,
            "service_manager": cur["service_manager"],
            "unit": cur["unit"],
            "host": self.fleet.bind or "127.0.0.1",
            "port": self.fleet.port or 8080,
            "wait_s": 45.0,
        }

    # ------------------------------------------------------------------ isolated detached runner

    def _launch_runner(self, spec: dict) -> None:
        state_dir = _state_dir(self.fleet)
        run_dir = os.path.join(state_dir, "run")
        os.makedirs(run_dir, exist_ok=True)
        spec_path = os.path.join(run_dir, f"app-update-spec-{spec['job_id']}.json")
        if spec.get("staged_dist") and os.path.isdir(spec["staged_dist"]):
            keep_dist = os.path.join(run_dir, f"app-update-dist-{spec['job_id']}")
            shutil.rmtree(keep_dist, ignore_errors=True)
            shutil.copytree(spec["staged_dist"], keep_dist, symlinks=False)
            spec["staged_dist"] = keep_dist

        mgr = spec.get("service_manager") or "none"
        log_dir = os.path.join(state_dir, "logs")
        os.makedirs(log_dir, exist_ok=True)
        log_file = os.path.join(log_dir, "app-update.log")
        base_cmd = [sys.executable, "-m", "proxy.appupdate_runner", spec_path]

        def _write_spec() -> None:
            fd = os.open(spec_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, json.dumps(spec, ensure_ascii=False, indent=2).encode())
            finally:
                os.close(fd)

        if self._spawn is not None:
            _write_spec()
            self._spawn(spec_path, spec)
            return

        # 1. Linux systemd: spawn as a transient systemd user service so `systemctl --user restart`
        # of TandemApp's own unit NEVER kills the runner mid-flight.
        if mgr == "systemd":
            if shutil.which("systemd-run") and self.env.get("XDG_RUNTIME_DIR"):
                _write_spec()
                rc, out, err = self.run([
                    "systemd-run", "--user", "--no-block", "--collect",
                    f"--unit=tandemapp-selfupdate-{spec['job_id']}",
                    f"--setenv=PYTHONPATH={self.root}",
                    "--setenv=PYTHONUNBUFFERED=1",
                    "--",
                ] + base_cmd, timeout=15.0)
                if rc == 0:
                    return
                self._log(f"systemd-run unavailable ({(err or out).strip()[:120]}); "
                          "staging without auto-restart")
            # Never restart our own systemd unit from inside our own cgroup: switch safely without
            # killing the runner and ask the operator to run `systemctl --user restart`.
            spec["manual_restart"] = True
            _write_spec()
            self._spawn_detached(base_cmd, log_file)
            return

        # 2. macOS launchd: bootstrap a transient LaunchAgent in its own launchd job so
        # `launchctl kickstart -k` on the controller's LaunchAgent NEVER kills the runner.
        if mgr == "launchd":
            label = f"org.tandemllm.app.selfupdate.{spec['job_id']}"
            plist_path = os.path.join(run_dir, f"{label}.plist")
            spec["transient_launchd_label"] = label
            spec["transient_launchd_plist"] = plist_path
            _write_spec()
            plist = {
                "Label": label,
                "ProgramArguments": base_cmd,
                "RunAtLoad": True,
                "KeepAlive": False,
                "AbandonProcessGroup": True,
                "EnvironmentVariables": {
                    "PYTHONPATH": self.root,
                    "PYTHONUNBUFFERED": "1",
                    "PATH": self.env.get("PATH") or "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
                    "HOME": self.env.get("HOME") or os.path.expanduser("~"),
                },
                "StandardOutPath": log_file,
                "StandardErrorPath": log_file,
            }
            fd = os.open(plist_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, plistlib.dumps(plist))
            finally:
                os.close(fd)
            dom = f"gui/{os.getuid()}"
            rc, out, err = self.run(["launchctl", "bootstrap", dom, plist_path], timeout=15.0)
            if rc == 0:
                return
            try:
                os.unlink(plist_path)
            except OSError:
                pass
            self._log(f"launchctl bootstrap transient runner failed ({(err or out).strip()[:120]}); "
                      "staging without auto-restart")
            spec.pop("transient_launchd_label", None)
            spec.pop("transient_launchd_plist", None)
            spec["manual_restart"] = True
            _write_spec()
            self._spawn_detached(base_cmd, log_file)
            return

        # 3. Background `process` or unmanaged (`none`): detached session works directly.
        _write_spec()
        self._spawn_detached(base_cmd, log_file)

    def _spawn_detached(self, cmd: list[str], log_file: str) -> None:
        child_env = dict(self.env)
        child_env["PYTHONPATH"] = self.root + (
            f":{child_env['PYTHONPATH']}" if child_env.get("PYTHONPATH") else "")
        child_env["PYTHONUNBUFFERED"] = "1"
        with open(log_file, "ab") as out:
            subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=out,
                env=child_env,
                start_new_session=True,
                close_fds=True,
            )

    # ------------------------------------------------------------------ routes

    def handle(self, method: str, sub: list[str], q: dict, body, who: str, now: float) -> dict:
        if method == "GET" and not sub:
            refresh = str(q.get("refresh") or "").lower() in ("1", "true", "yes")
            return self.status(now, refresh=refresh)
        if method == "POST" and sub == ["channel"]:
            if not isinstance(body, dict) or not isinstance(body.get("channel"), str):
                raise AppUpdateError(400, "bad_request", "channel is required (release or main)")
            return self.set_channel(body["channel"], who, now)
        if method == "POST" and not sub:
            return self.start(body, who, now)
        raise AppUpdateError(404, "not_found",
                             f"no route {method} /v1/fleet/app/update/{'/'.join(sub)}".rstrip("/"))
