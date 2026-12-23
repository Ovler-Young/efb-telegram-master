from __future__ import annotations

from dataclasses import replace
from unittest.mock import Mock

import pytest
import telegram.error
from telegram import InputMediaAnimation, InputMediaPhoto

from efb_telegram_master.auxiliary_bot import AuxiliaryBot
from efb_telegram_master.bot_manager import TelegramBotManager
from efb_telegram_master.bot_pool import BotPool
from efb_telegram_master.outbound import (
    RICH_MEDIA_KEY,
    OutboundQueue,
    QueuedCall,
    SenderSelection,
)
from efb_telegram_master.rate_limiter import SlidingWindowRateLimiter
from tests.unit.test_live_aggregate import bare_manager


class Limiter:
    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.acquisitions = 0

    def peek_delay(self, _chat_id: int, _spare: int = 0) -> float:
        return self.delay

    def try_acquire(self, _chat_id: int) -> bool:
        self.acquisitions += 1
        return True


def _auxiliary(bot_id: int, *, disabled: bool = False, membership: bool | None = True, delay: float = 0.0) -> Mock:
    auxiliary = Mock()
    auxiliary.bot_id = bot_id
    auxiliary.bot = object()
    auxiliary.disabled = disabled
    auxiliary.check_membership_tri.return_value = membership
    auxiliary.peek_delay.return_value = delay
    auxiliary.try_acquire_limits.return_value = True
    return auxiliary


def _manager(*auxiliaries: Mock) -> TelegramBotManager:
    manager = bare_manager()
    manager._bot = object()
    manager._rate_limiter = Limiter()
    manager._bot_chat_disabled_until = {}
    manager.bot_pool = BotPool(list(auxiliaries), manager) if auxiliaries else None
    return manager


def _task(
    *,
    required_sender_bot_id: str | None = None,
    slave_id: str | None = None,
    chat_id: int = 100,
    priority: int = 0,
    operation: str = 'edit_message_text',
    row_id: int = 1,
    **content: object,
) -> QueuedCall:
    return QueuedCall(
        id=row_id,
        operation=operation,
        payload=OutboundQueue.encode_payload((), {"chat_id": chat_id, "message_id": 101, "text": "test", **content}),
        created_at=0.0,
        log_context=None,
        delivery_state="queued",
        completion_receipt=None,
        telegram_chat_id=chat_id,
        required_sender_bot_id=required_sender_bot_id,
        slave_id=slave_id,
        priority=priority,
    )


def _now() -> float:
    return 1_000.0


@pytest.mark.parametrize("required_sender_bot_id", ["9", "10"])
def test_required_sender_missing_or_disabled_is_terminal(required_sender_bot_id: str) -> None:
    manager = _manager(_auxiliary(10, disabled=True))

    result = manager.select_sender(_task(required_sender_bot_id=required_sender_bot_id), _now())

    assert result.selection is None
    assert result.terminal_error_class == "required_sender_unavailable"
    assert manager._rate_limiter.acquisitions == 0


def test_required_sender_confirmed_non_member_is_terminal_without_acquisition() -> None:
    required = _auxiliary(10, membership=False)
    manager = _manager(required)

    result = manager.select_sender(_task(required_sender_bot_id="10"), _now())

    assert result.selection is None
    assert result.terminal_error_class == "required_sender_unavailable"
    required.try_acquire_limits.assert_not_called()


def test_required_sender_unknown_membership_rechecks_after_250ms() -> None:
    required = _auxiliary(10, membership=None)
    manager = _manager(required)
    now = _now()

    result = manager.select_sender(_task(required_sender_bot_id="10"), now)

    assert result.selection is None
    assert result.retry_at == now + 0.25


@pytest.mark.parametrize("auxiliary, expected", [
    (_auxiliary(10), "10"),
    (_auxiliary(10, disabled=True), None),
    (_auxiliary(10, membership=False), None),
    (_auxiliary(20), None),
], ids=["available", "disabled", "not-a-member", "removed"])
def test_a_media_reply_uses_another_sender_only_when_its_own_is_unavailable(auxiliary: Mock, expected: str | None) -> None:
    task = _task(required_sender_bot_id="10", operation="send_photo")

    result = _manager(auxiliary).select_sender(task, _now())

    assert result.selection is not None
    assert result.selection.sender_bot_id == expected


