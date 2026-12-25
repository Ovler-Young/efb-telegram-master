"""Independent lifecycle evidence for the dequeue-only outbound queue."""

from __future__ import annotations

from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from dataclasses import dataclass
import io
import httpx
from pathlib import Path
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from prometheus_client import generate_latest
from telegram import InputMediaDocument
from telegram.error import BadRequest, ChatMigrated, NetworkError, RetryAfter, TelegramError

import efb_telegram_master.outbound as outbound
from efb_telegram_master.bot_manager import (
    QueuedChatMigrationRetry,
    TelegramBotManager,
)
from efb_telegram_master.bot_pool import BotPool
from efb_telegram_master.etm_metrics import Metrics
from efb_telegram_master.auxiliary_bot import AuxiliaryBot
from efb_telegram_master.outbound import (
    InvalidQueuedPayloadError,
    OutboundQueue,
    OutboundQueueScheduler,
    QueuePersistenceError,
    QueueRequest,
    SchedulerStoppedError,
    SenderSelection,
    SenderSelectionResult,
)
from efb_telegram_master.rate_limiter import SlidingWindowRateLimiter
from tests.unit.test_live_aggregate import bare_manager


def send_message(chat_id: int, text: str) -> tuple[int, str]:
    return chat_id, text


def send_document(chat_id: int, document: object) -> tuple[int, object]:
    return chat_id, document


def send_video(chat_id: int, video: object, **kwargs) -> tuple[int, object, dict]:
    return chat_id, video, kwargs


def send_media_group(chat_id: int, media: object) -> tuple[int, object]:
    return chat_id, media


def edit_message_media(media: object, chat_id: int, message_id: int) -> tuple[object, int, int]:
    return media, chat_id, message_id


def edit_message_text(chat_id: int, message_id: int, text: str) -> tuple[int, int, str]:
    return chat_id, message_id, text


def enqueue(queue: OutboundQueue, chat_id: int, text: str = "message", **scheduling: str) -> tuple[int, Future]:
    return queue.enqueue_many(
        [QueueRequest("send_message", (), {"chat_id": chat_id, "text": text, **scheduling})],
        lambda _operation: send_message,
    )


class ControlledExecutor:
    """An executor whose submitted calls run only when the test resolves them."""

    def __init__(self, submit_error: BaseException | None = None) -> None:
        self.submit_error = submit_error
        self.submissions: list[tuple[object, tuple[object, ...], Future]] = []

    def submit(self, function, *args):
        if self.submit_error is not None:
            raise self.submit_error
        future: Future = Future()
        self.submissions.append((function, args, future))
        return future


@dataclass(frozen=True)
class CompletionDecision:
    kind: str
    retry_at: float | None = None
    retry_reason: str | None = None


class AlwaysAvailableLimiter:
    def try_acquire(self, _chat_id: int) -> bool:
        return True


def auxiliary_probe_publishing_non_membership(bot_id: int, chat_id: int) -> AuxiliaryBot:
    auxiliary = object.__new__(AuxiliaryBot)
    auxiliary.bot_id = bot_id
    auxiliary.username = "evidence-auxiliary"
    auxiliary.bot = object()
    auxiliary.disabled = False
    auxiliary.async_bot = SimpleNamespace(
        get_chat_member=lambda _chat_id, _bot_id: SimpleNamespace(status="left")
    )
    auxiliary._runtime = None
    auxiliary._membership_cache = {}
    auxiliary._membership_generation = {}
    auxiliary._membership_lock = threading.Lock()
    auxiliary._pending_probes = {chat_id}
    auxiliary._metrics = None
    auxiliary._membership_changed_callback = None
    return auxiliary


def manager_adapter() -> TelegramBotManager:
    """Build the public queue-adapter surface without starting a Telegram runtime."""
    manager = bare_manager()
    manager._bot = object()
    manager._rate_limiter = AlwaysAvailableLimiter()
    manager._bot_chat_disabled_until = {}
    manager.bot_pool = None
    return manager


def test_membership_publication_not_telegram_failure_removes_only_triggering_affinity() -> None:
    manager = manager_adapter()
    manager._outbound_scheduler = SimpleNamespace(wake_event=threading.Event())
    auxiliary = auxiliary_probe_publishing_non_membership(17, 211)
    manager.bot_pool = BotPool([auxiliary], manager)
    manager.bot_pool.record_successful_auxiliary_send("slave-a", 17)
    manager.bot_pool.record_successful_auxiliary_send("slave-b", 17)
    row = SimpleNamespace(telegram_chat_id=211, slave_id="slave-a", priority=0, log_context=None)
    selection = SenderSelection(auxiliary.bot, "17")

    manager.record_queued_failure(row, TelegramError("send failed"), selection)
    assert manager.bot_pool.preferred_sender("slave-a") is auxiliary

    auxiliary._probe_membership(211)

    assert manager._outbound_scheduler.wake_event.is_set()
    assert manager.bot_pool.preferred_sender("slave-a") is None
    assert manager.bot_pool.preferred_sender("slave-b") is auxiliary


def test_main_bot_remains_a_candidate_when_no_auxiliary_is_available() -> None:
    manager = manager_adapter()
    row = SimpleNamespace(id=1, priority=0, telegram_chat_id=223, required_sender_bot_id=None, slave_id=None)

    decision = manager.select_sender(row, now=0.0)

    assert decision.selection is not None
    assert decision.selection.sender is manager._bot
    assert decision.selection.sender_bot_id is None


def test_enqueue_commit_wakes_scheduler_and_stopped_scheduler_rejects_without_row(
    retained_queue: OutboundQueue,
) -> None:
    manager = manager_adapter()
    scheduler = OutboundQueueScheduler(retained_queue, manager, ControlledExecutor(), worker_count=1)
    manager._outbound_queue = retained_queue
    manager._outbound_scheduler = scheduler
    manager._queue_operation = lambda _operation: send_message

    row_id, waiter = manager._enqueue_requests([
        QueueRequest("send_message", (), {"chat_id": 31, "text": "wake"})
    ])

    assert scheduler.wake_event.is_set()
    assert [row.id for row in retained_queue.heads()] == [int(row_id)]
    scheduler.stopping = True
    with pytest.raises(SchedulerStoppedError):
        manager._enqueue_requests([QueueRequest("send_message", (), {"chat_id": 32, "text": "stop"})])
    assert [row.id for row in retained_queue.heads()] == [int(row_id)]
    retained_queue.fail_waiter(int(row_id), SchedulerStoppedError("test cleanup"))
    with pytest.raises(SchedulerStoppedError):
        waiter.result()


