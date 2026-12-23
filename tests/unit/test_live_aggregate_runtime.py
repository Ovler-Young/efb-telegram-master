import copy
import datetime
import html
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from telegram import Chat, Message, PhotoSize
from telegram.error import BadRequest, NetworkError, RetryAfter

from efb_telegram_master.aggregate import make_source_member, member_identity
from efb_telegram_master.bot_manager import QueuedDbLogContext, TelegramBotManager
from efb_telegram_master.custom_emoji import CustomEmojiConfig, CustomEmojiStore
from efb_telegram_master.db import DatabaseManager, MsgLog, database
from efb_telegram_master.live_aggregate import LiveTextAggregation
from efb_telegram_master.outbound import OutboundQueueScheduler, QueueRequest, SenderSelection, SenderSelectionResult
from efb_telegram_master.queued_log import decode_aggregation
from efb_telegram_master.utils import ExperimentalFlagsManager, format_message_time
from tests.unit.test_live_aggregate import source
from tests.unit.test_delivery_uncertainty import tried_once


class Transport:
    def __init__(self):
        self.calls = []
        self.messages = {}
        self.error = None

    def send_message(self, chat_id, text, **kwargs):
        self.calls.append(("send_message", chat_id, text, kwargs))
        if self.error:
            raise self.error
        message_id = len(self.messages) + 1
        return self._save(chat_id, message_id, text, kwargs.get("message_thread_id"),
                          parse_mode=kwargs.get("parse_mode"), entities=kwargs.get("entities"))

    def edit_message_text(self, text, chat_id, message_id, parse_mode=None, **kwargs):
        self.calls.append(("edit_message_text", chat_id, text, {"message_id": message_id}))
        if self.error:
            raise self.error
        return self._save(chat_id, message_id, text, self.messages[message_id].message_thread_id,
                          parse_mode=parse_mode, entities=kwargs.get("entities"))

    def edit_message_caption(self, chat_id, message_id, caption=None, parse_mode=None, **kwargs):
        self.calls.append(("edit_message_caption", chat_id, caption, {"message_id": message_id}))
        if self.error:
            raise self.error
        saved = self.messages[message_id].to_dict()
        saved["caption"] = html.unescape(re.sub(r"<[^>]+>", "", caption or "")) if parse_mode == "HTML" else caption
        saved["caption_entities"] = [entity.to_dict() for entity in kwargs.get("caption_entities", [])]
        message = Message.de_json(saved, None)
        self.messages[message_id] = message
        return message

    def send_photo(self, chat_id, photo, caption=None, **kwargs):
        self.calls.append(("send_photo", chat_id, caption, kwargs))
        message_id = len(self.messages) + 1
        message = Message(message_id, datetime.datetime.now().astimezone(), Chat(chat_id, "supergroup"),
                          caption=caption, photo=[PhotoSize("photo-file", "photo-unique", 100, 100)],
                          message_thread_id=kwargs.get("message_thread_id"),
                          is_topic_message=kwargs.get("message_thread_id") is not None)
        self.messages[message_id] = message
        return message

    def _save(self, chat_id, message_id, text, topic, parse_mode="HTML", entities=None):
        message = Message(message_id, datetime.datetime.now(datetime.timezone.utc), Chat(chat_id, "supergroup"),
                          text=html.unescape(re.sub(r"<[^>]+>", "", text)) if parse_mode == "HTML" else text,
                          entities=entities, message_thread_id=topic, is_topic_message=topic is not None)
        self.messages[message_id] = message
        return message


class Manager(TelegramBotManager):
    def select_sender(self, row, now):
        sender_id = None if row.required_sender_bot_id == "__main__" else row.required_sender_bot_id
        return SenderSelectionResult(SenderSelection(self.transport, sender_id if row.required_sender_bot_id else self.sender_id))

    def acquire_sender_limits(self, selection, chat_id):
        return True

    def record_queued_success(self, row, result, selection):
        pass


