"""Regression checks for query plans, bounded BLOB reads and durable backoff."""

import datetime
import pickle
import sqlite3
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace

import pytest

from efb_telegram_master import db as db_module
from efb_telegram_master.db import DatabaseManager, MsgLog, MsgLogMember, database
from efb_telegram_master.outbound import (
    OutboundQueue, OutboundQueueScheduler, QueueRequest,
)
from tests.unit.test_database_safety import manager_factory, remove_source_columns  # noqa: F401
from tests.unit.test_outbound import DurableAdapter, enqueue


@pytest.fixture
def manager(tmp_path, monkeypatch):
    previous = database.obj
    monkeypatch.setattr(db_module.utils, "get_data_path", lambda _: tmp_path)
    instance = DatabaseManager(SimpleNamespace(channel_id="test.performance", config={}))
    yield instance
    instance.stop_worker()
    database.initialize(previous)


def test_lookup_indexes_cover_real_queries_and_survive_restart(manager, tmp_path):
    db = manager._managed_database
    with db.connection_context():
        for index in range(50):
            MsgLog.create(
                master_msg_id=f"master.{index}", slave_message_id=f"source.{index}",
                text="text", slave_origin_uid="slave.chat", msg_type="Text", sent_to="test",
            )
        queries = (
            MsgLog.select().where((MsgLog.slave_origin_uid == "slave.chat") & (MsgLog.slave_message_id == "source.49")).order_by(MsgLog.time.desc(nulls="LAST")).limit(1),
            MsgLog.select().where(MsgLog.slave_origin_uid == "slave.chat").order_by(MsgLog.time.desc(nulls="LAST")).limit(1),
            MsgLog.select().where((MsgLog.master_msg_id == "master.49") | (MsgLog.master_msg_id_alt == "master.49")).limit(1),
        )
        for query in queries:
            sql, args = query.sql()
            plan = " ".join(row[3] for row in db.execute_sql("EXPLAIN QUERY PLAN " + sql, args))
            assert "SEARCH" in plan
            assert "SCAN t1" not in plan
            assert "TEMP B-TREE" not in plan
    manager.stop_worker()
    again = DatabaseManager(SimpleNamespace(channel_id="test.performance", config={}))
    try:
        assert again.get_msg_log(master_msg_id="master.49") is not None
        assert again.get_msg_log(slave_msg_id="source.49", slave_origin_uid="slave.chat") is not None
        assert again._managed_database.is_closed()
    finally:
        again.stop_worker()


def _source_lookup_manager(request, tmp_path, backend):
    create_manager = request.getfixturevalue("manager_factory")
    config = request.getfixturevalue("postgres_config") if backend == "postgresql" else None
    manager = create_manager(tmp_path, config)
    with manager._managed_database.connection_context():
        def log(master_msg_id, source_id, origin="slave.chat", time=None):
            MsgLog.create(master_msg_id=master_msg_id, slave_message_id=source_id, slave_origin_uid=origin,
                          text="text", msg_type="Text", sent_to="test", time=time)

        def member(master_msg_id, source_id, origin="slave.chat"):
            MsgLogMember.create(master_msg_id=master_msg_id, slave_origin_uid=origin, slave_message_id=source_id)

        day = datetime.datetime(2024, 5, 1)
        # Direct only, mapped only, both, and several logs for one source with a log that has no time.
        log("-100.1", "direct")
        log("-100.2", "other")
        member("-100.2", "mapped")
        log("-100.3", "both")
        member("-100.3", "both")
        log("-100.4", "several", time=day)
        log("-100.5", "several", time=day + datetime.timedelta(hours=2))
        log("-100.6", "several", time=None)
        log("-100.7", "elsewhere")
        member("-100.7", "several", origin="other.chat")
        log("-100.8", "other", time=day + datetime.timedelta(hours=1))
        member("-100.8", "several")
    return manager


