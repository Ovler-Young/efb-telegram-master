"""Restart regressions with real message objects and large unrelated state."""

import io
import json
import os
import subprocess
import sys
import textwrap
import tracemalloc
from pathlib import Path
from concurrent.futures import Future, ThreadPoolExecutor
import threading
import time

import pytest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ehforwarderbot import MsgType
from ehforwarderbot.chat import GroupChat, ChatMember

from efb_telegram_master.bot_manager import QueuedDbLogContext, TelegramBotManager
from efb_telegram_master.message import ETMMsg
from efb_telegram_master.msg_type import TGMsgType
from efb_telegram_master.outbound import OutboundQueueScheduler, QueueRequest
from tests.unit.test_outbound import DurableAdapter, send_message


def message_with_group(extra_bytes=0):
    chat = GroupChat(module_id="source", uid="group", with_self=False)
    author = ChatMember(chat, uid="author", name="Author")
    chat.members.append(author)
    other = ChatMember(chat, uid="other", vendor_specific={"unrelated": b"x" * extra_bytes})
    chat.members.append(other)
    return ETMMsg(
        uid="source-1", text="message", chat=chat, author=author,
        type=MsgType.Text, type_telegram=TGMsgType.Text,
        deliver_to=SimpleNamespace(channel_id="destination"),
    )


def test_durable_log_does_not_copy_group_cache_files_or_reply_graph():
    message = message_with_group(4 * 1024 * 1024)
    target = message_with_group(4 * 1024 * 1024)
    target.uid = "quoted-message"
    target.file_id = "remote-file-must-not-be-fetched"
    message.target = target
    message.file = io.BytesIO(b"f" * (4 * 1024 * 1024))
    message.vendor_specific = {"cache": b"v" * (4 * 1024 * 1024)}
    encoded = TelegramBotManager._encode_queued_log_context(QueuedDbLogContext(message, (123, 456)))
    assert len(encoded) < 16 * 1024, f"log-only context expanded to {len(encoded)} bytes"
    with patch.object(ETMMsg, "_load_file", side_effect=AssertionError("logging must not load files")):
        stored, old_id = TelegramBotManager._decode_queued_log_context(encoded)
    assert (stored.uid, stored.text, old_id) == ("source-1", "message", (123, 456))
    assert stored.author.uid == "author" and stored.author.chat.uid == "group"
    assert stored.target.uid == "quoted-message"
    assert stored.chat.members == []
    assert message.file.getbuffer().nbytes == 4 * 1024 * 1024


def test_reconciliation_streams_large_contexts_instead_of_fetchall(tmp_path, make_queue, queue_backend):
    queue = make_queue(tmp_path)
    try:
        with queue.connection:
            queue.connection.executemany(
                "INSERT INTO outbound_queue(priority, telegram_chat_id, operation, payload, created_at, "
                "log_context, delivery_state, completion_receipt) VALUES(0,1,'send_message',?,0,?,'sent_pending',?)",
                ((b"", b"c" * (1024 * 1024), b"\x01") for _ in range(32)),
            )
        tracemalloc.start()
        try:
            count = 0
            for row in queue.iter_sent_pending(due_before=1, limit=32):
                assert len(row.log_context) == 1024 * 1024
                count += 1
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert count == 32
        # PostgreSQL sends bytea as text, so one row briefly exists as text and as bytes.
        limit = (5 if queue_backend is None else 8) * 1024 * 1024
        assert peak < limit, f"replay batch allocated {peak} bytes"
    finally:
        queue.close()


@pytest.mark.parametrize("state,field", [
    ("queued", "payload"), ("queued", "log_context"), ("queued", "completion_receipt"),
    ("sent_pending", "log_context"), ("sent_pending", "completion_receipt"),
])
def test_oversized_legacy_record_is_retained_without_loading_it(tmp_path, state, field, make_queue, queue_backend):
    queue = make_queue(tmp_path)
    queue.MAX_REPLAY_BYTES = 1024 * 1024
    with queue.connection:
        queue.connection.execute(
            "INSERT INTO outbound_queue(priority, telegram_chat_id, operation, payload, created_at, "
            "log_context, delivery_state, completion_receipt) VALUES(0,1,'send_message',?,0,?,?,?)",
            (b"", b"\x01", state, b"\x01"),
        )
        queue.connection.execute(f"UPDATE outbound_queue SET {field} = ?", (bytes(8 * 1024 * 1024),))
    adapter = DurableAdapter(reconcile=True)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            scheduler = OutboundQueueScheduler(queue, adapter, executor, worker_count=1)
            tracemalloc.start()
            try:
                scheduler.dispatch_once()
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            if state == "queued":
                assert not scheduler.stopping
                assert scheduler.failure is None
                assert scheduler.quarantined_rows
                assert "Row retained" in next(iter(scheduler.quarantined_rows.values()))
            else:
                assert scheduler.stopping
                assert "Row retained" in str(scheduler.failure)
            # The 8 MiB row is never loaded.
            assert peak < 1024 * 1024
            assert queue.connection.execute("SELECT COUNT(*) FROM outbound_queue").fetchone()[0] == 1
            assert adapter.calls == [] and adapter.reconciled == []
    finally:
        queue.close()


