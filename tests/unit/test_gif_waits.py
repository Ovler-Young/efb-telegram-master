"""A wait for GIFs that Telegram asks of a bot holds back only GIFs, and only on that bot."""
import time
from types import SimpleNamespace

import pytest
from telegram.error import RetryAfter

from efb_telegram_master.bot_manager import TelegramBotManager
from efb_telegram_master.bot_pool import BotPool
from efb_telegram_master.outbound import OutboundQueueScheduler, QueueRequest
from tests.unit.test_delivery_uncertainty import ImmediateExecutor, delivered_message
from tests.unit.test_live_aggregate_runtime import runtime  # noqa: F401
from tests.unit.test_live_aggregate_source import processor, restart
from tests.unit.test_message_parts import send, shown  # noqa: F401
from tests.unit.test_picture_runs import SENT_TIME, post
from tests.unit.test_sender_selection import Limiter, _auxiliary
from tests.unit.test_unconfirmed_edits import _run


class Bot:
    """Telegram takes GIFs from it after ``wait_ends``; a refused try does not move that time."""

    edit_message_text = None  # An edit that adds GIFs goes through ``do_api_request``.

    def __init__(self, name, wait_ends, telegram, calls):
        self.name, self.wait_ends, self.telegram, self.calls = name, wait_ends, telegram, calls

    def send_message(self, chat_id, text, **kwargs):
        self.calls.append((self.name, "text"))
        return self.telegram.send_message(chat_id, text, **kwargs)

    def send_animation(self, chat_id, animation):
        self.take_gif()
        return delivered_message()

    def do_api_request(self, *args, **kwargs):
        self.take_gif()
        return self.telegram.do_api_request(*args, **kwargs)

    def take_gif(self):
        left = int(self.wait_ends - time.monotonic())
        self.calls.append((self.name, "refused" if left > 0 else "gif"))
        if left > 0:
            raise RetryAfter(left)


@pytest.fixture
def start(runtime, shown, monkeypatch):  # noqa: F811
    """Give the bridge its main bot and the bots 10 and 20, whose waits end at the given times. It is 1000 now."""
    clock, calls = SimpleNamespace(now=1000.0), []
    monkeypatch.setattr(time, "monotonic", lambda: clock.now)

    def start(main, *others):
        runtime._bot, runtime._rate_limiter = Bot("main", main, runtime.transport, calls), Limiter()
        auxiliaries = [_auxiliary(10), _auxiliary(20)]
        for auxiliary, wait_ends in zip(auxiliaries, others):
            auxiliary.bot = Bot(str(auxiliary.bot_id), wait_ends, runtime.transport, calls)
        runtime.bot_pool = BotPool(auxiliaries, runtime)
        runtime.select_sender = lambda row, now: TelegramBotManager.select_sender(runtime, row, now)
        runtime._outbound_scheduler = OutboundQueueScheduler(runtime._outbound_queue, runtime, ImmediateExecutor(), 1)
        return clock, calls

    return start


def queue(manager, operation, **kwargs):
    manager._outbound_queue.enqueue_many([QueueRequest(operation, (), kwargs)], lambda _: lambda chat_id, **_: None)


@pytest.mark.parametrize("restarted", [False, True])
def test_a_message_with_gifs_holds_back_no_text_and_goes_out_by_the_first_free_bot(
        runtime, start, shown, make_queue, restarted):  # noqa: F811
    clock, calls = start(1300, 1310, 1290)
    send(processor(runtime), "m", "one", "a.gif", "b.gif")
    _run(runtime, 6)
    refused = [("main", "refused"), ("10", "refused"), ("20", "refused")]
    assert calls == refused
    if restarted:
        restart(runtime, make_queue)
        runtime._bot_chat_disabled_until = {}  # The waits are not stored, so each bot is asked once more.
        _run(runtime, 6)
        assert calls == refused * 2
    calls.clear()

    queue(runtime, "send_message", chat_id=-100, message_thread_id=3, text="another topic")
    queue(runtime, "send_message", chat_id=-200, text="another chat")
    _run(runtime, 6)
    assert calls == [("main", "text")] * 2 and list(shown.values()) == ["another topic", "another chat"]

    clock.now = 1290.0
    _run(runtime, 6)
    assert calls[2:] == [("20", "gif")] and "[a.gif][b.gif]" in shown[3]
    assert not runtime._outbound_queue.has_waiting_rows() and not runtime._outbound_queue.gif_rows