@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
def test_source_lookups_find_logs_through_both_sources_once(request, tmp_path, backend):
    manager = _source_lookup_manager(request, tmp_path, backend)
    expected = {
        "direct": ["-100.1"], "mapped": ["-100.2"], "both": ["-100.3"], "missing": [],
        "several": ["-100.5", "-100.8", "-100.4", "-100.6"],
    }
    for source_id, ids in expected.items():
        assert [row.master_msg_id for row in manager.get_source_message_logs("slave.chat", source_id)] == ids
    assert [row.master_msg_id for row in manager.get_source_message_logs("other.chat", "several")] == ["-100.7"]
    resolved = {source_id: manager.resolve_source_member("slave.chat", source_id, "-100") for source_id in expected}
    assert {source_id: pair and pair[0].master_msg_id for source_id, pair in resolved.items()} == {
        "direct": "-100.1", "mapped": "-100.2", "both": "-100.3", "missing": None, "several": "-100.5"}


@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
def test_source_lookups_search_indexes_instead_of_scanning_message_logs(request, tmp_path, backend):
    manager = _source_lookup_manager(request, tmp_path, backend)
    db = manager._managed_database
    statements = []
    real_execute = db.execute_sql

    def record(sql, params=None, *args, **kwargs):
        statements.append((sql, params))
        return real_execute(sql, params, *args, **kwargs)

    with db.connection_context():
        if backend == "postgresql":
            real_execute("SET enable_seqscan = off")  # Tables this small would otherwise be scanned legitimately.
        db.execute_sql = record
        try:
            manager.get_source_message_logs("slave.chat", "several")
            manager.resolve_source_member("slave.chat", "several", "-100")
        finally:
            del db.execute_sql
        assert len(statements) == 2
        for sql, params in statements:
            if backend == "postgresql":
                plan = "\n".join(row[0] for row in real_execute("EXPLAIN " + sql, params))
                assert "Seq Scan on msglog" not in plan, plan
            else:
                plan = "\n".join(row[3] for row in real_execute("EXPLAIN QUERY PLAN " + sql, params))
                assert "SCAN" not in plan, plan


def test_quote_lookup_is_an_index_search(manager):
    db = manager._managed_database
    statements = []
    with db.connection_context():
        for index in range(50):
            MsgLog.create(
                master_msg_id=f"-100.{index}", slave_message_id=f"source.{index}",
                text="text", slave_origin_uid="slave.chat", msg_type="Text", sent_to="test",
            )
        db.connection().set_trace_callback(statements.append)
        manager.find_quote_sources("slave.chat", -100, "text", datetime.datetime.now() - datetime.timedelta(hours=48))
        db.connection().set_trace_callback(None)
        selects = [sql for sql in statements if sql.startswith("SELECT")]
        assert len(selects) == 1
        plan = " ".join(row[3] for row in db.execute_sql("EXPLAIN QUERY PLAN " + selects[0]))
    assert "SEARCH" in plan
    assert "SCAN t1" not in plan
    assert "TEMP B-TREE" not in plan


def test_partially_upgraded_schema_adds_only_missing_columns(tmp_path, monkeypatch):
    previous = database.obj
    monkeypatch.setattr(db_module.utils, "get_data_path", lambda _: tmp_path)
    initial = DatabaseManager(SimpleNamespace(channel_id="test.schema", config={}))
    initial.stop_worker()
    with closing(sqlite3.connect(tmp_path / "tgdata.db")) as source:
        source.execute("DROP INDEX msglog_master_alt")
        source.execute("DROP INDEX history_generation_id")
        source.execute("DROP INDEX history_target_generation_position")
        source.execute("DROP TABLE historymigrationtarget")
        source.execute(
            "INSERT INTO historymigrationentry "
            "(id, slave_chat_id, target_chat_id, source_master_msg_id, position, created_at) "
            "VALUES (74, 'slave.chat', '-1001', 'source.1', 0, '2026-01-01')"
        )
        source.commit()
    remove_source_columns(tmp_path, "msglog", ("master_msg_id_alt", "pickle"))
    remove_source_columns(tmp_path, "slavechatinfo", ("pickle",))
    remove_source_columns(tmp_path, "historymigrationentry", ("generation",))
    upgraded = DatabaseManager(SimpleNamespace(channel_id="test.schema", config={}))
    try:
        with upgraded._managed_database.connection_context():
            columns = {column.name for column in upgraded._managed_database.get_columns("msglog")}
            assert {"master_msg_id_alt", "pickle", "sender_bot_id"} <= columns
            assert "msglog_master_alt" in {index.name for index in upgraded._managed_database.get_indexes("msglog")}
            history_indexes = {index.name for index in upgraded._managed_database.get_indexes("historymigrationentry")}
            assert {"history_generation_id", "history_target_generation_position"} <= history_indexes
        # An entry staged before generations existed belongs to no published copy.
        assert upgraded.get_next_history_migration_target() is None
        assert upgraded.get_history_migration_entries("slave.chat", -1001) == []
    finally:
        upgraded.stop_worker()
        database.initialize(previous)