@pytest.mark.parametrize("same_destination", [False, True], ids=["other-destination", "same-destination"])
def test_oversized_legacy_row_does_not_block_newer_runnable_rows(tmp_path, same_destination, make_queue):
    queue = make_queue(tmp_path)
    queue.MAX_REPLAY_BYTES = 1024 * 1024
    with queue.connection:
        queue.connection.execute(
            "INSERT INTO outbound_queue(priority, telegram_chat_id, operation, payload, created_at) "
            "VALUES(0,1,'send_message',?,0)",
            (bytes(8 * 1024 * 1024),),
        )
    normal_chat = 1 if same_destination else 2
    normal_id, _waiter = queue.enqueue_many(
        [QueueRequest("send_message", (), {"chat_id": normal_chat, "text": "ok"})],
        lambda _name: send_message,
    )
    adapter = DurableAdapter(reconcile=True)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            scheduler = OutboundQueueScheduler(queue, adapter, executor, worker_count=1)
            scheduler.dispatch_once()
            assert scheduler.quarantined_rows
            scheduler.dispatch_once()
            assert not scheduler.stopping
            assert normal_id in scheduler.in_flight
            scheduler.in_flight[normal_id].future.result(timeout=1)
            scheduler.harvest_completed()
        assert adapter.calls == [(normal_id, normal_chat, "send_message")]
    finally:
        queue.close()


def test_quarantined_row_is_rechecked_when_replay_budget_changes(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    payload = queue.encode_payload((), {"chat_id": 1, "text": "x" * (2 * 1024 * 1024)})
    with queue.connection:
        queue.connection.execute(
            "INSERT INTO outbound_queue(priority, telegram_chat_id, operation, payload, created_at) "
            "VALUES(0,1,'send_message',?,0)",
            (payload,),
        )
    queue.MAX_REPLAY_BYTES = 1024 * 1024
    adapter = DurableAdapter(reconcile=True)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            scheduler = OutboundQueueScheduler(queue, adapter, executor, worker_count=1)
            scheduler.dispatch_once()
            assert scheduler.quarantined_rows
            assert not scheduler.in_flight

            queue.MAX_REPLAY_BYTES = 4 * 1024 * 1024
            scheduler.dispatch_once()
            assert scheduler.quarantined_rows == {}
            assert len(scheduler.in_flight) == 1
            submitted = next(iter(scheduler.in_flight.values()))
            submitted.future.result(timeout=1)
            scheduler.harvest_completed()
        assert adapter.calls and adapter.calls[0][1:] == (1, "send_message")
    finally:
        queue.close()


def test_worker_count_does_not_override_replay_byte_budget(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    queue.MAX_REPLAY_BYTES = 1024
    with queue.connection:
        for chat_id in range(1, 4):
            payload = queue.encode_payload((), {"chat_id": chat_id, "text": "x" * 700})
            queue.connection.execute(
                "INSERT INTO outbound_queue(priority, telegram_chat_id, operation, payload, created_at) "
                "VALUES(0,?,'send_message',?,0)", (chat_id, payload),
            )
    executor = Mock()
    executor.submit.side_effect = lambda *args: Future()
    adapter = DurableAdapter(reconcile=True)
    scheduler = OutboundQueueScheduler(queue, adapter, executor, worker_count=8)
    try:
        scheduler.dispatch_once()
        assert len(scheduler.in_flight) == 1
        first = next(iter(scheduler.in_flight.values()))
        first.future.set_result(first.row.id)
        scheduler.harvest_completed()
        scheduler.dispatch_once()
        assert len(scheduler.in_flight) == 1
        assert next(iter(scheduler.in_flight.values())).row.id != first.row.id
    finally:
        queue.close()


@pytest.mark.parametrize("delay", [None, 60.0])
def test_worker_waits_for_events_or_deadline_without_scanning_four_times_per_second(delay):
    manager = object.__new__(TelegramBotManager)
    manager.logger = Mock()
    manager._send_worker_stop = threading.Event()
    manager._finalize_outbound_resources = Mock()
    wake = threading.Event()
    observed = []
    scheduler = SimpleNamespace(
        stopping=False, failure=None, wake_event=wake,
        next_deadline=None if delay is None else time.monotonic() + delay,
        harvest_completed=Mock(), dispatch_once=Mock(side_effect=wake.set),
        stop_and_drain=Mock(), STALL_RESCAN_SECONDS=30.0,
    )
    manager._outbound_scheduler = scheduler

    def wait(timeout):
        observed.append(timeout)
        assert wake.is_set()  # A wake during dispatch must survive until wait.
        manager._send_worker_stop.set()

    with patch.object(wake, "wait", side_effect=wait):
        manager._queued_send_worker()
    assert len(observed) == 1
    if delay is None:
        assert observed[0] == 30.0
    else:
        assert observed[0] > 59.0



def _queue_subprocess(script: str, *arguments: object) -> dict:
    environment = dict(os.environ)
    project_root = str(Path(__file__).resolve().parents[2])
    environment["PYTHONPATH"] = project_root + os.pathsep + environment.get("PYTHONPATH", "")
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script), *(str(argument) for argument in arguments)],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
    )
    return json.loads(result.stdout)


