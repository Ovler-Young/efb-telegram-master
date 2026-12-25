import threading
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from efb_telegram_master.chat_binding import ChatBindingManager
from efb_telegram_master.outbound import (
    QUEUED_OPERATIONS,
    QueueEnqueueError,
    QueueRequest,
)
from efb_telegram_master.rate_limiter import SlidingWindowRateLimiter
from tests.unit.test_live_aggregate import bare_manager


def _manager_with_adapter_stubs():
    manager = bare_manager()
    manager._bot = Mock()
    manager._cleanup_tls = SimpleNamespace(pending_cleanup=[])
    manager._bot_chat_state_lock = threading.Lock()
    manager._bot_chat_disabled_until = {}
    manager._rate_limiter = SlidingWindowRateLimiter()
    delivered = Future()
    delivered.set_result("delivered")
    manager._enqueue_requests = Mock(return_value=("1", delivered))
    return manager


@pytest.mark.parametrize(
    "operation",
    sorted(QUEUED_OPERATIONS - {
        "delete_message", "edit_message_reply_markup",
        "send_location", "send_venue", "create_forum_topic", "edit_forum_topic",
        "reopen_forum_topic", "set_chat_title", "set_chat_photo", "pin_chat_message",
        "set_chat_description",
    }),
)
def test_closed_operations_enqueue_through_the_public_adapter(operation):
    manager = _manager_with_adapter_stubs()

    assert getattr(manager, operation)(chat_id=100).message == "delivered"

    manager._enqueue_requests.assert_called_once()
    assert manager._enqueue_requests.call_args.args[0][0].operation == operation


def test_delete_message_enqueues_with_a_required_sender():
    manager = _manager_with_adapter_stubs()

    manager.delete_message(100, 42, _sender_bot_id="aux-1")

    manager._enqueue_requests.assert_called_once_with([QueueRequest(
        "delete_message", (100, 42), {"_send_mode": "blocking", "_required_sender_bot_id": "aux-1"})])


def test_queued_wrapper_rejects_an_unknown_send_mode_before_enqueue():
    manager = _manager_with_adapter_stubs()

    with pytest.raises(QueueEnqueueError):
        manager.send_message(chat_id=100, text="message", _send_mode="later")

    manager._enqueue_requests.assert_not_called()


@pytest.mark.parametrize(
    ("operation", "arguments"),
    [
        ("edit_message_reply_markup", (100,)),
        ("send_location", (100, 1.0, 2.0)),
        ("send_venue", (100, 1.0, 2.0, "title", "address")),
        ("create_forum_topic", (100, "topic")),
        ("edit_forum_topic", (100, 1)),
        ("reopen_forum_topic", (100, 1)),
        ("set_chat_title", (100, "title")),
        ("set_chat_photo", (100, object())),
        ("pin_chat_message", (100, 1)),
        ("set_chat_description", (100, "description")),
    ],
)
def test_chat_mutations_enqueue_with_the_main_sender(operation, arguments):
    manager = _manager_with_adapter_stubs()

    assert getattr(manager, operation)(*arguments) == "delivered"

    manager._enqueue_requests.assert_called_once_with([QueueRequest(
        operation, arguments, {"_send_mode": "blocking", "_required_sender_bot_id": "__main__"})])


@pytest.mark.parametrize("mode", ["blocking", "low"])
def test_only_a_low_send_leaves_the_queue_when_its_caller_stops_waiting(monkeypatch, mode):
    manager = _manager_with_adapter_stubs()
    monkeypatch.setattr(type(manager), "BLOCKING_SEND_TIMEOUT", 0)
    manager._enqueue_requests.return_value = ("7", Future())
    manager._withdraw_row = Mock()

    with pytest.raises(RuntimeError, match="chat 100 timed out"):
        manager.edit_message_text(chat_id=100, message_id=5, text="text", _send_mode=mode)

    assert manager._withdraw_row.call_args_list == ([call(7)] if mode == "low" else [])


@pytest.mark.parametrize("private", [{}, {"_send_mode": "eventual", "_slave_id": "slave"}])
def test_a_refused_send_deletes_its_temporary_files(tmp_path, private):
    manager = _manager_with_adapter_stubs()
    temporary = tmp_path / "picture"
    temporary.write_bytes(b"picture")
    manager._cleanup_tls.pending_cleanup = [str(temporary)]
    manager._enqueue_requests.side_effect = QueueEnqueueError("full")

    with pytest.raises(QueueEnqueueError):
        manager.send_photo(100, temporary, **private)

    assert not temporary.exists() and not manager._cleanup_tls.pending_cleanup


def test_the_forum_limit_warning_comes_from_the_main_bot_and_is_not_waited_for():
    manager = _manager_with_adapter_stubs()
    manager._enqueue_requests.return_value = ("7", None)
    binding = object.__new__(ChatBindingManager)
    binding.bot, binding.db, binding.logger = manager, Mock(), Mock()
    binding.channel = SimpleNamespace(channel_id="master", config={"admins": [42]}, _=str)
    binding._forum_limit_warned_lock, binding._forum_limit_warned = threading.Lock(), set()

    binding.warn_forum_limit(-100, binding.FORUM_RELINK_THRESHOLD)
    binding.warn_forum_limit(-100, binding.FORUM_RELINK_THRESHOLD)

    [[[request]]] = [entry.args for entry in manager._enqueue_requests.call_args_list]
    assert (request.operation, request.args[0]) == ("send_message", 42)
    assert request.kwargs == {"_send_mode": "eventual", "_required_sender_bot_id": "__main__"}


def test_send_chat_action_is_direct_and_preserves_thread_id_without_mutating_caller_kwargs():
    manager = _manager_with_adapter_stubs()
    manager._bot.send_chat_action.return_value = True
    kwargs = {"message_thread_id": 7, "api_kwargs": {"keep": "value"}}

    assert manager.send_chat_action(100, "typing", **kwargs) is True

    assert kwargs == {"message_thread_id": 7, "api_kwargs": {"keep": "value"}}
    manager._bot.send_chat_action.assert_called_once_with(
        100, "typing", api_kwargs={"keep": "value", "message_thread_id": 7}
    )
    manager._enqueue_requests.assert_not_called()
    assert "send_chat_action" not in QUEUED_OPERATIONS


def test_chat_actions_stop_before_the_local_per_chat_budget_is_exhausted():
    manager = _manager_with_adapter_stubs()
    manager._bot.send_chat_action.return_value = True

    for _ in range(18):
        assert manager.send_chat_action(chat_id=100, action="typing") is True

    assert manager.send_chat_action(chat_id=100, action="typing") is False
    assert manager._bot.send_chat_action.call_count == 18


def test_callbacks_and_read_operations_remain_direct():
    manager = _manager_with_adapter_stubs()
    manager._bot.answer_callback_query.return_value = True
    manager._bot.get_me.return_value = "bot"

    assert manager.answer_callback_query("query-id") is True
    assert manager.get_me() == "bot"

    manager._enqueue_requests.assert_not_called()
    manager._bot.answer_callback_query.assert_called_once_with("query-id")
    manager._bot.get_me.assert_called_once_with()