@pytest.fixture
def runtime(tmp_path, monkeypatch, make_queue):
    original_database = database.obj
    monkeypatch.setattr("efb_telegram_master.db.utils.get_data_path", lambda _: tmp_path)
    db = DatabaseManager(SimpleNamespace(channel_id="tests.aggregate.runtime", config={}))
    manager = Manager.__new__(Manager)
    manager.channel = SimpleNamespace(db=db, config={"admins": [1]},
                                      custom_emoji=CustomEmojiStore(db, CustomEmojiConfig.from_channel_config({})))
    manager.channel.flag = ExperimentalFlagsManager(manager.channel)
    manager.logger = logging.getLogger("tests.aggregate.runtime")
    manager.transport = Transport()
    manager._bot = manager.transport
    manager.sender_id = None
    manager._transfer_min_mbps = None
    manager._retry_after_report_at = {}
    manager._gif_last_choice_until = {}
    manager.bot_pool = None
    manager._bot_chat_state_lock = threading.Lock()
    manager._bot_chat_disabled_until = {}
    manager._queued_db_log_context_lock = threading.Lock()
    manager._queued_completion_callbacks = {}
    manager._outbound_queue = make_queue(tmp_path)
    executor = ThreadPoolExecutor(max_workers=1)
    manager._outbound_scheduler = OutboundQueueScheduler(manager._outbound_queue, manager, executor, 1)
    manager.live_aggregation = LiveTextAggregation(manager)
    try:
        yield manager
    finally:
        executor.shutdown(wait=True)
        manager._outbound_queue.close()
        db.stop_worker()
        database.initialize(original_database)


def append(manager, uid, at, text="body", topic=None):
    member = make_source_member(source(uid, text), received_time=datetime.datetime.fromtimestamp(at))
    key = (member["origin_uid"], -100, str(topic) if topic is not None else None)
    assert manager.live_aggregation.append(key, member)
    return key, member


def complete(manager):
    scheduler = manager._outbound_scheduler
    scheduler.dispatch_once()
    assert scheduler.in_flight, scheduler.failure
    for submitted in scheduler.in_flight.values():
        submitted.future.result(timeout=2)
    scheduler.harvest_completed()
    assert scheduler.failure is None


def test_durable_append_owner_switch_and_parsed_capacity(runtime):
    manager = runtime
    append(manager, "one", 1, "&" * 2000)
    complete(manager)
    append(manager, "two", 5, "next")
    complete(manager)
    assert [call[0] for call in manager.transport.calls] == ["send_message", "edit_message_text"]
    first = MsgLog.get()
    assert [child["source_id"] for child in first.aggregate["children"]] == ["one", "two"]
    assert "..." not in manager.transport.calls[0][2]
    assert len(manager.transport.calls[0][2]) > 4096  # HTML escaping fits parsed Telegram text.
    manager.sender_id = "700"
    append(manager, "three", 9, "new owner")
    complete(manager)
    rows = list(MsgLog.select().order_by(MsgLog.master_msg_id))
    assert [child["source_id"] for child in rows[1].aggregate["children"]] == ["three"]
    assert rows[0].sender_bot_id is None and rows[1].sender_bot_id == "700"
    # A redelivery is neither another source nor another API request.
    append(manager, "three", 9.1)
    manager._outbound_scheduler.dispatch_once()
    assert len(manager.transport.calls) == 3