def test_main_bot_sentinel_selects_main_bot_without_sender_id() -> None:
    manager = _manager()

    result = manager.select_sender(_task(required_sender_bot_id="__main__"), _now())

    assert result.selection is not None
    assert result.selection.sender is manager._bot
    assert result.selection.sender_bot_id is None


def test_unknown_auxiliary_membership_does_not_block_selectable_main_sender() -> None:
    unknown = _auxiliary(10, membership=None)
    manager = _manager(unknown)
    now = _now()

    result = manager.select_sender(_task(), now)

    assert result.selection is not None
    assert result.selection.sender is manager._bot


def test_unknown_auxiliary_membership_does_not_block_selectable_auxiliary_sender() -> None:
    unknown = _auxiliary(10, membership=None)
    selectable = _auxiliary(20, membership=True)
    manager = _manager(unknown, selectable)
    manager._rate_limiter.delay = 1.0

    result = manager.select_sender(_task(), _now())

    assert result.selection is not None
    assert result.selection.sender_bot_id == "20"


def test_affinity_wins_ties_then_main_wins_without_affinity() -> None:
    preferred = _auxiliary(10)
    other = _auxiliary(20)
    manager = _manager(preferred, other)
    assert manager.bot_pool is not None
    manager.bot_pool.record_successful_auxiliary_send("slave-a", 10)

    preferred_result = manager.select_sender(_task(slave_id="slave-a"), _now())
    main_result = manager.select_sender(_task(slave_id="slave-b"), _now())

    assert preferred_result.selection.sender_bot_id == "10"
    assert main_result.selection.sender_bot_id is None


def test_affinity_mapping_changes_only_after_successful_auxiliary_completion() -> None:
    auxiliary = _auxiliary(10)
    manager = _manager(auxiliary)
    task = _task(slave_id="slave-a")

    selection_result = manager.select_sender(task, _now())
    assert manager.bot_pool is not None
    assert manager.bot_pool.preferred_sender("slave-a") is None

    assert selection_result.selection is not None
    manager.record_queued_success(task, object(), selection_result.selection)
    assert manager.bot_pool.preferred_sender("slave-a") is None

    auxiliary_selection = SenderSelection(auxiliary.bot, "10")
    manager.record_queued_success(task, object(), auxiliary_selection)
    assert manager.bot_pool.preferred_sender("slave-a") is auxiliary


def test_confirmed_non_member_removes_only_the_triggering_affinity() -> None:
    first = _auxiliary(10)
    second = _auxiliary(20)
    manager = _manager(first, second)
    assert manager.bot_pool is not None
    manager.bot_pool.record_successful_auxiliary_send("slave-a", 10)
    manager.bot_pool.record_successful_auxiliary_send("slave-b", 10)

    task = _task(slave_id="slave-a")
    manager.record_queued_failure(
        task, telegram.error.Forbidden("Bot is not a member of the chat"), SenderSelection(first.bot, "10")
    )
    assert manager.bot_pool.preferred_sender("slave-a") is first
    manager.remove_confirmed_non_member_affinity_for_sender_chat("10", task.telegram_chat_id)

    assert manager.bot_pool.preferred_sender("slave-a") is None
    assert manager.bot_pool.preferred_sender("slave-b") is first


def test_eventual_retry_after_uses_exact_sender_chat_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _manager()
    task = _task()
    selection = SenderSelection(object(), "10")
    monkeypatch.setattr("efb_telegram_master.bot_manager.time.monotonic", _now)

    first = manager.record_queued_failure(task, telegram.error.RetryAfter(20), selection)
    second = manager.record_queued_failure(task, telegram.error.RetryAfter(20), selection)
    third = manager.record_queued_failure(task, telegram.error.RetryAfter(20), selection)
    capped = manager.record_queued_failure(task, telegram.error.RetryAfter(1_000), selection)

    assert [decision.retry_at for decision in (first, second, third, capped)] == [
        1_020.0,
        1_020.0,
        1_020.0,
        2_000.0,
    ]