def fill_queue(queue, count, destinations=10, payload_size=65536, state="queued"):
    with queue.connection:
        queue.connection.executemany(
            "INSERT INTO outbound_queue(priority,telegram_chat_id,operation,payload,created_at,"
            "log_context,delivery_state,completion_receipt) VALUES(?,?,?,?,?,?,?,?)",
            [((index // destinations) % 2, index % destinations, "send_message", b"x" * payload_size,
              1000.0, b"context", state, b"receipt" if state == "sent_pending" else None)
             for index in range(count)],
        )


def test_queue_loads_one_blob_per_destination_and_keeps_priority_fifo(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    fill_queue(queue, 1000)
    tracemalloc.start()
    try:
        heads = queue.heads()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    # Old implementation allocated ~64 MB even though only ten rows survived.
    assert peak < 2 * 1024 * 1024
    assert [row.id for row in heads] == list(range(11, 21))
    assert all(row.priority == 1 and len(row.payload) == 65536 for row in heads)
    queue.delete(11)
    assert queue.heads()[0].id == 31
    queue.close()


def test_sent_pending_never_fetches_upload_blobs_and_is_bounded(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    fill_queue(queue, 1000, state="sent_pending")
    tracemalloc.start()
    try:
        rows = queue.sent_pending(due_before=1000, limit=32)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert len(rows) == 32
    assert all(row.payload == b"" and row.log_context == b"context" for row in rows)
    assert peak < 1024 * 1024
    queue.close()


def test_failed_reconciliation_is_fair_bounded_and_not_retried_on_each_wake(tmp_path, monkeypatch, make_queue):
    now = [1000.0]
    monkeypatch.setattr("efb_telegram_master.outbound.time.time", lambda: now[0])
    monkeypatch.setattr("efb_telegram_master.outbound.time.monotonic", lambda: now[0])
    queue = make_queue(tmp_path)
    fill_queue(queue, 70, payload_size=10, state="sent_pending")
    adapter = DurableAdapter(reconcile=False)
    with ThreadPoolExecutor(max_workers=1) as executor:
        scheduler = OutboundQueueScheduler(queue, adapter, executor, worker_count=1)
        scheduler.dispatch_once()
        assert len(adapter.reconciled) == 32
        for _ in range(20):
            scheduler.dispatch_once()
        assert len(adapter.reconciled) == 32  # New wakes cannot bypass recovery pacing.
        now[0] += 0.25
        scheduler.dispatch_once()
        assert len(adapter.reconciled) == 64
        now[0] += 0.25
        scheduler.dispatch_once()
        assert len(adapter.reconciled) == 70
        assert len(set(adapter.reconciled)) == 70
        for _ in range(20):
            scheduler.dispatch_once()
        assert len(adapter.reconciled) == 70
        assert adapter.calls == []  # Already sent rows must never go to Telegram again.
        adapter.reconcile = True
        now[0] = 1001.0
        for _ in range(3):
            scheduler.dispatch_once()
            now[0] += 0.25
        assert queue.sent_pending() == []
    queue.close()


def test_reconciliation_delay_doubles_caps_and_survives_restart(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    fill_queue(queue, 1, payload_size=10, state="sent_pending")
    now = 1000.0
    for delay in (1, 2, 4, 8, 16, 32, 60, 60):
        queue.defer_reconciliation([1], now)
        assert queue.sent_pending(due_before=now + delay - 0.01) == []
        assert [row.id for row in queue.sent_pending(due_before=now + delay)] == [1]
        queue.close()
        queue = make_queue(tmp_path)
        assert queue.sent_pending(due_before=now + delay - 0.01) == []
        now += delay
    queue.close()


def test_single_completion_does_not_rescan_other_receipts(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    fill_queue(queue, 70, payload_size=10, state="sent_pending")
    adapter = DurableAdapter(reconcile=True)
    with ThreadPoolExecutor(max_workers=1) as executor:
        scheduler = OutboundQueueScheduler(queue, adapter, executor, worker_count=1)
        assert scheduler.reconcile_sent_pending(row_id=70) == {70}
        assert adapter.reconciled == [70]
        assert len(queue.sent_pending()) == 69
    queue.close()


def test_backoff_persistence_failure_stops_scheduler_without_losing_receipt(tmp_path, monkeypatch, make_queue):
    queue = make_queue(tmp_path)
    fill_queue(queue, 1, payload_size=10, state="sent_pending")
    adapter = DurableAdapter(reconcile=False)

    def fail(*args):
        raise sqlite3.OperationalError("injected retry persistence failure")

    monkeypatch.setattr(queue, "defer_reconciliation", fail)
    with ThreadPoolExecutor(max_workers=1) as executor:
        scheduler = OutboundQueueScheduler(queue, adapter, executor, worker_count=1)
        scheduler.dispatch_once()
        assert scheduler.stopping
        assert [row.id for row in queue.sent_pending()] == [1]
        assert adapter.calls == []
    queue.close()


def test_scheduler_does_not_load_blobs_for_waiting_destinations(tmp_path, monkeypatch, make_queue):
    from efb_telegram_master.outbound import SenderSelectionResult

    queue = make_queue(tmp_path)
    fill_queue(queue, 100, destinations=10)
    adapter = DurableAdapter(reconcile=True)
    loads = []
    original = queue.load_queued

    def load(row_id):
        loads.append(row_id)
        return original(row_id)

    monkeypatch.setattr(queue, "load_queued", load)
    with ThreadPoolExecutor(max_workers=1) as executor:
        scheduler = OutboundQueueScheduler(queue, adapter, executor, worker_count=1)
        scheduler.in_flight_destinations.update((chat, None) for chat in range(10))
        scheduler.dispatch_once()
        assert loads == []
        scheduler.in_flight_destinations.clear()
        with monkeypatch.context() as unavailable:
            unavailable.setattr(adapter, "select_sender", lambda row, now: SenderSelectionResult(retry_at=now + 60))
            scheduler.dispatch_once()
            assert loads == []
        with monkeypatch.context() as full_bucket:
            full_bucket.setattr(adapter, "acquire_sender_limits", lambda selection, chat_id: False)
            for _ in range(3):
                scheduler.dispatch_once()
        # A full bucket must not cost a payload read: the row is deferred before
        # the blob is touched, and nothing is submitted.
        assert scheduler.in_flight == {}
        assert scheduler.slots.free == 1
        assert len(queue.heads(include_payload=False)) == 10
        assert adapter.calls == []
        # The only worker slot belongs to a call in flight: no other head is read.
        adapter.block = True
        sent, _waiter = enqueue(queue, QueueRequest("send_message", (), {"chat_id": 99, "text": "busy"}))
        loads.clear()
        scheduler.dispatch_once()
        assert list(scheduler.in_flight) == [sent] and loads == [sent]
        scheduler.dispatch_once()
        assert loads == [sent]
        adapter.release.set()
        scheduler.stop_and_drain(timeout=2)
    queue.close()


def test_history_preparation_and_restart_do_not_materialize_the_backlog(manager):
    import logging
    import threading
    from concurrent.futures import Future
    from efb_telegram_master.chat_binding import ChatBindingManager

    count = 512
    db = manager._managed_database
    with db.connection_context(), db.atomic():
        db.connection().executemany(
            "INSERT INTO msglog(master_msg_id,slave_message_id,text,slave_origin_uid,msg_type,sent_to,media_type,time) "
            "VALUES(?,?,?,?,?,?,?,?)",
            ((f"123.{i:05d}", str(i), "x" * 32768, "history", "Image", "test", "Photo",
              None if i % 3 == 0 else "2020-01-01 00:00:00") for i in range(count)),
        )
    binding = object.__new__(ChatBindingManager)
    binding.db = manager
    binding.logger = logging.getLogger("tests.history-memory")
    binding._history_ownership_swept = False
    binding._history_migration_locks_lock = threading.Lock()
    binding._history_migration_locks = {}
    tracemalloc.start()
    try:
        assert binding._queue_history_migration_entries("history", 123) == count
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 8 * 1024 * 1024
    with db.connection_context(), db.atomic():
        expected = [row[0] for row in db.execute_sql(
            "SELECT source_master_msg_id FROM historymigrationentry ORDER BY position"
        )]
        assert len(set(expected)) == count
        # The resumed table also contains substantial text, independently of
        # the large source MsgLog that was paged above.
        db.execute_sql("UPDATE historymigrationentry SET formatted_text = ?", ("h" * 32768,))
    sent = []

    def enqueue(**kwargs):
        sent.extend(kwargs["history_entry_ids"])
        future = Future()
        future.set_result(None)
        return future

    binding.bot = SimpleNamespace(
        enqueue_history_operation=enqueue, history_ownership_page=lambda **kwargs: [],
        owned_history_entries=lambda keys: set(), forget_history_entries=lambda keys: None,
    )
    tracemalloc.start()
    try:
        binding._process_pending_history_migrations_for_target(123)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 8 * 1024 * 1024
    assert len(sent) == count and len(set(sent)) == count
    assert not manager.has_pending_history_migrations()


# SQLite only: asserts SQLite's index list and query plan.
def test_dispatch_head_scan_is_served_by_a_covering_index(tmp_path):
    """A pass reads every waiting row; it must not also fetch each row's table page."""
    queue = OutboundQueue(tmp_path)
    try:
        fill_queue(queue, 500)
        indexes = {row[1] for row in queue.connection.execute("PRAGMA index_list(outbound_queue)")}
        assert "outbound_queue_ready_heads" in indexes
        plan = " ".join(row[3] for row in queue.connection.execute(
            "EXPLAIN QUERY PLAN SELECT COALESCE(MIN(CASE WHEN priority = 1 THEN id END), MIN(id)), "
            "COUNT(*) FROM outbound_queue WHERE delivery_state = 'queued' AND delivery_hold IS NULL "
            "GROUP BY telegram_chat_id, COALESCE(thread_id, 0)"))
        assert "COVERING INDEX outbound_queue_ready_heads" in plan, plan
    finally:
        queue.close()


def test_message_log_row_decodes_its_pickle_once_until_it_is_replaced(monkeypatch):
    row = MsgLog(pickle=pickle.dumps({"file_bot_id": "7", "source_member": {"id": 1}}, protocol=5))
    calls = []
    real_loads = pickle.loads
    monkeypatch.setattr(db_module.pickle, "loads", lambda data: calls.append(data) or real_loads(data))

    assert (row.file_bot_id, row.source_member, row.aggregate) == ("7", {"id": 1}, None)
    assert row.file_bot_id == "7"
    assert len(calls) == 1

    row.pickle = pickle.dumps({"file_bot_id": "8"}, protocol=5)
    assert (row.file_bot_id, row.source_member) == ("8", None)
    assert len(calls) == 2