def test_a_refused_low_gif_holds_up_no_other_low_message(runtime, start):  # noqa: F811
    clock, calls = start(1300, 1310, 1290)
    for uid in ("first", "second"):
        queue(runtime, "send_animation", chat_id=-100, animation=b"gif", _send_mode="low")
    queue(runtime, "send_message", chat_id=-100, text="a still", _send_mode="low")
    _run(runtime, 6)
    assert sorted(calls) == [("10", "refused"), ("10", "text"), ("20", "refused"), ("main", "refused")]
    clock.now = 1290.0
    _run(runtime, 6)
    assert calls[4:] == [("20", "gif")] * 2


def test_a_gif_in_another_chat_goes_to_a_bot_that_does_not_wait_for_gifs(runtime, start):  # noqa: F811
    _clock, calls = start(1300, 0, 0)
    send(processor(runtime), "m", "one", "a.gif", "b.gif")
    _run(runtime, 6)
    assert calls == [("main", "refused"), ("10", "gif")]
    queue(runtime, "send_animation", chat_id=-200, animation=b"gif")
    queue(runtime, "send_message", chat_id=-200, text="its next text")
    _run(runtime, 6)
    assert calls[2:] == [("10", "gif"), ("main", "text")]


@pytest.mark.parametrize("in_message", [False, True])
def test_after_a_failed_gif_another_bot_sends_the_next_ones_for_ten_minutes(runtime, start, in_message):  # noqa: F811
    clock, calls = start(1008, 0, 0)
    slave_messages = processor(runtime)

    def send_gif(uid, in_message):
        calls.clear()
        if in_message:
            send(slave_messages, uid, "one", "a.gif", "b.gif")
        else:
            queue(runtime, "send_animation", chat_id=-200, animation=b"gif")
        _run(runtime, 6)
        return calls[:]

    assert send_gif("m", in_message) == [("main", "refused"), ("10", "gif")]
    clock.now = 1008.0
    assert send_gif("n", True) == send_gif("", False) == [("10", "gif")]
    calls.clear()
    send(slave_messages, "p", "one", "a.png", "b.png")
    _run(runtime, 6)
    assert calls == [("main", "gif")]  # ``Bot`` notes every upload in a message as a GIF; these are pictures.
    clock.now = 1600.0
    assert send_gif("o", True) == send_gif("", False) == [("main", "gif")]


def test_a_gif_that_joins_a_message_keeps_the_bot_of_the_message(runtime, start, shown):  # noqa: F811
    clock, calls = start(0, 0, 0)
    slave_messages = processor(runtime)
    send(slave_messages, "m", "one", "a.gif", "b.gif",
         adapt=lambda message: message.vendor_specific.update({SENT_TIME: 1000}))
    _run(runtime, 6)
    runtime._bot.wait_ends = 1008
    queue(runtime, "send_animation", chat_id=-200, animation=b"gif")
    _run(runtime, 6)
    clock.now = 1008.0
    post(slave_messages, "n", 1, "c.gif")
    _run(runtime, 6)
    assert calls == [("main", "gif"), ("main", "refused"), ("10", "gif"), ("main", "gif")]
    assert len(shown) == 1 and "[c.gif]" in shown[1]


def test_a_message_whose_try_a_restart_interrupted_is_held_if_its_bot_is_gone(runtime, start, make_queue):  # noqa: F811
    _clock, calls = start(0, 0, 0)
    runtime._rate_limiter.delay = 1  # The main bot is at its limit, so another one sends the message.
    send(processor(runtime), "m", "one", "a.gif", "b.gif")
    runtime._outbound_scheduler.dispatch_once()  # Its answer is never read.
    restart(runtime, make_queue)
    runtime._rate_limiter.delay = 0
    runtime.bot_pool.get_bot_by_id("10").disabled = True
    _run(runtime, 6)
    assert calls == [("10", "gif")]
    assert runtime._outbound_queue.connection.execute("SELECT delivery_hold FROM outbound_queue").fetchall() == [
        ("aggregation_failed:RequiredSenderUnavailableError",)]