def test_retry_after_cooldown_leaves_another_sender_for_the_same_chat_selectable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _auxiliary(10)
    second = _auxiliary(20)
    manager = _manager(first, second)
    manager._rate_limiter.delay = 30.0
    task = _task()
    monkeypatch.setattr("efb_telegram_master.bot_manager.time.monotonic", _now)

    manager.record_queued_failure(task, telegram.error.RetryAfter(20), SenderSelection(first.bot, "10"))
    selection = manager.select_sender(task, _now())

    assert selection.selection is not None
    assert selection.selection.sender_bot_id == "20"


@pytest.mark.parametrize("refused", [
    _task(operation="send_animation"),
    _task(operation="send_message", **{RICH_MEDIA_KEY: [InputMediaPhoto("ID"), InputMediaAnimation(b"gif")]}),
    _task(operation="edit_message_text", **{RICH_MEDIA_KEY: [InputMediaAnimation("ID"), InputMediaAnimation(b"gif")]}),
    _task(operation="edit_message_media", priority=1, media=InputMediaAnimation(b"gif")),
], ids=["gif", "in-a-message", "in-an-edit", "replacing-a-file"])
def test_retry_after_on_gifs_cools_down_only_gifs_but_in_every_chat(
    monkeypatch: pytest.MonkeyPatch, refused: QueuedCall,
) -> None:
    manager = _manager()
    monkeypatch.setattr("efb_telegram_master.bot_manager.time.monotonic", _now)
    main = SenderSelection(manager._bot, None)
    gif, gif_elsewhere = (_task(operation="send_animation", row_id=2, chat_id=chat_id) for chat_id in (100, 200))

    manager.record_queued_failure(refused, telegram.error.RetryAfter(300), main)
    manager.record_queued_failure(gif_elsewhere, telegram.error.RetryAfter(20), main)

    for row in (refused, gif, gif_elsewhere):
        assert manager.select_sender(row, _now()).retry_at == _now() + 300
    for operation in ("send_message", "send_photo", "edit_message_text"):
        assert manager.select_sender(_task(operation=operation, row_id=3), _now()).selection is not None
    assert manager._cooldown_snapshot() == {"main": 300.0, "auxiliary": 0.0}


@pytest.mark.parametrize("files", [
    {}, {RICH_MEDIA_KEY: [InputMediaPhoto(b"photo")]}, {RICH_MEDIA_KEY: [InputMediaAnimation("ID")]},
], ids=["text", "picture-in-a-text", "gif-by-its-file-id"])
def test_other_retry_after_still_cools_down_the_whole_chat(monkeypatch: pytest.MonkeyPatch, files: dict) -> None:
    manager = _manager()
    monkeypatch.setattr("efb_telegram_master.bot_manager.time.monotonic", _now)
    main = SenderSelection(manager._bot, None)

    manager.record_queued_failure(_task(operation="send_message", **files), telegram.error.RetryAfter(20), main)

    for operation in ("send_message", "send_animation", "send_photo"):
        assert manager.select_sender(_task(operation=operation), _now()).retry_at == _now() + 20
    assert manager.select_sender(_task(operation="send_animation", chat_id=200), _now()).selection is not None


def test_a_low_row_takes_no_senders_last_sends_and_the_preferred_one_later() -> None:
    first, preferred = AuxiliaryBot.__new__(AuxiliaryBot), AuxiliaryBot.__new__(AuxiliaryBot)
    for bot_id, auxiliary in ((10, first), (20, preferred)):
        auxiliary.bot_id, auxiliary.bot, auxiliary.disabled = bot_id, object(), False
        auxiliary.check_membership_tri = lambda _chat_id: True
        auxiliary._rate_limiter = SlidingWindowRateLimiter(clock=lambda: 0.0)
    manager = _manager(first, preferred)
    manager._rate_limiter = SlidingWindowRateLimiter(clock=lambda: 0.0)
    manager.bot_pool.record_successful_auxiliary_send("slave", 20)
    text, low = (_task(operation="send_message", slave_id="slave", priority=priority) for priority in (0, -1))

    def chosen(row: QueuedCall) -> str | None:
        selection = manager.select_sender(row, 0.0).selection
        return selection.sender_bot_id or "main" if selection else None

    def send(row: QueuedCall, times: int) -> None:
        for _ in range(times):
            selection = manager.select_sender(row, 0.0).selection
            assert manager.acquire_sender_limits(selection, 100)
            manager.record_queued_success(row, None, selection)

    assert (chosen(text), chosen(low)) == ("20", "10")
    send(low, 12)
    assert (chosen(text), chosen(low)) == ("20", "20")
    send(low, 12)
    assert (chosen(text), chosen(low)) == ("20", "main")
    send(low, 12)
    assert (chosen(text), chosen(low)) == ("20", None)
    assert chosen(replace(low, overdue=True)) == "10"