def test_enqueue_commit_finishing_under_scheduler_lock_precedes_shutdown(
    retained_queue: OutboundQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = manager_adapter()
    scheduler = OutboundQueueScheduler(retained_queue, manager, ControlledExecutor(), worker_count=1)
    manager._outbound_queue = retained_queue
    manager._outbound_scheduler = scheduler
    manager._queue_operation = lambda _operation: send_message
    committed = threading.Event()
    release_enqueue = threading.Event()
    shutdown_finished = threading.Event()
    enqueue_result: list[tuple[str, Future]] = []
    original_enqueue_many = retained_queue.enqueue_many

    def enqueue_then_hold(*args, **kwargs):
        result = original_enqueue_many(*args, **kwargs)
        committed.set()
        assert release_enqueue.wait(timeout=1.0)
        return result

    monkeypatch.setattr(retained_queue, "enqueue_many", enqueue_then_hold)

    producer = threading.Thread(
        target=lambda: enqueue_result.append(manager._enqueue_requests([
            QueueRequest("send_message", (), {"chat_id": 37, "text": "locked"})
        ])),
    )
    producer.start()
    assert committed.wait(timeout=1.0)
    assert retained_queue.heads()

    stopper = threading.Thread(
        target=lambda: (scheduler.stop_and_drain(timeout=0.0), shutdown_finished.set()),
    )
    stopper.start()
    assert not shutdown_finished.wait(timeout=0.05)
    assert not scheduler.stopping

    release_enqueue.set()
    producer.join(timeout=1.0)
    stopper.join(timeout=1.0)
    assert not producer.is_alive()
    assert not stopper.is_alive()
    assert shutdown_finished.is_set()
    row_id, waiter = enqueue_result[0]
    assert [row.id for row in retained_queue.heads()] == [int(row_id)]
    with pytest.raises(SchedulerStoppedError):
        waiter.result()


@dataclass
class RecordingAdapter:
    retry_at: float | None = None
    terminal: bool = False
    failure_decision: CompletionDecision = CompletionDecision("terminal_failure")

    def __post_init__(self) -> None:
        self.failures: list[tuple[object, BaseException]] = []
        self.successes: list[tuple[object, object]] = []
        self.executed: list[int] = []
        self.selection = SenderSelection(object(), None)

    def select_sender(self, row, now: float) -> SenderSelectionResult:
        if self.terminal:
            return SenderSelectionResult(terminal_error_class="required_sender_unavailable")
        if self.retry_at is not None and now < self.retry_at:
            return SenderSelectionResult(retry_at=self.retry_at)
        return SenderSelectionResult(selection=self.selection)

    def acquire_sender_limits(self, _selection: SenderSelection, _chat_id: int) -> bool:
        return True

    def execute_queued_call(self, row, _args, _kwargs, _selection: SenderSelection) -> int:
        self.executed.append(row.id)
        return row.id

    def record_queued_failure(
        self, row, error: BaseException, _selection: SenderSelection
    ) -> CompletionDecision:
        self.failures.append((row, error))
        return self.failure_decision

    def record_queued_success(
        self, row, result: object, _selection: SenderSelection
    ) -> CompletionDecision:
        self.successes.append((row, result))
        return CompletionDecision("success")

    def finish_discarded_delivery(self, row) -> None:
        pass

    def queued_aggregation_deadline(self, row) -> float | None:
        return None

    def materialize_queued_aggregation(self, row, _selection: SenderSelection):
        return row

    def encode_queued_completion_receipt(self, result: object, _selection: SenderSelection) -> bytes:
        return b"receipt"

    def reconcile_queued_delivery(self, row) -> bool:
        return False


@pytest.fixture
def retained_queue(tmp_path: Path, make_queue) -> OutboundQueue:
    queue = make_queue(tmp_path)
    queue.close()
    restarted = make_queue(tmp_path)
    yield restarted
    restarted.close()


def test_eventual_retry_after_retains_original_row_waiter_and_same_priority_fifo(
    retained_queue: OutboundQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A RetryAfter keeps its original durable row until a later success."""
    source = io.BufferedReader(io.BytesIO(b"retry media"))
    first_id, first_waiter = retained_queue.enqueue_many(
        [QueueRequest("send_document", (41, source), {})],
        lambda _operation: send_document,
    )
    source.close()
    second_id, second_waiter = enqueue(retained_queue, 41, "second")
    executor = ControlledExecutor()
    adapter = manager_adapter()
    scheduler = OutboundQueueScheduler(retained_queue, adapter, executor, worker_count=1)

    clock = {"now": 100.0}
    monkeypatch.setattr(outbound.time, "monotonic", lambda: clock["now"])
    first_row = next(row for row in retained_queue.heads() if row.id == first_id)
    first_snapshot = (first_row.id, first_row.priority, first_row.payload, first_row.created_at)
    second_snapshot = retained_queue.connection.execute(
        "SELECT id, priority, payload, created_at FROM outbound_queue WHERE id = ?", (second_id,)
    ).fetchone()
    scheduler.dispatch_once()
    assert [row.id for row in retained_queue.heads()] == [first_id]
    assert len(executor.submissions) == 1
    first_media = executor.submissions[0][1][1][1]
    assert first_media.input_file_content.tell() == 0
    assert first_media.input_file_content.read() == b"retry media"

    retry_after = RetryAfter(10)
    executor.submissions[0][2].set_exception(retry_after)
    assert first_media.input_file_content.closed
    scheduler.harvest_completed()
    assert scheduler.wake_event.is_set()
    assert not first_waiter.done()
    assert not first_waiter.cancelled()
    assert not second_waiter.done()
    rows_after_retry = retained_queue.connection.execute(
        "SELECT id, priority, payload, created_at FROM outbound_queue ORDER BY id"
    ).fetchall()
    assert rows_after_retry == [first_snapshot, second_snapshot]

    # The original row remains the same-priority destination head during cooldown.
    scheduler.dispatch_once()
    assert len(executor.submissions) == 1
    assert scheduler.next_deadline == 110.0
    assert [row.id for row in retained_queue.heads()] == [first_id]

    clock["now"] = 110.0
    scheduler.dispatch_once()
    assert len(executor.submissions) == 2
    assert executor.submissions[1][1][0].id == first_id
    retry_media = executor.submissions[1][1][1][1]
    assert retry_media is not first_media
    assert retry_media.input_file_content.tell() == 0
    assert retry_media.input_file_content.read() == b"retry media"
    assert [row.id for row in retained_queue.heads()] == [first_id]

    executor.submissions[1][2].set_result("sent")
    assert retry_media.input_file_content.closed
    scheduler.harvest_completed()
    assert first_waiter.result() == "sent"
    assert [row.id for row in retained_queue.heads()] == [second_id]


def test_chat_action_retry_after_keeps_public_eventual_body_queued_until_cooldown_ends(
    retained_queue: OutboundQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = manager_adapter()
    manager._bot = SimpleNamespace(
        send_chat_action=Mock(side_effect=[RetryAfter(10), True]),
        send_message=send_message,
    )
    manager._cleanup_tls = SimpleNamespace(pending_cleanup=[])
    manager._bot_chat_state_lock = threading.Lock()
    executor = ControlledExecutor()
    scheduler = OutboundQueueScheduler(retained_queue, manager, executor, worker_count=1)
    manager._outbound_queue = retained_queue
    manager._outbound_scheduler = scheduler

    clock = {"now": 100.0}
    monkeypatch.setattr(outbound.time, "monotonic", lambda: clock["now"])

    assert manager.send_chat_action(41, "typing") is False
    receipt = manager.send_message(41, "body", _send_mode="eventual", _slave_id="slave.chat")
    assert receipt.queued
    assert len(retained_queue.heads()) == 1

    scheduler.dispatch_once()
    assert executor.submissions == []
    assert scheduler.next_deadline == 110.0

    clock["now"] = 110.0
    assert manager.send_chat_action(41, "typing") is False
    assert manager._bot.send_chat_action.call_count == 1

    scheduler.dispatch_once()
    submitted = executor.submissions[0]
    submitted[2].set_result(submitted[0](*submitted[1]))
    scheduler.harvest_completed()
    assert submitted[2].result() == (41, "body")
    assert retained_queue.heads() == []


def test_video_cover_retry_reconstructs_a_fresh_offset_zero_value(
    retained_queue: OutboundQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = io.BufferedReader(io.BytesIO(b"retry cover"))
    row_id, waiter = retained_queue.enqueue_many(
        [QueueRequest("send_video", (41, b"video"), {"cover": source})],
        lambda _operation: send_video,
    )
    source.close()
    executor = ControlledExecutor()
    adapter = manager_adapter()
    scheduler = OutboundQueueScheduler(retained_queue, adapter, executor, worker_count=1)
    clock = {"now": 100.0}
    monkeypatch.setattr(outbound.time, "monotonic", lambda: clock["now"])

    scheduler.dispatch_once()
    first_cover = executor.submissions[0][1][2]["cover"]
    assert first_cover.input_file_content.tell() == 0
    assert first_cover.input_file_content.read() == b"retry cover"
    executor.submissions[0][2].set_exception(RetryAfter(10))
    scheduler.harvest_completed()

    clock["now"] = 115.0
    scheduler.dispatch_once()
    retry_cover = executor.submissions[1][1][2]["cover"]
    assert executor.submissions[1][1][0].id == row_id
    assert retry_cover is not first_cover
    assert retry_cover.input_file_content.tell() == 0
    assert retry_cover.input_file_content.read() == b"retry cover"

    executor.submissions[1][2].set_result("sent")
    scheduler.harvest_completed()
    assert waiter.result() == "sent"


def test_nested_local_media_reopen_and_retry_reconstruct_distinct_offset_zero_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_queue
) -> None:
    local_path = tmp_path / "nested-retry.bin"
    local_path.write_bytes(b"nested retry media")
    source = local_path.open("rb")
    source.seek(4)
    media = InputMediaDocument(local_path)
    queue = make_queue(tmp_path)
    row_id, _waiter = queue.enqueue_many(
        [QueueRequest("send_media_group", (41, [media]), {})],
        lambda _operation: send_media_group,
    )
    assert source.tell() == 4
    source.close()
    moved_path = tmp_path / "nested-moved.bin"
    local_path.rename(moved_path)
    moved_path.unlink()
    queue.close()

    reopened = make_queue(tmp_path)
    row = reopened.heads()[0]
    reopen_media = reopened.decode_payload(row.payload)[0][1][0].media
    assert row.id == row_id
    assert reopen_media.input_file_content.tell() == 0
    assert reopen_media.input_file_content.read() == b"nested retry media"
    executor = ControlledExecutor()
    scheduler = OutboundQueueScheduler(
        reopened, manager_adapter(), executor, worker_count=1
    )
    clock = {"now": 100.0}
    monkeypatch.setattr(outbound.time, "monotonic", lambda: clock["now"])

    scheduler.dispatch_once()
    first_media = executor.submissions[0][1][1][1][0].media
    assert first_media is not reopen_media
    assert first_media.input_file_content.tell() == 0
    assert first_media.input_file_content.read() == b"nested retry media"
    executor.submissions[0][2].set_exception(RetryAfter(10))
    scheduler.harvest_completed()

    clock["now"] = 115.0
    scheduler.dispatch_once()
    retry_media = executor.submissions[1][1][1][1][0].media
    assert retry_media is not first_media
    assert retry_media is not reopen_media
    assert retry_media.input_file_content.tell() == 0
    assert retry_media.input_file_content.read() == b"nested retry media"
    executor.submissions[1][2].set_result("sent")
    scheduler.harvest_completed()
    assert reopened.heads() == []
    reopened.close()


def test_blocking_retry_after_is_terminal(retained_queue: OutboundQueue) -> None:
    row_id, waiter = retained_queue.enqueue_many(
        [QueueRequest("send_message", (), {"chat_id": 67, "text": "blocking", "_send_mode": "blocking"})],
        lambda _operation: send_message,
    )
    executor = ControlledExecutor()
    scheduler = OutboundQueueScheduler(retained_queue, manager_adapter(), executor, worker_count=1)

    scheduler.dispatch_once()
    executor.submissions[0][2].set_exception(RetryAfter(10))
    scheduler.harvest_completed()

    with pytest.raises(RetryAfter):
        waiter.result()
    assert row_id not in {row.id for row in retained_queue.heads()}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(outbound.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(outbound.time, "time", lambda: 900.0 + clock.now)
    return clock


def _enqueue_edit(
    queue: OutboundQueue, sender_bot_id: str = "__main__", mode: str = "blocking", chat_id: int = 67
) -> tuple[int, Future]:
    with io.BufferedReader(io.BytesIO(b"edited media")) as source:
        return queue.enqueue_many(
            [QueueRequest(
                "edit_message_media", (InputMediaDocument(source), chat_id, 4),
                {"_send_mode": mode, "_required_sender_bot_id": sender_bot_id},
            )],
            lambda _operation: edit_message_media,
        )


def _required_auxiliary(bot: object) -> SimpleNamespace:
    return SimpleNamespace(
        bot_id=10,
        bot=bot,
        disabled=False,
        check_membership_tri=lambda _chat_id: True,
        peek_delay=lambda _chat_id, _spare: 0.0,
        try_acquire_limits=lambda _chat_id: True,
    )


def _scheduler(queue: OutboundQueue, *auxiliaries: SimpleNamespace) -> OutboundQueueScheduler:
    manager = manager_adapter()
    manager._outbound_queue = queue
    manager.bot_pool = BotPool(list(auxiliaries), manager) if auxiliaries else None
    return OutboundQueueScheduler(queue, manager, ControlledExecutor(), worker_count=4)


def _submitted(scheduler: OutboundQueueScheduler) -> list[int]:
    return [args[0].id for _function, args, _future in scheduler.executor.submissions]


def _answer(scheduler: OutboundQueueScheduler, result: object) -> None:
    """Dispatch what may be sent now, and give the last call its result."""
    scheduler.dispatch_once()
    _function, (_row, args, _kwargs, _selection), future = scheduler.executor.submissions[-1]
    content = args[0].media.input_file_content
    assert (content if isinstance(content, bytes) else content.read()) == b"edited media"
    if isinstance(result, BaseException):
        future.set_exception(result)
    else:
        future.set_result(result)
    scheduler.harvest_completed()


def test_refused_blocking_media_edit_is_sent_once_after_the_wait_and_answers_its_caller(
    retained_queue: OutboundQueue, clock: SimpleNamespace
) -> None:
    row_id, waiter = _enqueue_edit(retained_queue)
    scheduler = _scheduler(retained_queue)

    _answer(scheduler, RetryAfter(121))
    assert [row.id for row in retained_queue.heads()] == [row_id]
    clock.now = 220.9
    scheduler.dispatch_once()
    assert _submitted(scheduler) == [row_id] and not waiter.done()
    assert scheduler.next_deadline == 221.0

    clock.now = 221.0
    _answer(scheduler, "edited")
    assert waiter.result(timeout=0) == "edited"
    scheduler.dispatch_once()
    assert _submitted(scheduler) == [row_id] * 2
    assert retained_queue.heads() == []


def test_waiting_media_edit_holds_back_later_edits_of_its_message_but_no_other_chat_or_bot(
    retained_queue: OutboundQueue, clock: SimpleNamespace
) -> None:
    auxiliary = _required_auxiliary(object())
    scheduler = _scheduler(retained_queue, auxiliary)
    edit_id, _waiter = _enqueue_edit(retained_queue, "10")
    _answer(scheduler, RetryAfter(121))

    later_id, _waiter = _enqueue_edit(retained_queue, "10")
    low_id, _waiter = _enqueue_edit(retained_queue, "10", "low")
    same_bot, _waiter = _enqueue_edit(retained_queue, "10", chat_id=68)
    other_bot, _waiter = _enqueue_edit(retained_queue, chat_id=69)
    scheduler.dispatch_once()
    assert set(_submitted(scheduler)[1:]) == {same_bot, other_bot}
    for _function, _args, future in scheduler.executor.submissions[1:]:
        future.set_result("sent")
    scheduler.harvest_completed()

    clock.now = 221.0
    for _ in range(3):
        _answer(scheduler, "edited")
    assert _submitted(scheduler)[3:] == [edit_id, later_id, low_id]
    assert {args[3].sender for _function, args, _future in scheduler.executor.submissions[3:]} == {auxiliary.bot}


@pytest.mark.parametrize("refused_during_the_stop", [False, True])
def test_media_edit_that_waits_at_a_stop_is_sent_once_after_the_restart(
    tmp_path: Path, make_queue, clock: SimpleNamespace, refused_during_the_stop: bool
) -> None:
    queue = make_queue(tmp_path)
    row_id, waiter = _enqueue_edit(queue)
    scheduler = _scheduler(queue)
    scheduler.dispatch_once()
    scheduler.executor.submissions[0][2].set_exception(RetryAfter(121))
    if not refused_during_the_stop:
        scheduler.harvest_completed()
    scheduler.stop_and_drain(timeout=0.0)
    with pytest.raises(SchedulerStoppedError):
        waiter.result(timeout=0)
    assert _submitted(scheduler) == [row_id]
    queue.close()

    queue = make_queue(tmp_path)
    scheduler = _scheduler(queue)
    clock.now += TelegramBotManager.BLOCKING_SEND_TIMEOUT + 1  # Its caller would have given up by now.
    _answer(scheduler, RetryAfter(121))
    clock.now += 121
    _answer(scheduler, "edited")
    scheduler.dispatch_once()
    assert _submitted(scheduler) == [row_id] * 2
    assert queue.heads() == []


def test_media_edit_refused_after_a_chat_migration_waits_in_the_new_chat(
    retained_queue: OutboundQueue, clock: SimpleNamespace
) -> None:
    scheduler = _scheduler(retained_queue)
    manager = scheduler.adapter
    manager._bot = Mock()
    manager._bot.edit_message_media.side_effect = [ChatMigrated(68), RetryAfter(121), "edited"]
    manager.channel = SimpleNamespace(chat_binding=SimpleNamespace(chat_migration_by_id=Mock()))
    edit_id, waiter = _enqueue_edit(retained_queue)

    def run() -> None:
        scheduler.dispatch_once()
        for function, args, future in scheduler.executor.submissions:
            if not future.done():
                try:
                    future.set_result(function(*args))
                except Exception as error:
                    future.set_exception(error)
        scheduler.harvest_completed()

    run()
    later_id, _waiter = enqueue(retained_queue, 68, _send_mode="blocking")
    run()
    run()
    assert _submitted(scheduler) == [edit_id] * 2
    assert manager._bot_chat_disabled_until == {(None, 68): 221.0}
    clock.now = 221.0
    run()
    run()
    assert waiter.result(timeout=0) == "edited"
    assert _submitted(scheduler) == [edit_id] * 3 + [later_id]
    assert [call.args[1] for call in manager._bot.edit_message_media.call_args_list] == [67, 68, 68]


@pytest.mark.parametrize("waits", [[301], [121, 180]])
def test_blocking_media_edit_does_not_wait_longer_than_its_caller(
    retained_queue: OutboundQueue, clock: SimpleNamespace, waits: list[int]
) -> None:
    _row_id, waiter = _enqueue_edit(retained_queue)
    scheduler = _scheduler(retained_queue)
    for wait in waits:
        assert not waiter.done()
        _answer(scheduler, RetryAfter(wait))
        clock.now += wait

    with pytest.raises(RetryAfter):
        waiter.result(timeout=0)
    assert retained_queue.heads() == []


@pytest.mark.parametrize("error", [BadRequest("Message to edit not found"), NetworkError("connection lost")])
def test_blocking_media_edit_that_fails_otherwise_is_not_sent_again(
    retained_queue: OutboundQueue, error: TelegramError
) -> None:
    _row_id, waiter = _enqueue_edit(retained_queue)
    _answer(_scheduler(retained_queue), error)

    with pytest.raises(type(error)):
        waiter.result(timeout=0)
    assert retained_queue.heads() == []


def test_blocking_text_edit_retry_after_remains_terminal(retained_queue: OutboundQueue) -> None:
    _row_id, waiter = retained_queue.enqueue_many(
        [QueueRequest(
            "edit_message_text", (), {
                "chat_id": 67, "message_id": 4, "text": "updated", "_send_mode": "blocking",
                "_required_sender_bot_id": "__main__",
            },
        )],
        lambda _operation: edit_message_text,
    )
    scheduler = _scheduler(retained_queue)
    scheduler.dispatch_once()
    scheduler.executor.submissions[0][2].set_exception(RetryAfter(121))
    scheduler.harvest_completed()

    with pytest.raises(RetryAfter):
        waiter.result(timeout=0)
    assert retained_queue.heads() == []


def test_later_blocking_row_overtakes_retained_normal_row_after_cooldown(
    retained_queue: OutboundQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    eventual_id, _eventual_waiter = enqueue(retained_queue, 68, "eventual")
    executor = ControlledExecutor()
    adapter = manager_adapter()
    scheduler = OutboundQueueScheduler(retained_queue, adapter, executor, worker_count=1)
    clock = {"now": 100.0}
    monkeypatch.setattr(outbound.time, "monotonic", lambda: clock["now"])

    scheduler.dispatch_once()
    executor.submissions[0][2].set_exception(RetryAfter(10))
    scheduler.harvest_completed()
    blocking_id, blocking_waiter = retained_queue.enqueue_many(
        [QueueRequest("send_message", (), {
            "chat_id": 68, "text": "blocking", "_send_mode": "blocking"
        })],
        lambda _operation: send_message,
    )

    scheduler.dispatch_once()
    assert len(executor.submissions) == 1
    clock["now"] = 115.0
    scheduler.dispatch_once()
    assert executor.submissions[1][1][0].id == blocking_id

    executor.submissions[1][2].set_result("blocking sent")
    scheduler.harvest_completed()
    assert blocking_waiter.result() == "blocking sent"
    scheduler.dispatch_once()
    assert executor.submissions[2][1][0].id == eventual_id


def test_terminal_eventual_failure_removes_original_row(retained_queue: OutboundQueue) -> None:
    row_id, waiter = enqueue(retained_queue, 69, "terminal")
    executor = ControlledExecutor()
    adapter = RecordingAdapter()
    scheduler = OutboundQueueScheduler(retained_queue, adapter, executor, worker_count=1)

    scheduler.dispatch_once()
    failure = TelegramError("terminal")
    executor.submissions[0][2].set_exception(failure)
    scheduler.harvest_completed()

    with pytest.raises(TelegramError, match="terminal"):
        waiter.result()
    assert row_id not in {row.id for row in retained_queue.heads()}


def test_submitted_future_completion_wakes_scheduler(retained_queue: OutboundQueue) -> None:
    _row_id, _waiter = enqueue(retained_queue, 43, "completion wake")
    executor = ControlledExecutor()
    scheduler = OutboundQueueScheduler(retained_queue, RecordingAdapter(), executor, worker_count=1)

    scheduler.dispatch_once()
    scheduler.wake_event.clear()
    executor.submissions[0][2].set_result("sent")

    assert scheduler.wake_event.is_set()


def test_harvest_completed_signals_only_after_removing_a_completed_future(
    retained_queue: OutboundQueue,
) -> None:
    _row_id, _waiter = enqueue(retained_queue, 45, "harvest wake")
    executor = ControlledExecutor()
    scheduler = OutboundQueueScheduler(retained_queue, RecordingAdapter(), executor, worker_count=1)

    scheduler.wake_event.clear()
    scheduler.harvest_completed()
    assert not scheduler.wake_event.is_set()

    scheduler.dispatch_once()
    executor.submissions[0][2].set_result("sent")
    scheduler.wake_event.clear()
    scheduler.harvest_completed()

    assert scheduler.wake_event.is_set()


def test_scheduler_publishes_metrics_for_actual_dequeue_and_completion(tmp_path: Path, make_queue) -> None:
    metrics = Metrics()
    queue = make_queue(tmp_path)
    queue.metrics = metrics
    row_id, waiter = enqueue(queue, 47, "metrics")
    executor = ControlledExecutor()
    scheduler = OutboundQueueScheduler(queue, RecordingAdapter(), executor, worker_count=1)

    scheduler.dispatch_once()
    executor.submissions[0][2].set_result("sent")
    scheduler.harvest_completed()

    assert waiter.result() == "sent"
    rendered = generate_latest(metrics.registry).decode()
    assert 'etm_outbound_enqueued_total{operation="send_message",priority="normal"} 1.0' in rendered
    assert "etm_outbound_queue_depth 0.0" in rendered
    assert 'etm_outbound_queue_removals_total{operation="send_message",outcome="submitted",priority="normal"} 1.0' in rendered
    assert 'etm_outbound_dequeued_total{operation="send_message",priority="normal"} 1.0' in rendered
    assert 'etm_outbound_in_flight{operation="send_message",priority="normal",sender_kind="main"} 0.0' in rendered
    assert 'etm_outbound_completions_total{operation="send_message",outcome="success",priority="normal",sender_kind="main"} 1.0' in rendered
    assert 'etm_outbound_queue_dispatches_total{outcome="submitted"} 1.0' in rendered
    assert 'etm_outbound_queue_wait_seconds_count{operation="send_message",priority="normal"} 1.0' in rendered
    assert 'etm_outbound_executor_attempt_duration_seconds_count{operation="send_message",outcome="success",priority="normal"} 1.0' in rendered
    assert 'etm_outbound_queue_lifetime_seconds_count{operation="send_message",outcome="success",priority="normal"} 1.0' in rendered
    assert row_id not in scheduler.in_flight
    queue.close()


@pytest.mark.parametrize("failed_metric", ["record_queue_dispatch", "decrement_in_flight"])
def test_scheduler_telemetry_failure_preserves_delivery_and_worker_capacity(
    retained_queue: OutboundQueue, monkeypatch: pytest.MonkeyPatch, caplog, failed_metric: str
) -> None:
    metrics = Metrics()
    retained_queue.metrics = metrics
    calls = []

    def sdk_send_message(chat_id, text):
        calls.append((chat_id, text))
        return chat_id, text

    def unavailable(*args, **kwargs):
        raise RuntimeError("telemetry unavailable")

    monkeypatch.setattr(metrics, failed_metric, unavailable)
    manager = manager_adapter()
    manager._bot = SimpleNamespace(send_message=sdk_send_message)
    manager._outbound_queue = retained_queue
    with ThreadPoolExecutor(max_workers=1) as executor:
        scheduler = OutboundQueueScheduler(retained_queue, manager, executor, worker_count=1)

        for text in ("first", "subsequent"):
            row_id, waiter = enqueue(retained_queue, 48, text)
            scheduler.dispatch_once()
            scheduler.in_flight[row_id].future.result(timeout=1)
            scheduler.harvest_completed()
            scheduler.harvest_completed()

            assert waiter.result(timeout=1) == (48, text)
            assert retained_queue.connection.execute("SELECT id FROM outbound_queue").fetchall() == []
            assert not retained_queue.waiters
            assert not scheduler.in_flight
            assert not scheduler.in_flight_destinations
            assert scheduler.slots.free == scheduler.slots.capacity

    assert calls == [(48, "first"), (48, "subsequent")]
    assert scheduler.failure is None
    assert not scheduler.stopping
    assert "Unable to observe outbound metrics." in caplog.text
    assert metrics.registry.get_sample_value(
        "etm_outbound_completions_total",
        dict(operation="send_message", priority="normal", sender_kind="main", outcome="success"),
    ) == 2


def test_scheduler_records_attempt_failure_and_only_terminal_success_after_retry(tmp_path: Path, make_queue) -> None:
    metrics = Metrics()
    queue = make_queue(tmp_path, metrics=metrics)
    _row_id, waiter = enqueue(queue, 49, "retry metrics")
    adapter = RecordingAdapter(failure_decision=CompletionDecision("retry_eventual", retry_at=10.0))
    executor = ControlledExecutor()
    scheduler = OutboundQueueScheduler(queue, adapter, executor, worker_count=1)

    scheduler.dispatch_once()
    executor.submissions[0][2].set_exception(RetryAfter(1))
    scheduler.harvest_completed()

    assert not waiter.done()
    rendered = generate_latest(metrics.registry).decode()
    assert 'etm_outbound_completions_total{operation="send_message",outcome="failure",priority="normal",sender_kind="main"}' not in rendered
    assert 'etm_outbound_retries_total{operation="send_message",priority="normal",reason="rate_limit"} 1.0' in rendered
    assert 'etm_outbound_failures_total{operation="send_message",priority="normal",stage="execution"} 1.0' in rendered
    assert 'etm_outbound_executor_attempt_duration_seconds_count{operation="send_message",outcome="failure",priority="normal"} 1.0' in rendered

    scheduler.dispatch_once()
    executor.submissions[1][2].set_result("sent")
    scheduler.harvest_completed()

    assert waiter.result() == "sent"
    rendered = generate_latest(metrics.registry).decode()
    assert 'etm_outbound_completions_total{operation="send_message",outcome="success",priority="normal",sender_kind="main"} 1.0' in rendered
    assert 'etm_outbound_completions_total{operation="send_message",outcome="failure",priority="normal",sender_kind="main"}' not in rendered
    assert 'etm_outbound_queue_lifetime_seconds_count{operation="send_message",outcome="success",priority="normal"} 1.0' in rendered
    assert 'etm_outbound_queue_lifetime_seconds_count{operation="send_message",outcome="failure",priority="normal"}' not in rendered
    assert 'etm_outbound_executor_attempt_duration_seconds_count{operation="send_message",outcome="success",priority="normal"} 1.0' in rendered
    queue.close()


@pytest.mark.parametrize(
    ("error", "dispatched_again"),
    [(RetryAfter(100), True), (NetworkError("connection failed before request"), False)],
)
def test_row_with_flood_wait_is_not_held_by_its_own_retry_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_queue, error: BaseException, dispatched_again: bool
) -> None:
    """After a flood wait the sender's cooldown holds the row, so a free sender may take it at once."""
    queue = make_queue(tmp_path)
    enqueue(queue, 52, "flood")
    adapter = RecordingAdapter(failure_decision=CompletionDecision("retry_eventual", retry_at=200.0))
    executor = ControlledExecutor()
    scheduler = OutboundQueueScheduler(queue, adapter, executor, worker_count=1)
    monkeypatch.setattr(outbound.time, "monotonic", lambda: 100.0)

    scheduler.dispatch_once()
    executor.submissions[0][2].set_exception(error)
    scheduler.harvest_completed()
    scheduler.dispatch_once()

    assert len(executor.submissions) == (2 if dispatched_again else 1)
    queue.close()


def test_scheduler_records_transport_retry_reason(tmp_path: Path, make_queue) -> None:
    metrics = Metrics()
    queue = make_queue(tmp_path, metrics=metrics)
    enqueue(queue, 50, "transport retry")
    adapter = RecordingAdapter(
        failure_decision=CompletionDecision("retry_eventual", retry_at=10.0)
    )
    executor = ControlledExecutor()
    scheduler = OutboundQueueScheduler(queue, adapter, executor, worker_count=1)

    scheduler.dispatch_once()
    connect_error = NetworkError("connection failed before request")
    connect_error.__cause__ = httpx.ConnectError("connection refused")
    executor.submissions[0][2].set_exception(connect_error)
    scheduler.harvest_completed()

    rendered = generate_latest(metrics.registry).decode()
    assert (
        'etm_outbound_retries_total{operation="send_message",priority="normal",'
        'reason="transport"} 1.0' in rendered
    )
    assert (
        'etm_outbound_retries_total{operation="send_message",priority="normal",'
        'reason="membership"}' not in rendered
    )
    queue.close()


def test_transport_retry_deadline_blocks_only_its_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_queue
) -> None:
    queue = make_queue(tmp_path)
    first_id, _first_waiter = enqueue(queue, 50, "first")
    manager = manager_adapter()
    executor = ControlledExecutor()
    scheduler = OutboundQueueScheduler(queue, manager, executor, worker_count=2)
    clock = {"now": 100.0}
    monkeypatch.setattr(outbound.time, "monotonic", lambda: clock["now"])

    scheduler.dispatch_once()
    connect_error = NetworkError("connection failed before request")
    connect_error.__cause__ = httpx.ConnectError("connection refused")
    executor.submissions[0][2].set_exception(connect_error)
    scheduler.harvest_completed()
    second_id, _second_waiter = enqueue(queue, 50, "second")
    other_id, _other_waiter = enqueue(queue, 51, "other")

    scheduler.dispatch_once()

    assert scheduler.next_deadline == 101.0
    assert [submission[1][0].id for submission in executor.submissions] == [first_id, other_id]

    clock["now"] = 101.0
    scheduler.dispatch_once()

    assert [submission[1][0].id for submission in executor.submissions] == [
        first_id,
        other_id,
        first_id,
    ]
    assert second_id not in [submission[1][0].id for submission in executor.submissions]
    queue.close()


@pytest.mark.parametrize("mode, priority", [("eventual", "normal"), ("low", "low")])
def test_chat_migration_redispatches_retained_row_only_after_harvest(tmp_path: Path, make_queue, mode, priority) -> None:
    metrics = Metrics()
    queue = make_queue(tmp_path, metrics=metrics)
    first_id, _waiter = enqueue(queue, 61, "first", _send_mode=mode)
    sender = Mock()
    sender.send_message.side_effect = [ChatMigrated(62), "sent"]
    manager = manager_adapter()
    manager._bot = sender
    manager._outbound_queue = queue
    manager.channel = SimpleNamespace(
        chat_binding=SimpleNamespace(chat_migration_by_id=Mock())
    )
    executor = ControlledExecutor()
    scheduler = OutboundQueueScheduler(queue, manager, executor, worker_count=2)

    scheduler.dispatch_once()
    assert len(executor.submissions) == 1
    function, arguments, first_future = executor.submissions[0]
    with pytest.raises(QueuedChatMigrationRetry) as caught:
        function(*arguments)

    scheduler.dispatch_once()
    assert len(executor.submissions) == 1
    first_future.set_exception(caught.value)
    scheduler.harvest_completed()
    assert (
        f'etm_outbound_retries_total{{operation="send_message",priority="{priority}",'
        'reason="migration"} 1.0'
        in generate_latest(metrics.registry).decode()
    )
    scheduler.dispatch_once()

    assert len(executor.submissions) == 2
    retried_row = executor.submissions[1][1][0]
    assert retried_row.id == first_id
    assert retried_row.telegram_chat_id == 62
    assert queue.decode_payload(retried_row.payload)[1]["chat_id"] == 62
    manager.channel.chat_binding.chat_migration_by_id.assert_called_once_with(61, 62)
    queue.close()


@pytest.mark.parametrize("mode", ["eventual", "low"])
def test_chat_migration_binding_failure_retains_original_row(tmp_path: Path, make_queue, mode) -> None:
    queue = make_queue(tmp_path)
    row_id, _waiter = enqueue(queue, 61, "first", _send_mode=mode)
    row = queue.heads(low=mode == "low")[0]
    sender = Mock()
    sender.send_message.side_effect = ChatMigrated(62)
    manager = manager_adapter()
    manager._outbound_queue = queue
    manager.channel = SimpleNamespace(
        chat_binding=SimpleNamespace(
            chat_migration_by_id=Mock(side_effect=RuntimeError("database unavailable"))
        )
    )
    selection = SenderSelection(sender=sender, sender_bot_id=None)

    with pytest.raises(QueuedChatMigrationRetry) as caught:
        manager.execute_queued_call(row, *queue.decode_payload(row.payload), selection)

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr("efb_telegram_master.bot_manager.time.monotonic", lambda: 50.0)
        decision = manager.record_queued_failure(row, caught.value, selection)
    assert decision.kind.name == "RETRY_EVENTUAL"
    assert decision.retry_reason == "migration"
    assert decision.retry_at == 51.0
    retained = queue.heads(low=mode == "low")[0]
    assert retained.id == row_id
    assert retained.telegram_chat_id == 61
    assert queue.decode_payload(retained.payload)[1]["chat_id"] == 61
    queue.close()


def test_chat_migration_binding_failure_observes_retry_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_queue
) -> None:
    queue = make_queue(tmp_path)
    row_id, _waiter = enqueue(queue, 61, "first")
    sender = Mock()
    sender.send_message.side_effect = ChatMigrated(62)
    manager = manager_adapter()
    manager._bot = sender
    manager._outbound_queue = queue
    manager.channel = SimpleNamespace(
        chat_binding=SimpleNamespace(
            chat_migration_by_id=Mock(side_effect=RuntimeError("database unavailable"))
        )
    )
    executor = ControlledExecutor()
    scheduler = OutboundQueueScheduler(queue, manager, executor, worker_count=1)
    clock = {"now": 50.0}
    monkeypatch.setattr(outbound.time, "monotonic", lambda: clock["now"])

    scheduler.dispatch_once()
    function, arguments, future = executor.submissions[0]
    with pytest.raises(QueuedChatMigrationRetry) as caught:
        function(*arguments)
    future.set_exception(caught.value)
    scheduler.harvest_completed()

    scheduler.dispatch_once()
    assert len(executor.submissions) == 1
    assert scheduler.next_deadline == 51.0

    clock["now"] = 51.0
    scheduler.dispatch_once()
    assert len(executor.submissions) == 2
    assert executor.submissions[1][1][0].id == row_id
    queue.close()


