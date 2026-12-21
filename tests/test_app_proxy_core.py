"""Regression tests for the app-proxy-core audit findings (CPU only)."""

from __future__ import annotations

import io
import os
import socket
import sys
import threading
import time
from email.message import Message
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from proxy import accounts as accounts_mod  # noqa: E402
from proxy import app as proxy_app  # noqa: E402
from proxy import config_api, configv2, deployments, hookstore, nodeclient  # noqa: E402
from proxy import providerstore, relay  # noqa: E402
from tandemapp import http_body  # noqa: E402


def test_unsaved_test_does_not_forward_a_saved_key_to_another_url(monkeypatch):
    saved = {"id": "b", "url": "https://saved.example/v1"}
    probes = []
    cfg = SimpleNamespace(backend=lambda bid: saved, key_for=lambda bid: "saved-secret")
    svc = SimpleNamespace(cfg=cfg, log=None)

    def probe(backend, key, log=None):
        probes.append((backend["url"], key))
        return {"ok": True, "status": 200, "latency_ms": 1, "error": None, "models": []}

    monkeypatch.setattr(config_api.health_mod, "probe", probe)
    config_api._test_unsaved(svc, {"id": "b", "kind": "generic",
                                   "url": "https://attacker.example/v1"})
    assert probes[-1] == ("https://attacker.example/v1", None)
    config_api._test_unsaved(svc, {"id": "b", "kind": "generic", "url": saved["url"]})
    assert probes[-1] == (saved["url"], "saved-secret")


def test_provider_grant_binds_scheme_and_port():
    store = providerstore.ProviderStore.__new__(providerstore.ProviderStore)
    store._secret = b"test-secret"
    old = {"id": "p", "kind": "systemone-http", "endpoint": "https://203.0.113.9/a",
           "questions": {}, "version": 1}
    old["grant"] = {"destinations": {"203.0.113.9": False},
                    "_origins": {providerstore._origin_key(old["endpoint"]): False},
                    "confirmed_by": "admin"}
    new = dict(old, endpoint="https://203.0.113.9:8443/a")
    assert providerstore.ProviderStore.needs_grant(old, new)
    assert providerstore.ProviderStore.needs_grant(
        old, dict(old, endpoint="http://203.0.113.9/a"))
    with pytest.raises(providerstore.ProviderError) as refused:
        store._grant(old, new, "who", None)
    assert refused.value.status == 409
    grant, changed = store._grant(old, new, "who", refused.value.extra["confirm"])
    assert changed and grant["_origins"] != old["grant"]["_origins"]
    # The old host-only grant cannot authorize the new origin at call time either.
    assert not providerstore.granted(dict(old, endpoint=new["endpoint"]), new["endpoint"])


def test_hook_grant_binds_endpoint_and_confirm_to_it():
    store = hookstore.HookStore.__new__(hookstore.HookStore)
    store._secret = b"test-secret"
    old = {"id": "h", "kind": "http", "payload": "full",
           "endpoint": "http://203.0.113.7/a", "version": 1}
    old["grant"] = {"destination": "203.0.113.7", "lan": False, "confirmed_by": "admin",
                    "_destination": store.destination_key(old)}
    changed = dict(old, endpoint="http://203.0.113.7:8080/a")
    with pytest.raises(hookstore.HookError) as refused:
        store._grant(old, changed, "who", None)
    confirm = refused.value.extra["confirm"]
    # A token for one path/port cannot be replayed for another endpoint on the same host.
    with pytest.raises(hookstore.HookError):
        store._grant(old, dict(old, endpoint="http://203.0.113.7/b"), "who", confirm)
    grant, changed_now = store._grant(old, changed, "who", confirm)
    assert changed_now and grant["_destination"] != old["grant"]["_destination"]


def test_owner_reset_rechecks_role_inside_the_store_critical_section():
    class Conn:
        def execute(self, *args):
            raise AssertionError("the update must not happen after a role change")

    cfg = SimpleNamespace(_lock=threading.RLock(), _conn=Conn())
    store = accounts_mod.AccountStore.__new__(accounts_mod.AccountStore)
    store.cfg = cfg
    store.clock = lambda: 0.0
    row = {"role": "owner"}
    store.get = lambda account_id: row
    with pytest.raises(accounts_mod.AccountError) as refused:
        store.set_code("a", actor="test", owner=False)
    assert refused.value.status == 403 and refused.value.code == "permission_denied"


