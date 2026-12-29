"""A reply that its slave quotes by hand goes out as a Telegram reply, with the quote only where it is needed."""
import datetime
import inspect
import re
import time
from types import SimpleNamespace

import pytest
from ehforwarderbot.message import Substitutions
from telegram import Chat, Message, PhotoSize
from telegram.error import RetryAfter

from efb_telegram_master.db import MsgLog
from efb_telegram_master.outbound import SenderSelection, SenderSelectionResult
from efb_telegram_master.queued_log import MESSAGE_PART_VENDOR_KEY, QUOTE_VENDOR_KEY, REPLY_TO_VENDOR_KEY
from tests.unit.test_live_aggregate_members import handler  # noqa: F401
from tests.unit.test_live_aggregate_runtime import runtime  # noqa: F401
from tests.unit.test_live_aggregate_source import drain, processor, remove
from tests.unit.test_message_parts import body, change, message_of, send, shown  # noqa: F401

QUOTE = "「Bob：[Image]」\n- - -\n"
SENT = "blueset.telegram.sent_time"


@pytest.fixture
def replies(runtime, shown):  # noqa: F811
    """The message each new Telegram message replies to, by ID."""
    answered: dict[int, int] = {}
    runtime.channel.flag.config["text_aggregation"] = True

    def send_photo(chat_id, photo, **kwargs):  # Numbered with the other messages, unlike the fake of ``shown``.
        message_id = max(shown, default=0) + 1
        shown[message_id] = f"photo {getattr(photo, 'filename', photo)}: {kwargs.get('caption') or ''}"
        picture = PhotoSize(f"id {message_id}", "u", 1, 1)
        return Message(message_id, datetime.datetime.now().astimezone(), Chat(-100, "supergroup"), photo=[picture])

    send_photo.__signature__ = inspect.signature(runtime.transport.send_photo)
    runtime.transport.send_photo = send_photo
    for name in ("send_message", "send_photo", "send_sticker", "do_api_request"):
        def record(*args, call=getattr(runtime.transport, name), **kwargs):
            request = kwargs.get("api_kwargs", kwargs)
            result = call(*args, **kwargs)
            reply = request.get("reply_parameters")
            if reply or request.get("reply_to_message_id"):
                answered[max(shown)] = reply["message_id"] if reply else request["reply_to_message_id"]
            return result
        # The queue reads the arguments of a call from the method's signature.
        record.__signature__ = inspect.signature(getattr(runtime.transport, name))
        setattr(runtime.transport, name, record)
    return answered


def reply_of(uid, text, answered="o"):
    return message_of(uid, text, **{REPLY_TO_VENDOR_KEY: answered, QUOTE_VENDOR_KEY: QUOTE})


def reply(slave_messages, uid, text, answered="o"):
    slave_messages.send_message(reply_of(uid, text, answered))


def send_reply_parts(slave_messages, uid, *contents, answered="o", adapt=lambda message: None):
    def mark(message):
        message.vendor_specific[REPLY_TO_VENDOR_KEY] = answered
        if message.vendor_specific[MESSAGE_PART_VENDOR_KEY]["number"] == 1:
            message.vendor_specific[QUOTE_VENDOR_KEY] = QUOTE
        adapt(message)

    send(slave_messages, uid, *contents, adapt=mark)


def plain(message):
    return body(re.sub("<code>[\\d: -]+</code>(\n|<br/>)?", "TIME", message)).replace(
        "Alice: TIME", "").replace("Alice:\n", "")


def question(slave_messages, runtime, content="question"):
    slave_messages.send_message(message_of("o", content))
    drain(runtime)


def test_a_reply_is_a_message_of_its_own_that_replies_and_takes_no_later_ones(runtime, shown, replies):  # noqa: F811
    slave_messages = processor(runtime)
    question(slave_messages, runtime)
    reply(slave_messages, "r", "yes")
    slave_messages.send_message(message_of("n", "next"))
    drain(runtime)
    assert [plain(message) for message in shown.values()][1:] == ["yes", "next"]
    assert replies == {2: 1}
    assert MsgLog.get(MsgLog.slave_message_id == "r").text == "yes"
    reply(slave_messages, "r", "yes")  # QQ hands the same message over again.
    drain(runtime)
    assert len(shown) == 3


