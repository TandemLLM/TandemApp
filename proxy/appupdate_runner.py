"""Detached self-update runner (`python -m proxy.appupdate_runner <spec.json>`).

Runs outside TandemApp's own systemd unit (`systemd-run --user` transient unit on Linux) or
outside its LaunchAgent (`launchctl bootstrap` transient job on macOS), so restarting the
TandemApp service never terminates the updater mid-flight. Switches `<prefix>/current` (or the
git checkout), restarts the service, verifies that a NEW controller PID answers `/health` +
`/dashboard/` with the expected bundle hash, and automatically rolls back on failure.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

from proxy import appupdate


def _run(argv: list[str], timeout: float = 120.0, env: dict | None = None) -> tuple[int, str, str]:
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env)
        return r.returncode, r.stdout, r.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)


def _update_job(state_dir: str, mutator) -> None:
    job = appupdate.read_job(state_dir) or {}
    mutator(job)
    job["updated_at"] = round(time.time(), 3)
    if len(job.get("log") or []) > appupdate.LOG_MAX:
        job["log"] = job["log"][-appupdate.LOG_MAX:]
    appupdate.write_job(state_dir, job)


def _log(state_dir: str, text: str) -> None:
    now = round(time.time(), 3)
    _update_job(state_dir, lambda j: j.setdefault("log", []).append({"t": now, "text": text}))


def _set_step(state_dir: str, step_id: str, state: str, detail: str | None = None) -> None:
    def mutate(j: dict) -> None:
        for s in j.get("steps") or []:
            if s["id"] == step_id:
                s["state"] = state
                if detail is not None:
                    s["detail"] = detail
                break
    _update_job(state_dir, mutate)


def _switch_symlink(prefix: str, rid: str) -> str | None:
    cur = os.path.join(prefix, "current")
    before = os.path.basename(os.readlink(cur)) if os.path.islink(cur) else None
    tmp = f"{cur}.tmp-{os.getpid()}-{secrets.token_hex(4)}"
    os.symlink(os.path.join("releases", rid), tmp)
    os.replace(tmp, cur)
    return before


def _is_controller_pid(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    # Check /proc/<pid>/cmdline on Linux, else `ps -o command= -p <pid>` on macOS.
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmd = f.read().replace(b"\x00", b" ").decode("utf-8", "replace")
        return "proxy" in cmd and "serve" in cmd
    except OSError:
        rc, out, _ = _run(["ps", "-o", "command=", "-p", str(pid)], timeout=3.0)
        return rc == 0 and "proxy" in out and "serve" in out


def _clean_process_env(state_dir: str) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("TANDEM_APP_PYTHON", None)
    env["TANDEM_APP_STATE"] = state_dir
    return env


def _restart_service(mgr: str, unit: str | None, launch_root: str | None,
                     state_dir: str, *, old_pid: int | None = None,
                     manual_restart: bool = False, run=_run) -> tuple[bool, str]:
    """Restart the running controller service. Returns `(restarted, note)`."""
    if manual_restart:
        hint = (f"systemctl --user restart {unit}" if mgr == "systemd" and unit
                else f"launchctl kickstart -k gui/{os.getuid()}/{unit}" if mgr == "launchd" and unit
                else "restart TandemApp")
        return False, f"Staged safely; run `{hint}` to load the new version."

    if mgr == "systemd" and unit:
        rc, out, err = run(["systemctl", "--user", "restart", unit], timeout=60.0)
        if rc != 0:
            raise RuntimeError(f"systemctl --user restart {unit} failed: {(err or out).strip()}")
        return True, f"Restarted systemd user unit {unit}"

    if mgr == "launchd" and unit:
        dom = f"gui/{os.getuid()}"
        rc, out, err = run(["launchctl", "kickstart", "-k", f"{dom}/{unit}"], timeout=60.0)
        if rc != 0:
            plist = os.path.expanduser(f"~/Library/LaunchAgents/{unit}.plist")
            run(["launchctl", "bootout", f"{dom}/{unit}"], timeout=30.0)
            rc2, out2, err2 = run(["launchctl", "bootstrap", dom, plist], timeout=30.0)
            if rc2 != 0:
                raise RuntimeError(f"launchctl restart {unit} failed: {(err2 or out2 or err).strip()}")
        return True, f"Restarted launchd job {unit}"

    if mgr == "process" and launch_root:
        pid_file = os.path.join(state_dir, "tandem-app.pid")
        pid = None
        try:
            with open(pid_file) as f:
                pid = int(f.read(64).strip())
        except (OSError, ValueError):
            pid = old_pid
        if pid is not None and (pid == old_pid or _is_controller_pid(pid)):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
            dead = False
            for _ in range(40):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    dead = True
                    break
                time.sleep(0.25)
            if not dead:
                try:
                    os.kill(pid, signal.SIGKILL)
                    time.sleep(0.5)
                except OSError:
                    pass
        launcher = os.path.join(launch_root, "packaging", "linux", "tandem-app.sh")
        if not os.path.isfile(launcher):
            raise RuntimeError(f"launcher not found at {launcher}")
        log_dir = os.path.join(state_dir, "logs")
        os.makedirs(log_dir, exist_ok=True)
        with open(os.path.join(log_dir, "tandem-app.log"), "ab") as out:
            p = subprocess.Popen(
                ["bash", launcher],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=out,
                env=_clean_process_env(state_dir),
                start_new_session=True,
                close_fds=True,
            )
        with open(pid_file, "w") as f:
            f.write(f"{p.pid}\n")
        return True, f"Restarted background process (pid {p.pid})"

    return False, "No service manager detected; restart TandemApp manually to load the new version."


def _cli_token(state_dir: str) -> str | None:
    try:
        with open(os.path.join(state_dir, "run", "cli.token")) as f:
            got = f.read(512).strip()
        return got if got.startswith("tdm-") else None
    except OSError:
        return None


def _pid_alive(pid: int | None) -> bool:
    if pid is None or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _verify_health(host: str, port: int, version: str | None, bundle: str | None,
                   state_dir: str, wait_s: float = 45.0, *,
                   old_pid: int | None = None) -> tuple[bool, str]:
    h = "127.0.0.1" if host in ("0.0.0.0", "") else ("::1" if host == "::" else host)
    base = f"http://[{h}]:{port}" if ":" in h else f"http://{h}:{port}"
    deadline = time.monotonic() + wait_s
    last = "controller did not answer"
    # Wait briefly for an async restart to terminate the old process before checking /health.
    if old_pid is not None:
        stop_wait = min(deadline, time.monotonic() + min(15.0, wait_s / 2.0))
        while _pid_alive(old_pid) and time.monotonic() < stop_wait:
            time.sleep(0.25)
    while True:
        try:
            req = urllib.request.Request(base + "/health")
            tok = _cli_token(state_dir)
            if tok:
                req.add_header("Authorization", f"Bearer {tok}")
            with urllib.request.urlopen(req, timeout=3.0) as r:
                doc = json.loads(r.read() or b"{}")
            got_pid = doc.get("pid")
            if old_pid is not None and got_pid is not None and int(got_pid) == int(old_pid):
                last = f"/health still answered by previous process pid {old_pid}"
            else:
                got_v = doc.get("version")
                got_b = (doc.get("dashboard") or {}).get("sha256")
                if got_v is None and tok is not None:
                    last = "/health did not return version with cli.token"
                else:
                    v_ok = (version is None) or (got_v is None and doc.get("status") == "ok") or \
                        (got_v == version)
                    b_ok = (bundle is None) or (got_b is None and doc.get("status") == "ok") or \
                        (got_b == bundle)
                    if v_ok and b_ok:
                        with urllib.request.urlopen(base + "/dashboard/", timeout=3.0) as r2:
                            tag = r2.headers.get("X-Tandem-Bundle") or ""
                            if r2.status == 200 and (bundle is None or tag == bundle[:16]):
                                return True, f"{base}/ answered healthy"
                            last = f"/dashboard/ returned {r2.status} (bundle {tag or 'none'})"
                    else:
                        last = f"/health reported version={got_v!r} bundle={str(got_b)[:12]}"
        except (OSError, ValueError, urllib.error.URLError) as exc:
            last = f"{type(exc).__name__}: {exc}"[:200]
        if time.monotonic() >= deadline:
            return False, last
        time.sleep(0.5)


def execute(spec: dict, *, run=_run, restart_fn=_restart_service,
            verify_fn=_verify_health, settle_s: float = 0.8) -> int:
    state_dir = spec["state_dir"]
    kind = spec["kind"]
    mgr = spec.get("service_manager") or "none"
    unit = spec.get("unit")
    host = spec.get("host") or "127.0.0.1"
    port = int(spec.get("port") or 8080)
    wait_s = float(spec.get("wait_s") or 45.0)
    old_pid = spec.get("old_pid")
    manual_restart = bool(spec.get("manual_restart"))
    expected_version = spec.get("expected_version")
    expected_bundle = spec.get("expected_bundle")
    expected_commit = spec.get("expected_commit")

    if settle_s > 0:
        time.sleep(settle_s)

    if kind == "release":
        prefix = spec["prefix"]
        rid = spec["release_id"]
        before = spec.get("before_release_id")
        cur_link = os.path.join(prefix, "current")
        try:
            actual_before = _switch_symlink(prefix, rid)
            if actual_before:
                before = actual_before
            _log(state_dir, f"Switched current -> releases/{rid}")
            restarted, note = restart_fn(
                mgr, unit, cur_link, state_dir, old_pid=old_pid,
                manual_restart=manual_restart, run=run)
            _log(state_dir, note)
            _set_step(state_dir, "restart", "done", note)
        except Exception as exc:                                     # noqa: BLE001
            rolled = False
            if before and before != rid and os.path.isdir(os.path.join(prefix, "releases", before)):
                _switch_symlink(prefix, before)
                try:
                    restart_fn(mgr, unit, cur_link, state_dir, old_pid=old_pid,
                               manual_restart=manual_restart, run=run)
                    rolled = True
                except Exception as rb_exc:                          # noqa: BLE001
                    _log(state_dir, f"Rollback restart failed: {rb_exc}")
            _finish_failed(state_dir, "restart", "restart_failed", str(exc), rolled_back=rolled)
            return 1

        if not restarted:
            _set_step(state_dir, "verify", "done", "Waiting for manual restart")
            _finish_done(state_dir, expected_version, expected_commit, restart_required=True)
            return 0

        _set_step(state_dir, "verify", "running", "Waiting for /health on new release")
        ok, said = _call_verify(verify_fn, host, port, expected_version, expected_bundle,
                                state_dir, wait_s, old_pid=old_pid)
        if ok:
            _set_step(state_dir, "verify", "done", said)
            _finish_done(state_dir, expected_version, expected_commit, restart_required=False)
            return 0

        _log(state_dir, f"New release failed health check ({said}); rolling back")
        rolled = False
        if before and before != rid and os.path.isdir(os.path.join(prefix, "releases", before)):
            _switch_symlink(prefix, before)
            try:
                restart_fn(mgr, unit, cur_link, state_dir, old_pid=old_pid,
                           manual_restart=manual_restart, run=run)
                rolled = True
                _log(state_dir, f"Rolled back to releases/{before}")
            except Exception as exc:                                 # noqa: BLE001
                _log(state_dir, f"Rollback restart failed: {exc}")
        _finish_failed(state_dir, "verify", "health_failed",
                       f"New release did not pass health check ({said})."
                       + (" Rolled back to previous release." if rolled else ""),
                       rolled_back=rolled)
        return 1

    if kind == "git":
        root = spec["root"]
        before_head = spec["before_head"]
        before_branch = spec.get("before_branch")
        target_ref = spec["target_ref"]
        ch = spec.get("channel") or "main"
        staged_dist = spec.get("staged_dist")
        dist = os.path.join(root, "dashboard", "dist")
        dist_backup = os.path.join(state_dir, "run", f"dist-backup-{spec['job_id']}")
        try:
            if os.path.isdir(dist):
                shutil.rmtree(dist_backup, ignore_errors=True)
                shutil.copytree(dist, dist_backup, symlinks=False)
            git_bin = shutil.which("git") or "git"
            # Always check out detached so we never destructively rewrite a local branch pointer.
            rc, out, err = run([git_bin, "-C", root, "checkout", "--detach", target_ref],
                               timeout=60.0)
            if rc != 0:
                raise RuntimeError(f"git checkout {target_ref} failed: {(err or out).strip()}")
            if staged_dist and os.path.isdir(staged_dist):
                shutil.rmtree(dist, ignore_errors=True)
                shutil.copytree(staged_dist, dist, symlinks=False)
            else:
                _log(state_dir, "Building dashboard in git checkout")
                cmd = [sys.executable, os.path.join(root, "tools", "dashboard_bundle.py"), "build"]
                if expected_commit:
                    cmd += ["--commit", expected_commit]
                rc, out, err = run(cmd, timeout=600.0,
                                   env=appupdate._sanitized_build_env(os.environ))
                if rc != 0:
                    raise RuntimeError(f"dashboard build failed: {(err or out).strip()[-300:]}")
            try:
                with open(os.path.join(root, "VERSION")) as f:
                    expected_version = f.read().strip() or expected_version
            except OSError:
                pass
            try:
                with open(os.path.join(dist, "bundle.json")) as f:
                    expected_bundle = json.load(f).get("sha256")
            except (OSError, ValueError):
                pass
            restarted, note = restart_fn(
                mgr, unit, root, state_dir, old_pid=old_pid,
                manual_restart=manual_restart, run=run)
            _log(state_dir, note)
            _set_step(state_dir, "restart", "done", note)
        except Exception as exc:                                     # noqa: BLE001
            rolled = _rollback_git(root, before_head, before_branch, dist, dist_backup, mgr, unit,
                                   state_dir, old_pid=old_pid, manual_restart=manual_restart,
                                   run=run, restart_fn=restart_fn)
            _finish_failed(state_dir, "restart", "git_update_failed", str(exc), rolled_back=rolled)
            return 1
        finally:
            if staged_dist:
                shutil.rmtree(staged_dist, ignore_errors=True)

        if not restarted:
            shutil.rmtree(dist_backup, ignore_errors=True)
            _set_step(state_dir, "verify", "done", "Waiting for manual restart")
            _finish_done(state_dir, expected_version, expected_commit, restart_required=True)
            return 0

        _set_step(state_dir, "verify", "running", "Waiting for /health")
        ok, said = _call_verify(verify_fn, host, port, expected_version, expected_bundle,
                                state_dir, wait_s, old_pid=old_pid)
        if ok:
            shutil.rmtree(dist_backup, ignore_errors=True)
            _set_step(state_dir, "verify", "done", said)
            _finish_done(state_dir, expected_version, expected_commit, restart_required=False)
            return 0

        rolled = _rollback_git(root, before_head, before_branch, dist, dist_backup, mgr, unit,
                               state_dir, old_pid=old_pid, manual_restart=manual_restart,
                               run=run, restart_fn=restart_fn)
        _finish_failed(state_dir, "verify", "health_failed",
                       f"Updated checkout did not pass health check ({said})."
                       + (" Rolled back." if rolled else ""),
                       rolled_back=rolled)
        return 1

    _finish_failed(state_dir, "restart", "bad_spec", f"Unknown update kind: {kind}",
                   rolled_back=False)
    return 1


def _call_verify(verify_fn, host, port, version, bundle, state_dir, wait_s, *, old_pid):
    try:
        return verify_fn(host, port, version, bundle, state_dir, wait_s, old_pid=old_pid)
    except TypeError:
        return verify_fn(host, port, version, bundle, state_dir, wait_s)


def _rollback_git(root: str, before_head: str, before_branch: str | None, dist: str,
                  dist_backup: str, mgr: str, unit: str | None, state_dir: str, *,
                  old_pid: int | None, manual_restart: bool, run, restart_fn) -> bool:
    git_bin = shutil.which("git") or "git"
    if before_branch:
        rc, _, _ = run([git_bin, "-C", root, "checkout", "--force", before_branch], timeout=60.0)
    else:
        rc, _, _ = run([git_bin, "-C", root, "checkout", "--force", "--detach", before_head],
                       timeout=60.0)
    if os.path.isdir(dist_backup):
        shutil.rmtree(dist, ignore_errors=True)
        shutil.copytree(dist_backup, dist, symlinks=False)
        shutil.rmtree(dist_backup, ignore_errors=True)
    if rc == 0:
        try:
            restart_fn(mgr, unit, root, state_dir, old_pid=old_pid,
                       manual_restart=manual_restart, run=run)
            return True
        except Exception:                                            # noqa: BLE001
            return False
    return False


def _finish_done(state_dir: str, version: str | None, commit: str | None, *,
                 restart_required: bool) -> None:
    now = round(time.time(), 3)
    def mutate(j: dict) -> None:
        j["state"] = "done"
        j["ended_at"] = now
        j["installed_version"] = version
        j["installed_commit"] = commit
        j["restart_required"] = restart_required
        j.setdefault("log", []).append({
            "t": now,
            "text": ("Update staged; restart TandemApp to finish." if restart_required
                     else f"TandemApp updated successfully ({version or commit or 'done'})."),
        })
    _update_job(state_dir, mutate)


def _finish_failed(state_dir: str, step_id: str, kind: str, message: str, *,
                   rolled_back: bool) -> None:
    now = round(time.time(), 3)
    def mutate(j: dict) -> None:
        for s in j.get("steps") or []:
            if s["id"] == step_id:
                s["state"] = "failed"
                s["detail"] = message[:160]
        j["state"] = "failed"
        j["ended_at"] = now
        j["rolled_back"] = rolled_back
        j["error"] = {"type": kind, "message": message}
        j.setdefault("log", []).append({"t": now, "text": f"FAILED ({kind}): {message}"})
    _update_job(state_dir, mutate)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m proxy.appupdate_runner <spec.json>", file=sys.stderr)
        return 2
    spec_path = args[0]
    with open(spec_path, encoding="utf-8") as f:
        spec = json.load(f)
    try:
        return execute(spec)
    finally:
        try:
            os.unlink(spec_path)
        except OSError:
            pass
        plist = spec.get("transient_launchd_plist")
        if plist:
            try:
                os.unlink(plist)
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())