def test_relay_pump_refuses_an_oversized_event_but_not_many_small_events(monkeypatch):
    monkeypatch.setattr(relay, "MAX_EVENT_BYTES", 16)

    class Conn:
        def __init__(self, piece):
            self.piece = piece

        def body(self, *args):
            yield self.piece

        def close(self):
            pass

    class Adapter:
        translates = False

        def read_frame(self, *args):
            return False, False

    class Writer:
        def __init__(self):
            self.data = bytearray()

        def write(self, data):
            self.data += data

        def flush(self):
            pass

    def pump(piece):
        rec = SimpleNamespace(hk=None, watch=None, frames=0, t_first_out=None,
                              t_first_frame=None)
        st = SimpleNamespace(kind="generic", tool_name=None, tool_chars=0,
                             reasoning="", native=None, usage=None)
        writer = Writer()
        r = relay.Relay.__new__(relay.Relay)
        r._pump(Conn(piece), "/v1/chat/completions", Adapter(), st, False, rec, writer,
                {"idle": 1}, None, None)
        return writer.data

    with pytest.raises(relay.http1.UpstreamError):
        pump(b"x" * 17)
    assert pump(b"data: a\n\ndata: b\n\n") == b"data: a\n\ndata: b\n\n"


class _Response:
    status = 200

    def __init__(self, data):
        self.f = io.BytesIO(data)
        self.read_sizes = []

    def read(self, n=-1):
        self.read_sizes.append(n)
        return self.f.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None


def test_deployment_response_reads_are_bounded(monkeypatch):
    monkeypatch.setattr(deployments, "MAX_RESPONSE_BYTES", 8)
    response = _Response(b"123456789")
    with pytest.raises(ValueError):
        deployments._read_limited(response)
    assert max(response.read_sizes) <= 9

    deps = deployments.Deployments.__new__(deployments.Deployments)
    backend = {"id": "b", "url": "http://127.0.0.1:1/v1"}
    deps.cfg = SimpleNamespace(key_for=lambda bid: None, backend=lambda bid: backend)
    monkeypatch.setattr(deployments.urllib.request, "urlopen",
                        lambda *args, **kwargs: _Response(b"123456789"))
    status, doc = deps._call(backend, "/v1/tokenize", {}, 1)
    assert status == 502 and doc["error"]["type"] == "upstream_error"
    ok, why = deps.warm("b", "m", 1)
    assert not ok and "over the limit" in why

    def http_error(*args, **kwargs):
        raise deployments.urllib.error.HTTPError("http://x", 400, "bad", {},
                                                 io.BytesIO(b"123456789"))

    monkeypatch.setattr(deployments.urllib.request, "urlopen", http_error)
    status, doc = deps._call(backend, "/v1/tokenize", {}, 1)
    assert status == 502 and doc["error"]["type"] == "upstream_error"


def test_nodeclient_response_cap_and_total_deadline():
    response = _Response(b"123456789")
    with pytest.raises(ValueError):
        nodeclient.read_response(response, limit=8)
    assert max(response.read_sizes) <= 9

    class Slow:
        def read(self, n=-1):
            time.sleep(0.02)
            return b"x"

    with pytest.raises(socket.timeout):
        nodeclient.read_response(Slow(), deadline=time.monotonic() + 0.001)


def test_fleet_setup_non_sse_response_is_bounded(monkeypatch):
    monkeypatch.setattr(nodeclient, "MAX_RESPONSE_BYTES", 4)
    response = _Response(b"12345")
    conn = SimpleNamespace(closed=False, close=lambda: setattr(conn, "closed", True))
    fleet = SimpleNamespace(setup=SimpleNamespace(
        open=lambda *args: (200, "application/json", [], conn, response)))
    svc = SimpleNamespace(auth=SimpleNamespace(who_of=None))
    monkeypatch.setitem(proxy_app.STATE, "fleet", fleet)
    monkeypatch.setitem(proxy_app.STATE, "svc", svc)
    handler = proxy_app.Handler.__new__(proxy_app.Handler)
    handler.path = "/v1/fleet/nodes/n/setup/device"
    handler.headers = {}
    handler._allowed = lambda route: True
    errors = []
    handler._json = lambda code, payload, extra_headers=(): errors.append((code, payload))
    handler._fleet_setup("GET", "n", ["device"], None)
    assert errors[0][0] == 502 and conn.closed