def test_animation_row_with_retry_after_goes_to_a_free_auxiliary_sender(monkeypatch: pytest.MonkeyPatch) -> None:
    auxiliary = _auxiliary(10)
    manager = _manager(auxiliary)
    monkeypatch.setattr("efb_telegram_master.bot_manager.time.monotonic", _now)
    task = _task(operation="send_animation")

    manager.record_queued_failure(task, telegram.error.RetryAfter(20), SenderSelection(manager._bot, None))

    result = manager.select_sender(task, _now())
    assert result.selection is not None
    assert result.selection.sender_bot_id == "10"


@pytest.mark.parametrize("wait, later, row, other, sender", [
    (8, 8, {}, {}, "10"),
    (8, 600, {}, {}, None),
    (9, 9, {}, {}, None),
    (8, 8, {}, {"membership": False}, None),
    (8, 8, {}, {"delay": 5.0}, None),
    (8, 8, {"required_sender_bot_id": "__main__"}, {}, None),
    (8, 8, {"operation": "send_photo"}, {}, None),
    (8, 8, {"operation": "send_message"}, {}, None),
], ids=["next-gif", "ten-minutes-later", "limit", "alone-in-the-chat", "other-bot-busy", "reply", "photo", "text"])
def test_a_failed_gif_makes_the_bot_the_last_choice_for_gifs(
    monkeypatch: pytest.MonkeyPatch, wait: int, later: int, row: dict, other: dict, sender: str | None,
) -> None:
    manager = _manager(_auxiliary(10, **other))
    monkeypatch.setattr("efb_telegram_master.bot_manager.time.monotonic", _now)
    gif = {"operation": "send_animation"}

    manager.record_queued_failure(_task(**gif), telegram.error.RetryAfter(wait), SenderSelection(manager._bot, None))

    selection = manager.select_sender(_task(row_id=2, chat_id=200, **{**gif, **row}), _now() + later).selection
    assert selection is not None and selection.sender_bot_id == sender


def test_a_failed_gif_moves_gifs_away_from_the_preferred_bot_but_no_low_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    auxiliary = _auxiliary(10)
    manager = _manager(auxiliary)
    manager.bot_pool.record_successful_auxiliary_send("slave", 10)
    monkeypatch.setattr("efb_telegram_master.bot_manager.time.monotonic", _now)
    gif, low = (_task(operation="send_animation", slave_id="slave", priority=priority) for priority in (0, -1))

    manager.record_queued_failure(gif, telegram.error.RetryAfter(8), SenderSelection(auxiliary.bot, "10"))

    assert [manager.select_sender(row, _now() + 8).selection.sender_bot_id for row in (gif, low)] == [None, "10"]


@pytest.mark.parametrize("operation", ["send_photo", "send_message"])
def test_a_short_wait_on_anything_else_leaves_the_order_for_gifs(
    monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    manager = _manager(_auxiliary(10))
    monkeypatch.setattr("efb_telegram_master.bot_manager.time.monotonic", _now)

    manager.record_queued_failure(
        _task(operation=operation), telegram.error.RetryAfter(8), SenderSelection(manager._bot, None))

    selection = manager.select_sender(_task(row_id=2, operation="send_animation"), _now() + 8).selection
    assert selection is not None and selection.sender_bot_id is None