def test_chat_migration_retarget_failure_stops_scheduler_and_retains_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_queue
) -> None:
    queue = make_queue(tmp_path)
    row_id, waiter = enqueue(queue, 61, "first")
    sender = Mock()
    sender.send_message.side_effect = ChatMigrated(62)
    manager = manager_adapter()
    manager._bot = sender
    manager._outbound_queue = queue
    manager.channel = SimpleNamespace(
        chat_binding=SimpleNamespace(chat_migration_by_id=Mock())
    )
    persistence_error = QueuePersistenceError("injected retarget failure")
    monkeypatch.setattr(queue, "retarget", Mock(side_effect=persistence_error))
    executor = ControlledExecutor()
    scheduler = OutboundQueueScheduler(queue, manager, executor, worker_count=1)

    scheduler.dispatch_once()
    function, arguments, future = executor.submissions[0]
    with pytest.raises(QueuePersistenceError) as caught:
        function(*arguments)
    future.set_exception(caught.value)
    scheduler.harvest_completed()

    assert scheduler.stopping
    assert scheduler.failure is not persistence_error
    assert str(scheduler.failure) == str(persistence_error)
    assert scheduler.failure.__traceback__ is None
    with pytest.raises(QueuePersistenceError):
        waiter.result()
    retained = queue.heads()[0]
    assert retained.id == row_id
    assert retained.telegram_chat_id == 61
    assert queue.decode_payload(retained.payload)[1]["chat_id"] == 61
    manager.channel.chat_binding.chat_migration_by_id.assert_called_once_with(61, 62)
    queue.close()


