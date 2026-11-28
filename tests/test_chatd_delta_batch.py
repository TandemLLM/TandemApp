"""CPU unit tests for `chatd`'s batched delta event persistence and in-memory `event_ring` replay.

Verifies:
  1  `part.delta` and `tool.output` bursts perform zero SQLite write transactions while streaming
     under the batch cap, advance `snapshot()["seq"]` and live subscribers immediately, and flush
     atomically in one transaction on a structural event (`part.done` / `run.done`) or
     `_persist_live`                                              test_delta_burst_batches_sqlite_writes
  2  `attach(cid, after)` serves catch-up from `Conv.event_ring` with zero SQLite queries, and
     falls back cleanly to SQLite (flushing `pending_events` first) when `event_ring` no longer
     covers `after`                                               test_attach_replays_from_ring_and_sqlite_fallback
  3  `Service.shutdown()` flushes pending delta events to SQLite  test_shutdown_flushes_pending_deltas
"""

from __future__ import annotations

import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

from chatd_util import Chat  # noqa: E402


def test_delta_burst_batches_sqlite_writes():
    c = Chat()
    try:
        cid = c.new()
        conv = c.svc.conv(cid)
        tx_calls = 0
        orig_tx = c.svc.store.tx

        def counted_tx():
            nonlocal tx_calls
            tx_calls += 1
            return orig_tx()

        c.svc.store.tx = counted_tx
        sub, replay = c.svc.attach(cid, None)
        assert sub is not None and replay == []

        # Structural event (`part.added`) writes immediately (1 tx).
        s0 = c.svc.emit(conv, {"type": "part.added", "message_id": "m1",
                               "part": {"type": "text", "text": ""}}, run_id="r1")
        assert tx_calls == 1

        # 25 `part.delta` + 5 `tool.output` events: zero SQLite transactions on the hot path!
        tx_before_deltas = tx_calls
        for i in range(25):
            c.svc.emit(conv, {"type": "part.delta", "message_id": "m1", "index": 0,
                              "field": "text", "delta": f"tok{i} "}, run_id="r1")
        for i in range(5):
            c.svc.emit(conv, {"type": "tool.output", "message_id": "m1",
                              "call_id": "call1", "delta": f"out{i}\n"}, run_id="r1")
        assert tx_calls == tx_before_deltas, "deltas under 200 must not touch SQLite"
        assert len(conv.pending_events) == 30

        # Snapshot sees the exact in-memory `seq` immediately.
        snap = c.svc.snapshot(cid)
        assert int(snap["seq"]) == s0 + 30

        # Live subscriber received all 31 events in exact seq order.
        live_items = sub.take(0.1)
        assert [it[0] for it in live_items] == list(range(s0, s0 + 31))
        c.svc.detach(cid, sub)
        sub.close()

        # Structural event (`part.done`) flushes all 30 pending deltas + itself in ONE tx.
        s_done = c.svc.emit(conv, {"type": "part.done", "message_id": "m1", "index": 0},
                            run_id="r1")
        assert tx_calls == tx_before_deltas + 1
        assert conv.pending_events == []
        assert s_done == s0 + 31

        rows = c.svc.store.all("SELECT seq, type FROM events WHERE conversation_id = ? "
                               "AND seq >= ? ORDER BY seq", (cid, s0))
        assert [r["seq"] for r in rows] == list(range(s0, s_done + 1))
        assert c.svc.store.one("SELECT last_seq FROM conversations WHERE id = ?",
                               (cid,))[0] == s_done

        # `_persist_live` combines pending deltas + message update into ONE tx.
        um = c.svc._insert_message(cid, None, "assistant", [{"type": "text", "text": "hi"}],
                                   "streaming")
        with conv.lock:
            conv.live = {"id": um["id"], "parts": [{"type": "text", "text": "hello world"}],
                         "status": "streaming"}
        tx_before_persist = tx_calls
        for i in range(4):
            c.svc.emit(conv, {"type": "part.delta", "message_id": um["id"], "index": 0,
                              "field": "text", "delta": f"d{i}"}, run_id="r1")
        assert tx_calls == tx_before_persist
        c.svc._persist_live(conv)
        assert tx_calls == tx_before_persist + 1
        assert conv.pending_events == []
        stored_parts = json.loads(c.svc.store.one("SELECT parts FROM messages WHERE id = ?",
                                                  (um["id"],))[0])
        assert stored_parts == [{"type": "text", "text": "hello world"}]
        assert c.svc.store.one("SELECT last_seq FROM conversations WHERE id = ?",
                               (cid,))[0] == conv.last_seq
    finally:
        c.close()


def test_attach_replays_from_ring_and_sqlite_fallback():
    c = Chat()
    try:
        cid = c.new()
        conv = c.svc.conv(cid)
        base = conv.last_seq
        for i in range(10):
            c.svc.emit(conv, {"type": "part.delta", "message_id": "m1", "index": 0,
                              "field": "text", "delta": f"w{i} "}, run_id="r1")
        assert len(conv.pending_events) == 10

        # Case 1: attach at current `last_seq` AND catch-up from `event_ring` perform 0 SQLite reads.
        sql_reads = 0
        orig_all = c.svc.store.all

        def counted_all(sql, args=()):
            nonlocal sql_reads
            if "FROM events" in sql:
                sql_reads += 1
            return orig_all(sql, args)

        c.svc.store.all = counted_all

        sub0, rep0 = c.svc.attach(cid, conv.last_seq)
        assert sub0 is not None and rep0 == [] and sql_reads == 0
        c.svc.detach(cid, sub0)
        sub0.close()

        sub1, rep1 = c.svc.attach(cid, base + 3)
        assert sub1 is not None and sql_reads == 0
        assert [r[0] for r in rep1] == list(range(base + 4, base + 11))
        assert len(conv.pending_events) == 10, "ring catch-up must not force an SQLite flush"
        c.svc.detach(cid, sub1)
        sub1.close()

        # Case 2: if `event_ring` does not cover `after` (e.g. after a restart or partial eviction),
        # `attach` flushes `pending_events` and replays contiguously from SQLite.
        with conv.lock:
            conv.event_ring.clear()
        sub2, rep2 = c.svc.attach(cid, base + 2)
        assert sub2 is not None and sql_reads == 1
        assert conv.pending_events == []
        assert [r[0] for r in rep2] == list(range(base + 3, base + 11))
        c.svc.detach(cid, sub2)
        sub2.close()
    finally:
        c.close()


def test_shutdown_flushes_pending_deltas():
    d = tempfile.mkdtemp(prefix="chatd-shutdown-flush-")
    c = Chat(data=d)
    cid = c.new()
    conv = c.svc.conv(cid)
    for i in range(6):
        c.svc.emit(conv, {"type": "part.delta", "message_id": "m1", "index": 0,
                          "field": "text", "delta": f"x{i}"}, run_id="r1")
    expected_seq = conv.last_seq
    assert len(conv.pending_events) == 6
    c.close(keep_data=True)

    c2 = Chat(data=d)
    try:
        assert int(c2.svc.snapshot(cid)["seq"]) == expected_seq
        rows = c2.svc.store.all("SELECT seq FROM events WHERE conversation_id = ? ORDER BY seq",
                                (cid,))
        assert [r["seq"] for r in rows] == list(range(1, expected_seq + 1))
    finally:
        c2.close()
        import shutil
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"  ok  {fn.__name__}")
    print(f"\n{len(fns)}/{len(fns)} passed")