def _outbound_import_rss() -> int:
    return _queue_subprocess(
        """
        import json, resource
        from efb_telegram_master.outbound import OutboundQueue
        print(json.dumps({"rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}))
        """
    )["rss_kib"]


# SQLite only: child processes measure memory on the SQLite file (sqlite3, zeroblob, SQLite blob reads).
def test_startup_cleanup_does_not_materialize_a_nonmatching_128_mib_payload(tmp_path):
    size = 128 * 1024 * 1024
    baseline_rss = _outbound_import_rss()
    _queue_subprocess(
        """
        import sqlite3, sys
        from pathlib import Path
        from efb_telegram_master.outbound import OutboundQueue
        root = sys.argv[1]
        queue = OutboundQueue(root)
        queue.close()
        connection = sqlite3.connect(str(Path(root) / OutboundQueue.filename))
        connection.execute(
            "INSERT INTO outbound_queue(priority, telegram_chat_id, operation, payload, created_at) "
            "VALUES(0, 1, 'send_message', zeroblob(?), 0)", (int(sys.argv[2]),)
        )
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.close()
        print("{}")
        """,
        tmp_path,
        size,
    )
    report = _queue_subprocess(
        """
        import json, resource, sys
        from efb_telegram_master.outbound import OutboundQueue
        queue = OutboundQueue(sys.argv[1])
        print(json.dumps({"rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}))
        queue.close()
        """,
        tmp_path,
    )
    assert report["rss_kib"] - baseline_rss < 32 * 1024, {"baseline_rss": baseline_rss, **report}


# SQLite only: child processes measure memory on the SQLite file (sqlite3, zeroblob, SQLite blob reads).
def test_startup_cleanup_retains_sidecars_for_oversized_matching_v2_payload(tmp_path):
    size = 128 * 1024 * 1024
    baseline_rss = _outbound_import_rss()
    _queue_subprocess(
        """
        import pickle, sqlite3, sys
        from pathlib import Path
        from efb_telegram_master.outbound import OutboundQueue, _StoredMediaSnapshot
        root = Path(sys.argv[1])
        queue = OutboundQueue(root)
        (queue.media_dir / "media-live.bin").write_bytes(b"live")
        (queue.media_dir / "media-orphan.bin").write_bytes(b"orphan")
        payload = b"\\x02" + pickle.dumps(((), {
            "media": _StoredMediaSnapshot("media-live.bin", None),
            "opaque": b"x" * int(sys.argv[2]),
        }), protocol=5)
        with queue.connection:
            queue.connection.execute(
                "INSERT INTO outbound_queue(priority,telegram_chat_id,operation,payload,created_at) "
                "VALUES(0,1,'send_document',?,0)", (payload,),
            )
        queue.close()
        print("{}")
        """,
        tmp_path, size,
    )
    report = _queue_subprocess(
        """
        import json, resource, sys
        from efb_telegram_master.outbound import OutboundQueue
        queue = OutboundQueue(sys.argv[1])
        print(json.dumps({
            "rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            "sidecars": sorted(path.name for path in queue.media_dir.iterdir()),
        }))
        queue.close()
        """,
        tmp_path,
    )
    assert report["sidecars"] == ["media-live.bin", "media-orphan.bin"]
    assert report["rss_kib"] - baseline_rss < 32 * 1024, {"baseline_rss": baseline_rss, **report}