def test_retarget_updates_only_current_row_and_ignores_corrupt_sibling(tmp_path: Path, make_queue) -> None:
    queue = make_queue(tmp_path)
    first_id, _waiter = enqueue(queue, 61, "first")
    second_id, _second_waiter = enqueue(queue, 61, "second")
    queue.connection.execute(
        "UPDATE outbound_queue SET payload = ? WHERE id = ?", (b"\x02", second_id)
    )
    queue.connection.commit()

    queue.retarget(first_id, 62, (), {"chat_id": 62, "text": "first"})

    stored_rows = queue.connection.execute(
        "SELECT id, telegram_chat_id, payload FROM outbound_queue ORDER BY id"
    ).fetchall()
    assert [(stored_rows[0][0], stored_rows[0][1])] == [(first_id, 62)]
    assert queue.decode_payload(stored_rows[0][2])[1]["chat_id"] == 62
    assert (stored_rows[1][0], stored_rows[1][1], stored_rows[1][2]) == (
        second_id,
        61,
        b"\x02",
    )
    queue.close()


def test_manager_registers_runtime_snapshot_collectors_with_configured_destination_cap(tmp_path: Path, make_queue) -> None:
    queue = make_queue(tmp_path)
    enqueue(queue, 61, "first")
    enqueue(queue, 61, "second")
    enqueue(queue, 62, "third")
    metrics = Metrics()
    manager = bare_manager()
    manager._metrics = metrics
    manager._outbound_queue = queue
    manager._outbound_scheduler = SimpleNamespace(in_flight_count=lambda: 3)
    manager._send_worker_thread = SimpleNamespace(is_alive=lambda: True)
    manager._bot_chat_disabled_until = {(None, 61): outbound.time.monotonic() + 1.0}
    manager._rate_limiter = SlidingWindowRateLimiter()
    manager.bot_pool = None

    manager._register_runtime_metric_collectors(top_n=1)

    rendered = generate_latest(metrics.registry).decode()
    assert 'etm_outbound_destination_queue_depth{destination="rank_1"} 2.0' in rendered
    assert 'etm_outbound_destination_queue_depth{destination="rank_2"}' not in rendered
    assert "etm_outbound_worker_healthy 1.0" in rendered
    assert "etm_outbound_worker_in_flight 3.0" in rendered
    assert 'etm_outbound_cooldown_seconds{sender_kind="main"}' in rendered
    assert 'etm_auxiliary_bots{state="enabled"} 0.0' in rendered
    assert 'etm_auxiliary_membership_cache_entries{state="member"} 0.0' in rendered
    assert 'etm_rate_limit_occupancy{scope="global"} 0.0' in rendered
    queue.close()