def test_a_reply_to_a_message_that_is_not_here_is_quoted_and_delivered_once(runtime, shown, replies):  # noqa: F811
    slave_messages = processor(runtime)
    message = reply_of("r", "@me 🙂", answered="o")
    message.substitutions = Substitutions({(0, 3): message.chat.self})
    message.vendor_specific["blueset.telegram.custom_emoji"] = [(4, 5, "7")]
    slave_messages.send_message(message)
    assert message.text == QUOTE + "@me 🙂"
    assert [message.text[start:end] for start, end in message.substitutions] == ["@me"]
    start, end, _ = message.vendor_specific["blueset.telegram.custom_emoji"][0]
    assert message.text[start:end] == "🙂"
    drain(runtime)
    assert not replies
    question(slave_messages, runtime)  # It arrives late, and QQ hands the reply over again.
    delivered = dict(shown)
    reply(slave_messages, "r", "@me 🙂")
    drain(runtime)
    assert shown == delivered


@pytest.mark.parametrize("content", ["yes", "a.png"])
def test_a_reply_that_comes_again_after_its_answered_message_is_not_sent_again(
        runtime, shown, replies, content):  # noqa: F811
    runtime.channel.flag.config["text_aggregation"] = False
    slave_messages = processor(runtime)
    reply(slave_messages, "r", content)
    drain(runtime)
    question(slave_messages, runtime)
    delivered = dict(shown)
    reply(slave_messages, "r", content)
    drain(runtime)
    assert shown == delivered


def test_a_text_that_a_middleware_changed_arrives_whole(runtime, shown, replies):  # noqa: F811
    slave_messages = processor(runtime)
    question(slave_messages, runtime, "https://b23.tv/AbCdEfG")
    message = reply_of("r", "do NOT come before eight")
    message.vendor_specific[QUOTE_VENDOR_KEY] = "「Bob：https://b23.tv/AbCdEfG」\n- - -\n"  # The text's links got longer.
    slave_messages.send_message(message)
    drain(runtime)
    assert plain(shown[2]) == "do NOT come before eight"


def test_the_quote_is_there_where_the_answered_message_shares_its_telegram_message(
        runtime, shown, replies):  # noqa: F811
    slave_messages = processor(runtime)
    for uid, text in (("o", "first"), ("p", "second")):
        slave_messages.send_message(message_of(uid, text))
    drain(runtime)
    assert len(shown) == 1
    reply(slave_messages, "r", "yes")
    drain(runtime)
    assert plain(shown[2]) == QUOTE + "yes"
    assert replies == {2: 1}


def test_the_quote_is_there_where_a_queued_message_will_share_the_answered_one(runtime, shown, replies):  # noqa: F811
    slave_messages = processor(runtime)
    question(slave_messages, runtime, "first")
    slave_messages.send_message(message_of("p", "second"))  # It joins "first" by an edit that waits in the queue.
    reply(slave_messages, "r", "yes")
    drain(runtime)
    assert "second" in shown[1]
    assert plain(shown[2]) == QUOTE + "yes"
    assert replies == {2: 1}


@pytest.mark.parametrize("in_parts", [False, True])
def test_a_photo_that_was_about_to_be_replaced_stays_and_is_replied_to(
        runtime, shown, replies, in_parts):  # noqa: F811
    slave_messages = processor(runtime)

    def picture(uid, name):
        slave_messages.send_message(message_of(uid, name, **{SENT: time.time()}))

    picture("o", "a.png")
    drain(runtime)
    picture("p", "b.png")  # It replaces the photo with a message of both.
    if in_parts:
        send_reply_parts(slave_messages, "r", "look", "c.png")
    else:
        reply(slave_messages, "r", "look")
    drain(runtime)
    drain(runtime)
    photo = MsgLog.get(MsgLog.master_msg_id == "-100.1")
    assert (photo.slave_message_id, photo.aggregate) == ("o", None)  # Not replaced by one with "p" too.
    ((answer, answered),) = replies.items()
    assert answered == 1
    assert "look" in shown[answer] and "Bob" not in shown[answer]


@pytest.mark.parametrize("contents, expected", [
    (("a.png",), "photo a.png: "),
    (("look", "a.png"), "photo a.png: look"),
])
def test_a_reply_in_parts_replies_as_one_message_that_can_be_answered(
        runtime, shown, replies, contents, expected):  # noqa: F811
    slave_messages = processor(runtime)
    question(slave_messages, runtime)
    send_reply_parts(slave_messages, "r", *contents)
    drain(runtime)
    assert plain(shown[2]).startswith(expected)
    assert "Bob" not in shown[2]
    assert replies == {2: 1}
    send_reply_parts(slave_messages, "r", *contents)
    drain(runtime)
    assert len(shown) == 2
    reply(slave_messages, "s", "and this", answered="r")
    drain(runtime)
    assert replies == {2: 1, 3: 2}


