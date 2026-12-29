"""TelemetryHub (`proxy/telemetry.py`), the bridged `/v1/dashboard/system`, and the
same-machine engine auto-link (`proxy/local_autolink.py`).

  1  the ring buffer's 15m / 1h / 24h windows                    test_ring_buffer_15m_1h_24h_windows
  2  engine Prometheus metrics: tokens per block, draft acceptance, TTFT
                                                                  test_parse_engine_metrics
  3  auto-link registers a loopback tandemllm backend without enabling chat, and is idempotent
                                                                  test_autolink_registers_loopback_engine_without_enabling_chat
  4  auto-link refuses a world-writable or remote descriptor      test_autolink_rejects_world_writable_or_remote_descriptor
  5  TANDEM_LOCAL_AUTOLINK=0 leaves the backend table untouched   test_autolink_respects_disable_env
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from proxy import config as config_mod
from proxy import local_autolink
from proxy import telemetry
from scriptmode import run


def _make_cfg(tmpdir: str) -> config_mod.ConfigDB:
    path = os.path.join(tmpdir, "proxy.sqlite")
    cfg = config_mod.ConfigDB(path)
    cfg.open()
    return cfg


def test_ring_buffer_15m_1h_24h_windows() -> None:
    ring = telemetry.TelemetryRing()
    t0 = 1_700_000_000.0
    # 20 hours ago, 45 min ago, 5 min ago
    ring.record("all", {"decode_tps": 10.0, "gpu_temp_c": 50.0}, now=t0 - 20 * 3600)
    ring.record("all", {"decode_tps": 40.0, "gpu_temp_c": 60.0}, now=t0 - 45 * 60)
    ring.record("all", {"decode_tps": 85.0, "gpu_temp_c": 64.0}, now=t0 - 5 * 60)

    s15 = ring.series("all", "15m", now=t0)
    s1h = ring.series("all", "1h", now=t0)
    s24 = ring.series("all", "24h", now=t0)

    assert [p["v"] for p in s15["decode_tps"]] == [85.0]
    assert [p["v"] for p in s1h["decode_tps"]] == [40.0, 85.0]
    assert [p["v"] for p in s24["decode_tps"]] == [10.0, 40.0, 85.0]


def test_parse_engine_metrics() -> None:
    prom = """
        # HELP qse_spec_accept_per_block avg
        qse_spec_accept_per_block 4.25
        qse_spec_decode_num_draft_tokens_total 1000
        qse_spec_decode_num_accepted_tokens_total 842
        qse_time_to_first_token_seconds_sum 14.0
        qse_time_to_first_token_seconds_count 100
        """
    m = telemetry.parse_engine_metrics(prom)
    assert abs(m["tokens_per_block"] - 4.25) < 1e-9
    assert abs(m["draft_acceptance_pct"] - 84.2) < 1e-9
    assert abs(m["ttft_p50_s"] - 0.14) < 1e-9


def test_autolink_registers_loopback_engine_without_enabling_chat() -> None:
    with tempfile.TemporaryDirectory() as td:
        cfg = _make_cfg(td)
        desc_path = os.path.join(td, "local.json")
        with open(desc_path, "w", encoding="utf-8") as fh:
            json.dump({"url": "http://127.0.0.1:8000/v1", "label": "Local Spark"}, fh)
        os.chmod(desc_path, 0o600)

        created = local_autolink.autolink_local_engine(
            cfg,
            env={"TANDEM_LOCAL_AUTOLINK": "1"},
            local_file=desc_path,
            probe_fn=lambda url, token=None: url == "http://127.0.0.1:8000/v1",
        )
        assert created is not None
        assert created["id"] == "local-engine"
        assert created["kind"] == "tandemllm"
        assert created["url"] == "http://127.0.0.1:8000/v1"

        # Calling again is a no-op because a loopback tandemllm backend already exists
        again = local_autolink.autolink_local_engine(
            cfg,
            env={"TANDEM_LOCAL_AUTOLINK": "1"},
            local_file=desc_path,
            probe_fn=lambda url, token=None: True,
        )
        assert again is None


def test_autolink_rejects_world_writable_or_remote_descriptor() -> None:
    with tempfile.TemporaryDirectory() as td:
        bad_perm = os.path.join(td, "bad_perm.json")
        with open(bad_perm, "w", encoding="utf-8") as fh:
            json.dump({"url": "http://127.0.0.1:8000/v1"}, fh)
        os.chmod(bad_perm, 0o666)
        assert local_autolink.read_local_descriptor(bad_perm) is None

        remote = os.path.join(td, "remote.json")
        with open(remote, "w", encoding="utf-8") as fh:
            json.dump({"url": "http://10.0.0.55:8000/v1"}, fh)
        os.chmod(remote, 0o600)
        assert local_autolink.read_local_descriptor(remote) is None


def test_autolink_respects_disable_env() -> None:
    with tempfile.TemporaryDirectory() as td:
        cfg = _make_cfg(td)
        res = local_autolink.autolink_local_engine(
            cfg,
            env={"TANDEM_LOCAL_AUTOLINK": "0"},
            probe_fn=lambda url, token=None: True,
        )
        assert res is None


if __name__ == "__main__":
    run(globals())