def test_queue_metrics_include_corrupt_retained_rows_without_removal(tmp_path: Path, make_queue) -> None:
    retained = make_queue(tmp_path)
    enqueue(retained, 53, "retained")
    retained.close()
    metrics = Metrics()
    queue = make_queue(tmp_path, metrics=metrics)
    queue.connection.execute(
        "INSERT INTO outbound_queue "
        "(priority, telegram_chat_id, operation, payload, slave_id, required_sender_bot_id, created_at) "
        "VALUES (1, 53, 'send_message', ?, NULL, NULL, 0)", (b"\x02",)
    )
    queue.connection.commit()
    queue.refresh_depth()
    scheduler = OutboundQueueScheduler(queue, RecordingAdapter(), ControlledExecutor(), worker_count=1)

    scheduler.dispatch_once()

    rendered = generate_latest(metrics.registry).decode()
    assert "etm_outbound_queue_depth 2.0" in rendered
    assert 'outcome="terminal_discard"' not in rendered
    assert queue.connection.execute("SELECT COUNT(*) FROM outbound_queue").fetchone() == (2,)
    assert not scheduler.stopping
    queue.close()


@pytest.mark.parametrize("failure", [TelegramError("telegram"), NetworkError("network"), CancelledError()])
def test_dequeued_call_failures_release_destination_without_reenqueue(
    retained_queue: OutboundQueue, failure: BaseException
) -> None:
    first_id, first_waiter = enqueue(retained_queue, 73, "first")
    second_id, second_waiter = enqueue(retained_queue, 73, "second")
    executor = ControlledExecutor()
    adapter = RecordingAdapter()
    scheduler = OutboundQueueScheduler(retained_queue, adapter, executor, worker_count=1)

    scheduler.dispatch_once()
    executor.submissions[0][2].set_exception(failure)
    scheduler.harvest_completed()

    with pytest.raises(type(failure)):
        first_waiter.result()
    assert first_id not in {row.id for row in retained_queue.heads()}
    assert first_id not in scheduler.in_flight
    assert 73 not in scheduler.in_flight_destinations
    assert len(adapter.failures) == 1
    assert adapter.failures[0][1] is failure

    scheduler.dispatch_once()
    assert len(executor.submissions) == 2
    assert second_id in scheduler.in_flight
    assert not second_waiter.done()