def test_in_flight_arrival_receipt_failure_and_restart(runtime, monkeypatch, make_queue):
    manager = runtime
    append(manager, "one", 1)
    scheduler = manager._outbound_scheduler
    scheduler.dispatch_once()
    first = next(iter(scheduler.in_flight.values()))
    first.future.result(timeout=2)
    append(manager, "two", 1.1)
    finalizer = manager.channel.db.finalize_aggregate_message
    monkeypatch.setattr(manager.channel.db, "finalize_aggregate_message", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db unavailable")))
    scheduler.harvest_completed()
    assert manager._outbound_queue.sent_pending()
    scheduler.dispatch_once()
    assert len(manager.transport.calls) == 1
    queue_path = manager._outbound_queue.path.parent
    manager._outbound_queue.close()
    manager._outbound_queue = make_queue(queue_path)
    executor = scheduler.executor
    manager._outbound_scheduler = OutboundQueueScheduler(manager._outbound_queue, manager, executor, 1)
    manager.live_aggregation = LiveTextAggregation(manager)
    # Flag remains disabled; persisted tasks still recover and run.
    monkeypatch.setattr(manager.channel.db, "finalize_aggregate_message", finalizer)
    manager._outbound_queue.connection.execute("UPDATE outbound_queue SET reconcile_after=0")
    manager._outbound_queue.connection.commit()
    complete(manager)
    assert [call[0] for call in manager.transport.calls] == ["send_message", "edit_message_text"]
    assert [child["source_id"] for child in MsgLog.get().aggregate["children"]] == ["one", "two"]
    # Completed containers are not reopened on another restart.
    manager.live_aggregation = LiveTextAggregation(manager)
    append(manager, "three", 5)
    complete(manager)
    assert MsgLog.select().count() == 2


@pytest.mark.parametrize("interrupted", ["send", "edit"])
def test_restart_interrupting_a_combined_message_does_not_keep_its_continuation_waiting(
        runtime, make_queue, interrupted):
    manager = runtime
    append(manager, "one", 1)
    if interrupted == "edit":
        complete(manager)
        append(manager, "two", 5)
    scheduler = manager._outbound_scheduler
    scheduler.dispatch_once()
    submitted = next(iter(scheduler.in_flight.values()))
    submitted.future.result(timeout=2)  # Telegram applied it, but the answer is never read.
    queue_path = manager._outbound_queue.path.parent
    manager._outbound_queue.close()
    manager._outbound_queue = make_queue(queue_path)
    manager._outbound_scheduler = OutboundQueueScheduler(manager._outbound_queue, manager, scheduler.executor, 1)
    manager.live_aggregation = LiveTextAggregation(manager)
    append(manager, "three", 6)

    real_edit = manager.transport.edit_message_text

    def edit_already_applied(text, chat_id, message_id, **kwargs):
        manager.transport.edit_message_text = real_edit
        manager.transport.calls.append(("edit_message_text", chat_id, text, {"message_id": message_id}))
        raise BadRequest("Message is not modified: specified new message content and reply markup "
                         "are exactly the same")

    manager.transport.edit_message_text = edit_already_applied
    scheduler = manager._outbound_scheduler
    for _ in range(6):
        scheduler.dispatch_once()
        for submitted in list(scheduler.in_flight.values()):
            submitted.future.exception(timeout=2)
        scheduler.harvest_completed()
    assert scheduler.failure is None
    rows = manager._outbound_queue.connection.execute("SELECT id, delivery_hold FROM outbound_queue").fetchall()
    children = [[child["source_id"] for child in log.aggregate["children"]]
                for log in MsgLog.select() if log.aggregate]
    if interrupted == "send":
        # The interrupted send is sent once more, then the continuation joins it.
        assert rows == []
        assert [call[0] for call in manager.transport.calls] == ["send_message", "send_message", "edit_message_text"]
        assert children == [["one", "three"]]
    else:
        # The interrupted edit is sent again, "not modified" completes it, then the continuation joins.
        assert rows == []
        assert children == [["one", "two", "three"]]


def test_rolling_count_fixed_deadline_and_topic_boundary_order(runtime):
    manager = runtime
    with patch("efb_telegram_master.outbound.time.time", return_value=100):
        key, _ = append(manager, "one", 100, topic=3)
        complete(manager)
    with patch("efb_telegram_master.outbound.time.time", return_value=100.1):
        append(manager, "two", 100.1, topic=3)
        complete(manager)
    with patch("efb_telegram_master.outbound.time.time", return_value=100.15):
        # Another topic does not close this topic's confirmed container.
        with manager.live_aggregation.independent((key[0], -100, "4")):
            request = manager.live_aggregation.bind_independent_requests([QueueRequest("send_message", (), {"chat_id": -100, "text": "other topic"})])
            identifier, _ = manager._outbound_queue.enqueue_many(request, manager._queue_operation)
            manager.live_aggregation.note_independent_enqueued(identifier)
        complete(manager)
    with patch("efb_telegram_master.outbound.time.time", return_value=100.2):
        append(manager, "three", 100.2, topic=3)
        append(manager, "four", 100.5, topic=3)
        manager._outbound_scheduler.dispatch_once()
        assert not manager._outbound_scheduler.in_flight
        pending = manager._outbound_queue.aggregation_rows()[0]
        assert decode_aggregation(pending.log_context)["due"] == 103.2
        # This topic's boundary waits for the delayed batch, even at blocking priority.
        with manager.live_aggregation.independent(key):
            request = manager.live_aggregation.bind_independent_requests([QueueRequest("send_message", (), {"chat_id": -100, "text": "media", "_send_mode": "blocking"})])
            identifier, _ = manager._outbound_queue.enqueue_many(request, manager._queue_operation)
            manager.live_aggregation.note_independent_enqueued(identifier)
        append(manager, "five", 100.6, topic=3)
        manager._outbound_scheduler.dispatch_once()
        assert not manager._outbound_scheduler.in_flight
    with patch("efb_telegram_master.outbound.time.time", return_value=103.2):
        complete(manager)
        assert manager.transport.calls[-1][0] == "edit_message_text"
        complete(manager)
        assert manager.transport.calls[-1][2] == "media"
    with patch("efb_telegram_master.outbound.time.time", return_value=103.6):
        complete(manager)
    assert [child["source_id"] for child in MsgLog.get_by_id("-100.1").aggregate["children"]] == ["one", "two", "three", "four"]
    assert manager.transport.calls[-1][0] == "send_message"
    assert MsgLog.get_by_id("-100.4").aggregate["children"][0]["source_id"] == "five"


def test_uncertain_attempt_blocks_successor(runtime):
    manager = runtime
    append(manager, "one", 1)
    tried_once(manager._outbound_queue)
    manager.transport.error = NetworkError("response lost")
    manager._outbound_scheduler.dispatch_once()
    submitted = next(iter(manager._outbound_scheduler.in_flight.values()))
    with pytest.raises(NetworkError):
        submitted.future.result(timeout=2)
    append(manager, "two", 1.1)
    manager._outbound_scheduler.harvest_completed()
    manager.sender_id = "700"
    manager._outbound_scheduler.dispatch_once()
    assert len(manager.transport.calls) == 1
    frozen = manager._outbound_queue.aggregation_rows()[0]
    assert frozen.required_sender_bot_id == "__main__"
    assert [member["source_id"] for member in decode_aggregation(frozen.log_context)["aggregate"]["children"]] == ["one"]


def test_fixed_owner_update_and_unchanged_render_metadata(runtime):
    manager = runtime
    key, member = append(manager, "one", 1)
    complete(manager)
    manager.sender_id = "700"
    revised = copy.deepcopy(member)
    revised["source_revision"] = 2
    manager.live_aggregation.queue_container_update("-100.1", [revised], key=key)
    manager.transport.error = BadRequest("Message is not modified")
    complete(manager)
    assert MsgLog.get().aggregate["children"][0]["source_revision"] == 2
    assert MsgLog.get().aggregate["revision"] == 2
    assert MsgLog.get().sender_bot_id is None


def test_known_rejection_releases_unclaimed_batch_for_next_available(runtime):
    manager = runtime
    append(manager, "one", 1)
    manager.transport.error = RetryAfter(0)
    manager._outbound_scheduler.dispatch_once()
    submitted = next(iter(manager._outbound_scheduler.in_flight.values()))
    with pytest.raises(RetryAfter):
        submitted.future.result(timeout=2)
    manager._outbound_scheduler.harvest_completed()
    row = manager._outbound_queue.aggregation_rows()[0]
    assert decode_aggregation(row.log_context)["kind"] == "logical"
    manager.sender_id = "700"
    manager.transport.error = None
    complete(manager)
    assert MsgLog.get().sender_bot_id == "700"
    assert MsgLog.get().aggregate["children"][0]["source_id"] == "one"


def test_ordinary_ingestion_snapshots_before_formatting_and_preserves_prefix(runtime):
    from efb_telegram_master.slave_message import SlaveMessageProcessor
    from unittest.mock import Mock
    manager = runtime
    manager.channel.config["flags"] = {"text_aggregation": True, "timezone": "UTC"}
    manager.channel.flag = ExperimentalFlagsManager(manager.channel)
    manager.live_aggregation = LiveTextAggregation(manager)
    processor = SlaveMessageProcessor.__new__(SlaveMessageProcessor)
    processor.bot = manager
    processor.flag = manager.channel.flag
    processor.db = manager.channel.db
    processor.chat_manager = SimpleNamespace(update_chat_obj=lambda chat: chat, get_or_enrol_member=lambda chat, author: author)
    processor.logger = manager.logger
    processor._pending_slave_messages = set()
    processor._pending_slave_messages_lock = threading.Lock()
    processor.get_slave_msg_dest = lambda msg: ("Source Group Alice:", (-100, 7))
    processor.is_silent = lambda msg: False
    processor.dispatch_message = Mock()
    msg = source("ingested", "literal <body>")
    msg.chat.members.append(msg.author)
    processor.send_message(msg)
    complete(manager)
    assert msg.text == "literal <body>"
    row = MsgLog.get()
    assert row.master_message_thread_id == "7"
    timestamp = format_message_time(row.aggregate["children"][0]["received_time"], manager.channel.flag.timezone)
    assert row.text == f"Source Group Alice: {timestamp}\nliteral <body>"
    assert row.aggregate["children"][0]["author_name"] == "Alice"
    assert not processor._pending_slave_messages
    processor.dispatch_message.assert_not_called()


def test_pending_capacity_boundary_and_idle_close_preserve_members(runtime):
    manager = runtime
    manager.channel.flag.config["text_aggregation_max_members"] = 1
    manager.channel.flag.config["text_aggregation_idle_seconds"] = 10
    append(manager, "one", 1)
    append(manager, "two", 2)
    complete(manager)
    complete(manager)
    manager.channel.flag.config["text_aggregation_max_members"] = 200
    append(manager, "three", 20)
    complete(manager)
    assert [call[0] for call in manager.transport.calls] == ["send_message"] * 3
    assert [row.aggregate["children"][0]["source_id"] for row in MsgLog.select().order_by(MsgLog.master_msg_id)] == ["one", "two", "three"]


def observe_incoming(manager, *, topic=None, author_id=50, edited=False):
    from telegram import Update, User
    from efb_telegram_master import TelegramChannel
    manager.me = SimpleNamespace(id=700)
    manager.bot_pool = SimpleNamespace(bots=[SimpleNamespace(bot_id=701)])
    message = Message(900, datetime.datetime.now(datetime.timezone.utc), Chat(-100, "supergroup"),
                      from_user=User(author_id, "User", author_id in {700, 701}),
                      text="/help", message_thread_id=topic, is_topic_message=topic is not None)
    update = Update(99, edited_message=message) if edited else Update(99, message=message)
    TelegramChannel.observe_aggregation_boundary(SimpleNamespace(bot_manager=manager), update, None)


def test_incoming_command_closes_all_origins_and_durable_pending_appends(runtime):
    manager = runtime
    append(manager, "first", 1, topic=3)
    complete(manager)
    second = make_source_member(source("second"), received_time=datetime.datetime.fromtimestamp(5))
    second["origin_uid"] = "tests.source other-group"
    second_key = (second["origin_uid"], -100, "3")
    manager.live_aggregation.append(second_key, second)
    complete(manager)
    append(manager, "other-topic", 9, topic=4)
    complete(manager)
    append(manager, "waiting-first", 13, topic=3)
    pending = copy.deepcopy(second)
    pending.update(source_id="waiting-second", received_time=datetime.datetime.fromtimestamp(17))
    manager.live_aggregation.append(second_key, pending)
    observe_incoming(manager, topic=3)
    # Recovery must not restore either pending row's former edit target.
    manager.live_aggregation = LiveTextAggregation(manager)
    append(manager, "after-boundary", 21, topic=3)
    append(manager, "other-topic-next", 25, topic=4)
    while manager._outbound_queue.aggregation_rows():
        complete(manager)
    calls = manager.transport.calls
    assert [call[0] for call in calls[:3]] == ["send_message"] * 3
    assert all(call[0] == "send_message" for call in calls[3:])
    rows = list(MsgLog.select())
    assert [child["source_id"] for child in manager.channel.db.get_msg_log(master_msg_id="-100.1").aggregate["children"]] == ["first"]
    assert [child["source_id"] for child in manager.channel.db.get_msg_log(master_msg_id="-100.2").aggregate["children"]] == ["second"]
    assert sum(len(row.aggregate["children"]) for row in rows) == 7


def test_incoming_boundary_ignores_edits_own_bots_and_other_topics(runtime):
    manager = runtime
    append(manager, "first", 1, topic=3)
    complete(manager)
    observe_incoming(manager, topic=3, edited=True)
    from telegram import CallbackQuery, Update, User
    from efb_telegram_master import TelegramChannel
    callback = Update(100, callback_query=CallbackQuery("selection", User(50, "User", False), "chat", data="1"))
    TelegramChannel.observe_aggregation_boundary(SimpleNamespace(bot_manager=manager), callback, None)
    observe_incoming(manager, topic=3, author_id=701)
    observe_incoming(manager, topic=4)
    append(manager, "second", 5, topic=3)
    complete(manager)
    assert [call[0] for call in manager.transport.calls] == ["send_message", "edit_message_text"]
    # A new incoming message in the same topic closes it regardless of text kind.
    observe_incoming(manager, topic=3)
    append(manager, "third", 9, topic=3)
    complete(manager)
    assert manager.transport.calls[-1][0] == "send_message"


def test_incoming_boundary_while_first_send_in_flight_cannot_reopen(runtime):
    manager = runtime
    append(manager, "first", 1)
    scheduler = manager._outbound_scheduler
    scheduler.dispatch_once()
    for submitted in scheduler.in_flight.values():
        submitted.future.result(timeout=2)
    append(manager, "second", 5)
    observe_incoming(manager)
    scheduler.harvest_completed()
    manager.live_aggregation = LiveTextAggregation(manager)
    complete(manager)
    append(manager, "third", 9)
    complete(manager)
    assert [call[0] for call in manager.transport.calls] == ["send_message"] * 3


@pytest.mark.parametrize("branch", ["sender_unavailable", "external_media_missing"])
def test_row_discarded_at_dispatch_finishes_its_source_delivery(runtime, tmp_path, branch):
    manager = runtime
    queue, scheduler = manager._outbound_queue, manager._outbound_scheduler
    finished = []
    on_complete = lambda: finished.append(True)
    if branch == "sender_unavailable":
        request = QueueRequest("send_message", (), {"chat_id": -100, "text": "plain", "_send_mode": "eventual"})
        manager.select_sender = lambda row, now: SenderSelectionResult(terminal_error_class="BotRemoved")
    else:
        media = tmp_path / "temporary.bin"
        media.write_bytes(b"temporary media")
        manager.transport.send_document = lambda chat_id, document, **kwargs: None
        request = QueueRequest("send_document", (-100, media.as_uri()), {}, cleanup_files=(str(media),))
    row_id, waiter = manager._enqueue_requests(
        [request], db_log_context=QueuedDbLogContext(source("plain", "body"), None, on_complete))
    row_id = int(row_id)
    if branch == "external_media_missing":
        media.unlink()
    assert list(manager._queued_completion_callbacks) == [row_id]

    scheduler.dispatch_once()

    assert not queue.contains(row_id)
    assert waiter.done() and waiter.exception() is not None
    assert finished == [True]
    assert manager._queued_completion_callbacks == {}


def test_reopen_after_an_appended_member_was_withdrawn_edits_the_earlier_container(runtime):
    manager = runtime
    aggregation = manager.live_aggregation
    key, _ = append(manager, "one", 1)
    complete(manager)
    with aggregation.independent(key):
        media_id, _ = manager._enqueue_requests([QueueRequest("send_message", (), {"chat_id": -100, "text": "media"})])
    media_id = int(media_id)
    append(manager, "two", 2)
    assert aggregation.remove_source_member(key, (key[0], "two"))
    media = manager._outbound_queue.load_queued(media_id)
    manager._outbound_queue.delete(media_id)
    aggregation.reopen(media)
    append(manager, "three", 3)
    complete(manager)
    assert [call[0] for call in manager.transport.calls] == ["send_message", "edit_message_text"]


def test_a_low_row_is_no_predecessor_within_its_own_delivery(runtime):
    manager = runtime
    key, _ = append(manager, "one", 1)
    with manager.live_aggregation.independent(key):
        for mode in ("low", "eventual", "eventual"):
            manager._enqueue_requests(
                [QueueRequest("send_message", (), {"chat_id": -100, "text": "part", "_send_mode": mode})])
    rows = manager._outbound_queue.aggregation_rows()
    batch, _low, second, _third = (row.id for row in rows)
    assert [row.predecessor_id for row in rows] == [None, batch, batch, second]


def test_an_edit_of_a_batch_that_keeps_failing_waits_while_later_messages_go(runtime, monkeypatch):
    manager = runtime
    queue, scheduler = manager._outbound_queue, manager._outbound_scheduler
    real_time, real_monotonic, skipped = time.time, time.monotonic, [0.0]
    monkeypatch.setattr(time, "time", lambda: real_time() + skipped[0])
    monkeypatch.setattr(time, "monotonic", lambda: real_monotonic() + skipped[0])
    not_sent = NetworkError("request not sent")
    not_sent.__cause__ = httpx.ConnectError("connection refused")
    manager.transport.error = not_sent
    key, member = append(manager, "one", 1)
    batch = queue.aggregation_rows()[0].id
    scheduler.dispatch_once()
    next(iter(scheduler.in_flight.values())).future.exception(timeout=2)
    # While the batch is in flight: a media message, then the removal of its member.
    with manager.live_aggregation.independent(key):
        request = manager.live_aggregation.bind_independent_requests(
            [QueueRequest("send_message", (), {"chat_id": -100, "text": "media"})])
        media, _ = queue.enqueue_many(request, manager._queue_operation)
        manager.live_aggregation.note_independent_enqueued(media)
    assert manager.live_aggregation.remove_source_member(key, member_identity(member))
    removal = max(row.id for row in queue.aggregation_rows())
    assert decode_aggregation(queue.aggregation_context(removal))["kind"] == "member_update"
    later, _ = queue.enqueue_many(
        [QueueRequest("send_message", (), {"chat_id": -100, "text": "later"})], manager._queue_operation)
    scheduler.harvest_completed()
    for _ in range(2):
        skipped[0] += 2
        scheduler.dispatch_once()
        next(iter(scheduler.in_flight.values())).future.exception(timeout=2)
        scheduler.harvest_completed()
    assert [call[2] for call in manager.transport.calls].count("media") == 0
    manager.transport.error = None

    # The third failure is a second ago: the media and the message queued after
    # the removal go, the removal keeps waiting.
    complete(manager)
    assert manager.transport.calls[-1][2] == "media"
    scheduler.dispatch_once()  # The removal is elected and set aside.
    complete(manager)
    assert manager.transport.calls[-1][2] == "later"
    scheduler.dispatch_once()
    assert not scheduler.in_flight and scheduler.failure is None
    assert queue.contains(batch) and queue.contains(removal) and not queue.contains(later)

    # The batch is delivered late, and only then is its member removed.
    skipped[0] += 2
    complete(manager)
    assert manager.transport.calls[-1][0] == "send_message"
    complete(manager)
    assert manager.transport.calls[-1][0] == "edit_message_text"
    assert [call[0] for call in manager.transport.calls] == ["send_message"] * 6 + ["edit_message_text"]
    assert not queue.aggregation_rows()


def test_a_message_ordered_behind_a_waiting_edit_waits_too(runtime, monkeypatch, caplog):
    manager = runtime
    queue, scheduler = manager._outbound_queue, manager._outbound_scheduler
    real_time, real_monotonic, skipped = time.time, time.monotonic, [0.0]
    monkeypatch.setattr(time, "time", lambda: real_time() + skipped[0])
    monkeypatch.setattr(time, "monotonic", lambda: real_monotonic() + skipped[0])
    not_sent = NetworkError("request not sent")
    not_sent.__cause__ = httpx.ConnectError("connection refused")
    manager.transport.error = not_sent
    key, member = append(manager, "one", 1)
    batch = queue.aggregation_rows()[0].id
    scheduler.dispatch_once()
    next(iter(scheduler.in_flight.values())).future.exception(timeout=2)
    assert manager.live_aggregation.remove_source_member(key, member_identity(member))
    removal = max(row.id for row in queue.aggregation_rows())
    assert decode_aggregation(queue.aggregation_context(removal))["kind"] == "member_update"
    chained, _ = queue.enqueue_many(
        [QueueRequest("send_message", (), {"chat_id": -100, "text": "chained"}, predecessor_id=removal)],
        manager._queue_operation)
    scheduler.harvest_completed()
    for _ in range(2):
        skipped[0] += 2
        scheduler.dispatch_once()
        next(iter(scheduler.in_flight.values())).future.exception(timeout=2)
        scheduler.harvest_completed()
    manager.transport.error = None

    # Nothing else is queued: the chain ends at a send that is retried later,
    # so it is not a cycle to break and the message keeps its place.
    with caplog.at_level(logging.ERROR, logger="efb_telegram_master.outbound"):
        for _ in range(3):
            scheduler.dispatch_once()
            assert not scheduler.in_flight and scheduler.failure is None
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert "chained" not in [call[2] for call in manager.transport.calls]
    assert queue.contains(batch) and queue.contains(removal) and queue.contains(chained)

    # The batch is delivered late, then its member is removed, then the message goes.
    skipped[0] += 2
    complete(manager)
    assert manager.transport.calls[-1][0] == "send_message"
    complete(manager)
    assert manager.transport.calls[-1][0] == "edit_message_text"
    complete(manager)
    assert manager.transport.calls[-1][2] == "chained"
    assert not queue.contains(chained) and not queue.aggregation_rows()


def test_an_append_into_a_batch_that_keeps_failing_waits_while_later_messages_go(runtime, monkeypatch):
    manager = runtime
    queue, scheduler = manager._outbound_queue, manager._outbound_scheduler
    real_time, real_monotonic, skipped = time.time, time.monotonic, [0.0]
    monkeypatch.setattr(time, "time", lambda: real_time() + skipped[0])
    monkeypatch.setattr(time, "monotonic", lambda: real_monotonic() + skipped[0])
    not_sent = NetworkError("request not sent")
    not_sent.__cause__ = httpx.ConnectError("connection refused")
    manager.transport.error = not_sent
    append(manager, "one", 1, "first")
    batch = queue.aggregation_rows()[0].id
    for attempt in range(3):
        skipped[0] += 2
        scheduler.dispatch_once()
        next(iter(scheduler.in_flight.values())).future.exception(timeout=2)
        if attempt == 2:
            # A member arriving while the batch is in flight is appended into its
            # container from a row of its own.
            append(manager, "two", 2, "second")
        scheduler.harvest_completed()
    manager.transport.error = None
    appended = max(row.id for row in queue.aggregation_rows())
    assert decode_aggregation(queue.aggregation_context(appended))["inherit"]
    queue.enqueue_many(
        [QueueRequest("send_message", (), {"chat_id": -100, "text": "later"})], manager._queue_operation)

    scheduler.dispatch_once()  # The append is elected and set aside.
    complete(manager)
    assert manager.transport.calls[-1][2] == "later"
    scheduler.dispatch_once()
    assert not scheduler.in_flight and scheduler.failure is None
    assert queue.contains(batch) and queue.contains(appended)

    # The batch is delivered late, and only then is the append sent.
    skipped[0] += 60
    complete(manager)
    assert manager.transport.calls[-1][2].endswith("first")
    complete(manager)
    assert manager.transport.calls[-1][0] == "edit_message_text"
    assert manager.transport.calls[-1][2].endswith("second")
    assert not queue.aggregation_rows()