def test_deployment_worker_exception_fails_the_job():
    deps = deployments.Deployments.__new__(deployments.Deployments)
    member = {"node": "n", "alias": "Node"}
    rec = {"id": "d", "name": "d", "type": "single", "state": "stopped"}
    job = {"by": "who", "steps": []}
    deps.cfg = SimpleNamespace(put_deployment=lambda *args, **kwargs: None)
    deps.members = lambda record: [member]
    deps._up = lambda *args: (_ for _ in ()).throw(RuntimeError("boom"))
    deps._step = lambda job, node, alias, phase, text: job["steps"].append(
        {"phase": phase, "text": text, "alias": alias})
    deps._event = lambda *args: None
    deps._aliases = lambda record: "Node"
    with pytest.raises(deployments.DeployError) as refused:
        deps._job_start(job, rec, {})
    assert refused.value.kind == "start_failed"
    assert job["steps"][0]["phase"] == "failed" and "RuntimeError" in job["steps"][0]["text"]


def test_deployment_patch_and_delete_recheck_running_under_lock():
    deps = deployments.Deployments.__new__(deployments.Deployments)
    deps._lock = threading.Lock()
    deps._running = set()
    deps._sticky = {}
    old = {"id": "d", "name": "d", "type": "single", "options": {}}
    deps.record = lambda did: old
    deps.check = lambda body, who, record: (deps._running.add("d") or {"options": {}})
    deps.cfg = SimpleNamespace(put_deployment=lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError("patch wrote during a job")), delete_deployment=lambda *args, **kwargs: None)
    with pytest.raises(deployments.DeployError) as refused:
        deps.patch("d", {"name": "new"}, "who", 0)
    assert refused.value.kind == "busy"

    deps._running.clear()
    deps._lock = threading.Lock()
    real_lock = deps._lock

    class RaceLock:
        def __enter__(self):
            deps._running.add("d")
            return real_lock.__enter__()

        def __exit__(self, *args):
            return real_lock.__exit__(*args)

    deps._lock = RaceLock()
    with pytest.raises(deployments.DeployError) as refused:
        deps.delete("d", "who")
    assert refused.value.kind == "busy"


def test_chunked_plugin_upload_is_capped_before_chunk_read(monkeypatch):
    from proxy import pluginapi

    monkeypatch.setattr(pluginapi, "UPLOAD_MAX", 3)
    handler = proxy_app.Handler.__new__(proxy_app.Handler)
    handler.path = "/v1/fleet/plugins/upload"
    handler.headers = Message()
    handler.headers["Transfer-Encoding"] = "chunked"
    handler.rfile = io.BytesIO(b"4\r\ntest\r\n0\r\n\r\n")
    handler.close_connection = False
    handler._body_done = False
    with pytest.raises(http_body.BodyError) as refused:
        handler._read_raw()
    assert refused.value.code == 413 and handler.close_connection
    assert handler.rfile.tell() == 3  # only the chunk-size line was consumed

    handler.rfile = io.BytesIO(b"3\r\nabc\r\n0\r\n\r\n")
    handler.close_connection = False
    handler._body_done = False
    assert handler._read_raw() == b"abc"


def test_config_export_removes_url_credentials():
    clean = configv2._clean_url
    assert clean("https://user:pass@example.com/repo?token=secret&ref=main#fragment") == \
        "https://example.com/repo?ref=main"
    assert clean("https://example.com/repo?api_key=secret&password=x") == \
        "https://example.com/repo"
    assert clean("https://example.com/repo?ref=main#token=secret") == \
        "https://example.com/repo?ref=main"
    assert clean("https://[::1]:8443/repo?token=x") == "https://[::1]:8443/repo"