def test_executor_submit_failure_retains_eventual_row_and_waiter(
    retained_queue: OutboundQueue,
) -> None:
    first_id, first_waiter = enqueue(retained_queue, 89, "first")
    adapter = RecordingAdapter()
    scheduler = OutboundQueueScheduler(
        retained_queue, adapter, ControlledExecutor(RuntimeError("executor unavailable")), worker_count=1
    )

    scheduler.dispatch_once()

    assert not first_waiter.done()
    assert first_id in {row.id for row in retained_queue.heads()}
    assert 89 not in scheduler.in_flight_destinations
    assert scheduler.in_flight == {}

    executor = ControlledExecutor()
    scheduler.executor = executor
    scheduler.dispatch_once()
    assert first_id in scheduler.in_flight
    executor.submissions[0][2].set_result("sent")
    scheduler.harvest_completed()
    assert first_waiter.result() == "sent"


class DeleteStatementFailureConnection(sqlite3.Connection):
    fail_delete = False
    rollbacks = 0

    def execute(self, statement: str, parameters=()):
        if self.fail_delete and statement.startswith("DELETE FROM outbound_queue"):
            raise sqlite3.OperationalError("injected delete failure")
        return super().execute(statement, parameters)

    def rollback(self) -> None:
        type(self).rollbacks += 1
        super().rollback()