@pytest.mark.parametrize("answered", ["o", "gone"])
def test_a_recalled_reply_of_a_picture_and_a_text_is_struck_through(runtime, shown, replies, answered):  # noqa: F811
    slave_messages = processor(runtime)
    question(slave_messages, runtime)
    send_reply_parts(slave_messages, "r", "a.png", "tail text", answered=answered)
    drain(runtime)
    remove(slave_messages, "r")
    drain(runtime)
    drain(runtime)
    assert "<s>tail text</s>" in shown[2]


@pytest.mark.parametrize("answered", ["o", "gone"])
def test_a_picture_that_was_missing_from_a_reply_is_filled_in(runtime, shown, replies, answered):  # noqa: F811
    slave_messages = processor(runtime)
    question(slave_messages, runtime)
    send_reply_parts(slave_messages, "r", "[Image download failed]", "tail text", answered=answered)
    drain(runtime)
    assert ("Bob" in shown[2]) == (answered == "gone")
    change(slave_messages, "r", "b.png", lambda message: message.vendor_specific.update(qqimg_fill=True))
    drain(runtime)
    assert "b.png" in shown[2] and "tail text" in shown[2] and "failed" not in shown[2]
    assert ("Bob" in shown[2]) == (answered == "gone")


def test_a_sticker_replies_itself(runtime, shown, replies):  # noqa: F811
    slave_messages = processor(runtime)
    question(slave_messages, runtime)
    message = reply_of("r", "a.png")
    message.vendor_specific["blueset.telegram.qq_sticker"] = True
    slave_messages.send_message(message)
    drain(runtime)
    assert shown[2] == "a sticker"
    assert replies == {2: 1}


@pytest.mark.parametrize("available", [True, False])
@pytest.mark.parametrize("in_parts", [False, True])
def test_a_reply_goes_by_the_bot_that_posted_the_answered_message(
        runtime, shown, replies, available, in_parts):  # noqa: F811
    runtime.channel.flag.config["text_aggregation"] = False
    slave_messages = processor(runtime)
    question(slave_messages, runtime)
    MsgLog.update(sender_bot_id="777").execute()
    if available:
        auxiliary = SimpleNamespace(disabled=False, check_membership_tri=lambda chat_id: True)
        runtime.bot_pool = SimpleNamespace(get_bot_by_id=lambda bot_id: auxiliary)
    if in_parts:
        send_reply_parts(slave_messages, "r", "look", "a.png")
    else:
        reply(slave_messages, "r", "yes")
    rows = runtime._outbound_queue.connection.execute("SELECT required_sender_bot_id FROM outbound_queue").fetchall()
    assert [tuple(row) for row in rows] == [("777" if available else None,)]
    if not available:  # No other bot can reply to it, so the quote says what is answered.
        drain(runtime)
        assert "Bob" in shown[2]
        assert not replies


def test_a_reply_in_parts_keeps_its_bot_for_the_next_try(runtime, shown, replies):  # noqa: F811
    slave_messages = processor(runtime)
    question(slave_messages, runtime)
    MsgLog.update(sender_bot_id="777").execute()
    auxiliary = SimpleNamespace(disabled=False, check_membership_tri=lambda chat_id: True)
    runtime.bot_pool = SimpleNamespace(get_bot_by_id=lambda bot_id: auxiliary)
    runtime.select_sender = lambda row, now: SenderSelectionResult(
        selection=SenderSelection(runtime.transport, row.required_sender_bot_id))

    def flood_wait(*args, **kwargs):
        raise RetryAfter(0)

    flood_wait.__signature__ = inspect.signature(runtime.transport.do_api_request)
    runtime.transport.do_api_request = flood_wait
    send_reply_parts(slave_messages, "r", "look", "a.png")
    scheduler = runtime._outbound_scheduler
    scheduler.dispatch_once()
    for flight in list(scheduler.in_flight.values()):
        assert isinstance(flight.future.exception(timeout=2), RetryAfter)
    scheduler.harvest_completed()
    rows = runtime._outbound_queue.connection.execute("SELECT required_sender_bot_id FROM outbound_queue").fetchall()
    assert [tuple(row) for row in rows] == [("777",)]