class DeleteCommitFailureConnection(sqlite3.Connection):
    fail_commit = False
    rollbacks = 0

    def commit(self) -> None:
        if self.fail_commit:
            raise sqlite3.OperationalError("injected delete commit failure")
        super().commit()

    def rollback(self) -> None:
        type(self).rollbacks += 1
        super().rollback()


# SQLite only: the failures are injected through sqlite3 connection subclasses.
@pytest.mark.parametrize(
    ("connection_type", "failure_attribute"),
    [(DeleteStatementFailureConnection, "fail_delete"), (DeleteCommitFailureConnection, "fail_commit")],
)
def test_delete_failures_rollback_fail_stop_and_retain_sqlite_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    connection_type: type[sqlite3.Connection],
    failure_attribute: str,
) -> None:
    real_connect = sqlite3.connect

    def connect(*args, **kwargs):
        kwargs["factory"] = connection_type
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(outbound.sqlite3, "connect", connect)
    queue = OutboundQueue(tmp_path)
    first_id, first_waiter = enqueue(queue, 101, "first")
    _second_id, second_waiter = enqueue(queue, 102, "second")
    connection_type.rollbacks = 0
    setattr(connection_type, failure_attribute, True)
    executor = ControlledExecutor()
    scheduler = OutboundQueueScheduler(queue, RecordingAdapter(), executor, worker_count=2)

    scheduler.dispatch_once()
    executor.submissions[0][2].set_result("sent")
    scheduler.harvest_completed()

    assert scheduler.stopping
    assert isinstance(scheduler.failure, QueuePersistenceError)
    assert connection_type.rollbacks >= 1
    assert queue.path.exists()
    assert len(executor.submissions) == 2
    for waiter in (first_waiter, second_waiter):
        with pytest.raises(QueuePersistenceError):
            waiter.result()
    assert not queue.waiters
    scheduler.dispatch_once()
    assert len(executor.submissions) == 2
    assert first_id in {row.id for row in queue.heads()}
    queue.close()


def test_startup_wakes_recompute_deadline_without_dequeue_when_worker_permit_is_unavailable(
    retained_queue: OutboundQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    row_id, waiter = enqueue(retained_queue, 131)
    adapter = RecordingAdapter(retry_at=50.25)
    scheduler = OutboundQueueScheduler(retained_queue, adapter, ControlledExecutor(), worker_count=1)
    monkeypatch.setattr(outbound.time, "monotonic", lambda: 50.0)

    scheduler.dispatch_once()  # Startup inspection.
    assert scheduler.next_deadline == 50.25
    assert [row.id for row in retained_queue.heads()] == [row_id]

    scheduler.wake_event.set()  # Spurious/enqueue/membership wake only triggers recomputation.
    scheduler.dispatch_once()
    assert scheduler.wake_event.is_set()
    assert scheduler.next_deadline == 50.25
    assert not waiter.done()

    assert scheduler.slots.reserve() is not None
    adapter.retry_at = None
    scheduler.dispatch_once()
    assert [row.id for row in retained_queue.heads()] == [row_id]


def test_invalid_payload_is_retained_without_upload_and_later_traffic_runs(
    retained_queue: OutboundQueue,
) -> None:
    retained_queue.connection.execute(
        "INSERT INTO outbound_queue "
        "(priority, telegram_chat_id, operation, payload, slave_id, required_sender_bot_id, created_at) "
        "VALUES (0, 151, 'send_message', ?, NULL, NULL, 0)", (b"\x02",)
    )
    retained_queue.connection.commit()
    row_id = retained_queue.heads()[0].id
    waiter = Future()
    retained_queue.waiters[row_id] = waiter
    valid_id, valid_waiter = enqueue(retained_queue, 151, "later valid message")
    executor = ControlledExecutor()
    adapter = RecordingAdapter()
    scheduler = OutboundQueueScheduler(retained_queue, adapter, executor, worker_count=1)

    scheduler.dispatch_once()

    with pytest.raises(InvalidQueuedPayloadError):
        waiter.result(timeout=1)
    assert row_id not in retained_queue.waiters
    assert retained_queue.load_queued(row_id).payload == b"\x02"
    assert [row.id for row in retained_queue.heads(ready_only=True)] == [valid_id]
    assert executor.submissions == []
    assert adapter.executed == []
    assert adapter.failures == []
    assert scheduler.in_flight == {}
    assert not scheduler.stopping

    scheduler.dispatch_once()
    assert len(executor.submissions) == 1
    function, arguments, future = executor.submissions[0]
    future.set_result(function(*arguments))
    scheduler.harvest_completed()
    assert valid_waiter.result(timeout=1) == valid_id
    assert adapter.executed == [valid_id]
    assert retained_queue.load_queued(row_id).payload == b"\x02"
    assert retained_queue.heads(ready_only=True) == []
    scheduler.dispatch_once()
    assert len(executor.submissions) == 1


def test_missing_external_media_is_discarded_without_blocking_other_queue_rows(
    tmp_path: Path, make_queue,
) -> None:
    external_media = tmp_path / "tdlib-temporary.bin"
    external_media.write_bytes(b"temporary media")
    queue = make_queue(tmp_path)
    missing_row_id, _waiter = queue.enqueue_many(
        [QueueRequest(
            "send_document",
            (151, external_media.as_uri()),
            {},
            cleanup_files=(str(external_media),),
        )],
        lambda _operation: send_document,
    )
    same_destination_id, _waiter = enqueue(queue, 151, "after missing media")
    other_destination_id, _waiter = enqueue(queue, 152, "other destination")
    queue.close()
    external_media.unlink()

    queue = make_queue(tmp_path)
    executor = ControlledExecutor()
    scheduler = OutboundQueueScheduler(
        queue, RecordingAdapter(), executor, worker_count=2
    )

    scheduler.dispatch_once()

    assert {row.id for row in queue.heads()} == {
        same_destination_id,
        other_destination_id,
    }
    assert [submission[1][0].id for submission in executor.submissions] == [
        other_destination_id
    ]
    assert scheduler.wake_event.is_set()

    scheduler.dispatch_once()

    assert [submission[1][0].id for submission in executor.submissions] == [
        other_destination_id,
        same_destination_id,
    ]
    assert missing_row_id not in {row.id for row in queue.heads()}
    queue.close()


def test_shutdown_final_snapshot_keeps_retained_eventual_rows(
    retained_queue: OutboundQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_id, first_waiter = enqueue(retained_queue, 173, "first")
    second_id, second_waiter = enqueue(retained_queue, 173, "second")
    executor = ControlledExecutor()
    scheduler = OutboundQueueScheduler(retained_queue, RecordingAdapter(), executor, worker_count=1)
    scheduler.dispatch_once()

    clock = {"value": 0.0}

    def monotonic() -> float:
        return clock["value"]

    def sleep(seconds: float) -> None:
        clock["value"] += seconds

    monkeypatch.setattr(outbound.time, "monotonic", monotonic)
    monkeypatch.setattr(outbound.time, "sleep", sleep)
    scheduler.stop_and_drain(timeout=5.0)

    assert clock["value"] >= 5.0
    assert scheduler.wake_event.is_set()
    with pytest.raises(SchedulerStoppedError):
        first_waiter.result()
    with pytest.raises(SchedulerStoppedError):
        second_waiter.result()
    assert not retained_queue.waiters
    assert first_id not in scheduler.in_flight
    assert 173 not in scheduler.in_flight_destinations
    assert [row[0] for row in retained_queue.connection.execute(
        "SELECT id FROM outbound_queue ORDER BY id"
    ).fetchall()] == [first_id, second_id]

    executor.submissions[0][2].set_result("late")
    scheduler.harvest_completed()
    assert not retained_queue.waiters


def test_shutdown_resolves_retained_eventual_retry_after_waiter(
    retained_queue: OutboundQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    row_id, waiter = enqueue(retained_queue, 174, "retry during shutdown")
    executor = ControlledExecutor()
    adapter = RecordingAdapter(failure_decision=CompletionDecision("retry_eventual", retry_at=20.0))
    scheduler = OutboundQueueScheduler(retained_queue, adapter, executor, worker_count=1)
    scheduler.dispatch_once()

    clock = {"value": 0.0}

    def monotonic() -> float:
        return clock["value"]

    def sleep(_seconds: float) -> None:
        executor.submissions[0][2].set_exception(RetryAfter(10))
        clock["value"] = 1.0

    monkeypatch.setattr(outbound.time, "monotonic", monotonic)
    monkeypatch.setattr(outbound.time, "sleep", sleep)

    scheduler.stop_and_drain(timeout=5.0)

    assert waiter.done()
    with pytest.raises(SchedulerStoppedError):
        waiter.result()
    assert [row.id for row in retained_queue.heads()] == [row_id]
    assert row_id not in retained_queue.waiters
    assert scheduler.in_flight == {}
    assert 174 not in scheduler.in_flight_destinations
    assert len(executor.submissions) == 1


class InitializationFailureConnection(sqlite3.Connection):
    instances: list["InitializationFailureConnection"] = []

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        type(self).instances.append(self)

    def execute(self, statement: str, parameters=()):
        if statement.startswith("CREATE TABLE"):
            raise sqlite3.OperationalError("injected schema failure")
        return super().execute(statement, parameters)


# SQLite only: the failure is injected through a sqlite3 connection subclass.
def test_initialization_failure_rolls_back_closes_and_retains_queue_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_connect = sqlite3.connect
    InitializationFailureConnection.instances = []

    def connect(*args, **kwargs):
        kwargs["factory"] = InitializationFailureConnection
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(outbound.sqlite3, "connect", connect)

    with pytest.raises(sqlite3.OperationalError, match="injected schema failure"):
        OutboundQueue(tmp_path)

    queue_path = tmp_path / OutboundQueue.filename
    assert queue_path.exists()
    assert len(InitializationFailureConnection.instances) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        InitializationFailureConnection.instances[0].execute("SELECT 1")


def test_blocking_send_receipt_keeps_actual_auxiliary_sender_after_deferred_dispatch(
    retained_queue: OutboundQueue,
) -> None:
    class DeferredMainLimiter:
        def peek_delay(self, _chat_id: int, _spare: int = 0) -> float:
            return 1.0

        def try_acquire(self, _chat_id: int) -> bool:
            raise AssertionError("the unavailable main bot must not dispatch")

    def main_send_message(chat_id: int, text: str) -> object:
        raise AssertionError("the unavailable main bot must not dispatch")

    def main_edit_message_text(chat_id: int, message_id: int, text: str) -> object:
        raise AssertionError("the unavailable main bot must not dispatch")

    def auxiliary_send_message(chat_id: int, text: str) -> object:
        return SimpleNamespace(message_id=91, chat=SimpleNamespace(id=chat_id))

    def auxiliary_edit_message_text(chat_id: int, message_id: int, text: str) -> object:
        return SimpleNamespace(message_id=message_id, chat=SimpleNamespace(id=chat_id))

    main = SimpleNamespace(
        send_message=main_send_message,
        edit_message_text=main_edit_message_text,
    )
    auxiliary_bot = SimpleNamespace(
        send_message=auxiliary_send_message,
        edit_message_text=auxiliary_edit_message_text,
    )
    auxiliary = _required_auxiliary(auxiliary_bot)
    manager = manager_adapter()
    manager._bot = main
    manager._rate_limiter = DeferredMainLimiter()
    manager.bot_pool = BotPool([auxiliary], manager)
    manager._outbound_queue = retained_queue
    executor = ControlledExecutor()
    scheduler = OutboundQueueScheduler(retained_queue, manager, executor, worker_count=1)
    manager._outbound_scheduler = scheduler
    manager._queue_operation = lambda operation: getattr(manager._bot, operation)

    receipt: list[object] = []
    errors: list[BaseException] = []

    def send() -> None:
        try:
            receipt.append(manager.send_message(chat_id=67, text="queued"))
        except BaseException as error:
            errors.append(error)

    sender = threading.Thread(target=send)
    sender.start()
    for _ in range(100):
        if retained_queue.heads():
            break
        threading.Event().wait(0.001)
    assert not errors
    assert retained_queue.heads()

    scheduler.dispatch_once()
    assert len(executor.submissions) == 1
    submitted = next(iter(scheduler.in_flight.values()))
    assert submitted.selection.sender_bot_id == "10"
    result = SimpleNamespace(message_id=91, chat=SimpleNamespace(id=67))
    executor.submissions[0][2].set_result(result)
    scheduler.harvest_completed()
    sender.join(timeout=1)

    assert not sender.is_alive()
    assert receipt[0].message is result
    assert receipt[0].sender_bot_id == "10"

    edit_receipt: list[object] = []
    editor = threading.Thread(target=lambda: edit_receipt.append(manager.edit_message_text(
        chat_id=67, message_id=91, text="updated", _sender_bot_id=receipt[0].sender_bot_id,
    )))
    editor.start()
    for _ in range(100):
        if retained_queue.heads():
            break
        threading.Event().wait(0.001)
    assert retained_queue.heads()

    scheduler.dispatch_once()
    edited = next(iter(scheduler.in_flight.values()))
    assert edited.selection.sender_bot_id == "10"
    executor.submissions[1][2].set_result(result)
    scheduler.harvest_completed()
    editor.join(timeout=1)

    assert not editor.is_alive()
    assert edit_receipt[0].message is result


def test_cancelled_cached_head_allows_existing_follower_to_dispatch(
    retained_queue: OutboundQueue,
) -> None:
    first_id, _ = enqueue(retained_queue, 151)
    second_id, second_waiter = enqueue(retained_queue, 151, "existing follower")
    adapter = RecordingAdapter(retry_at=float("inf"))
    executor = ControlledExecutor()
    scheduler = OutboundQueueScheduler(retained_queue, adapter, executor, worker_count=1)
    scheduler.dispatch_once()

    retained_queue.cancel_logical_aggregation(first_id)
    adapter.retry_at = None
    scheduler.dispatch_once()

    assert not scheduler.stopping
    assert len(executor.submissions) == 1
    function, arguments, future = executor.submissions[0]
    future.set_result(function(*arguments))
    scheduler.harvest_completed()
    assert second_waiter.result(timeout=1) == second_id


def test_enqueue_and_completion_preserve_shallow_destination_dispatch_order(
    retained_queue: OutboundQueue,
) -> None:
    first_id, _ = enqueue(retained_queue, 151)
    shallow_id, _ = enqueue(retained_queue, 152)
    adapter = RecordingAdapter(retry_at=float("inf"))
    executor = ControlledExecutor()
    scheduler = OutboundQueueScheduler(retained_queue, adapter, executor, worker_count=1)
    scheduler.dispatch_once()

    enqueue(retained_queue, 151, "second")
    adapter.retry_at = None
    scheduler.dispatch_once()
    assert list(scheduler.in_flight) == [shallow_id]
    function, arguments, future = executor.submissions[0]
    future.set_result(function(*arguments))
    scheduler.harvest_completed()

    scheduler.dispatch_once()
    assert list(scheduler.in_flight) == [first_id]
    function, arguments, future = executor.submissions[1]
    future.set_result(function(*arguments))
    scheduler.harvest_completed()
    new_shallow_id, _ = enqueue(retained_queue, 153)
    enqueue(retained_queue, 151, "third")
    scheduler.dispatch_once()
    assert list(scheduler.in_flight) == [new_shallow_id]
