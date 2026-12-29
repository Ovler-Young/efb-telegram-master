"""A reply whose slave quotes the answered message in the text goes out as a Telegram reply to it."""
import inspect
import re

import pytest
from ehforwarderbot import MsgType

from efb_telegram_master.db import MsgLog
from efb_telegram_master.queued_log import MESSAGE_PART_VENDOR_KEY, QUOTED_HEAD_VENDOR_KEY, REPLY_TO_VENDOR_KEY
from tests.unit.test_live_aggregate_members import handler  # noqa: F401
from tests.unit.test_live_aggregate_runtime import runtime  # noqa: F401
from tests.unit.test_live_aggregate_source import drain, processor
from tests.unit.test_message_parts import body, message_of, send, shown  # noqa: F401

HEAD = "「Bob：[Image]」\n- - -\n"


@pytest.fixture
def replies(runtime, shown):  # noqa: F811
    """The message each new Telegram message replies to, by ID."""
    answered: dict[int, int] = {}
    runtime.channel.flag.config["text_aggregation"] = True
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


def reply(slave_messages, uid, text, answered="o"):
    message = message_of(uid, HEAD + text, **{REPLY_TO_VENDOR_KEY: answered, QUOTED_HEAD_VENDOR_KEY: len(HEAD)})
    slave_messages.send_message(message)


def send_reply_parts(slave_messages, uid, *contents, answered="o"):
    def mark(message):
        message.vendor_specific[REPLY_TO_VENDOR_KEY] = answered
        if message.vendor_specific[MESSAGE_PART_VENDOR_KEY]["number"] == 1:
            message.vendor_specific[QUOTED_HEAD_VENDOR_KEY] = len(HEAD)

    send(slave_messages, uid, HEAD + contents[0], *contents[1:], adapt=mark)


def plain(messages):
    return [re.sub("<code>.*?</code>(\n|<br/>)?", "", message).replace("Alice: ", "").replace("Alice:\n", "") for message in messages]


def test_a_reply_is_a_message_of_its_own_that_replies_and_takes_no_later_ones(runtime, shown, replies):  # noqa: F811
    slave_messages = processor(runtime)
    slave_messages.send_message(message_of("o", "question"))
    drain(runtime)
    reply(slave_messages, "r", "yes")
    slave_messages.send_message(message_of("n", "next"))
    drain(runtime)
    assert plain(shown.values())[1:] == ["yes", "next"]
    assert replies == {2: 1}
    assert MsgLog.get(MsgLog.slave_message_id == "r").text == "yes"
    reply(slave_messages, "r", "yes")  # QQ hands the same message over again.
    drain(runtime)
    assert len(shown) == 3


def test_a_reply_to_a_message_that_is_not_here_keeps_its_quote(runtime, shown, replies):  # noqa: F811
    slave_messages = processor(runtime)
    reply(slave_messages, "r", "yes", answered="gone")
    drain(runtime)
    assert plain(shown.values()) == [HEAD + "yes"]
    assert not replies


def test_the_quote_stays_where_the_answered_message_shares_its_telegram_message(runtime, shown, replies):  # noqa: F811
    slave_messages = processor(runtime)
    for uid, text in (("o", "first"), ("p", "second")):
        slave_messages.send_message(message_of(uid, text))
    drain(runtime)
    assert len(shown) == 1
    reply(slave_messages, "r", "yes")
    drain(runtime)
    assert plain(shown.values())[1:] == [HEAD + "yes"]
    assert replies == {2: 1}


@pytest.mark.parametrize("contents, expected", [
    (("", "a.png"), "photo a.png: "),
    (("look", "a.png"), "photo a.png: look"),
])
def test_a_reply_in_parts_replies_as_one_message_that_can_be_answered(
        runtime, shown, replies, contents, expected):  # noqa: F811
    slave_messages = processor(runtime)
    slave_messages.send_message(message_of("o", "question"))
    drain(runtime)
    send_reply_parts(slave_messages, "r", *contents)
    drain(runtime)
    assert [body(message).replace("Alice: ", "") for message in shown.values()][1].startswith(expected)
    assert "Bob" not in shown[2]
    assert replies == {2: 1}
    send_reply_parts(slave_messages, "r", *contents)
    drain(runtime)
    assert len(shown) == 2
    reply(slave_messages, "s", "and this", answered="r")
    drain(runtime)
    assert replies == {2: 1, 3: 2}


def test_a_sticker_after_a_quote_replies_itself(runtime, shown, replies):  # noqa: F811
    slave_messages = processor(runtime)
    slave_messages.send_message(message_of("o", "question"))
    drain(runtime)
    send_reply_parts(slave_messages, "r", "", "sticker a.png")
    drain(runtime)
    assert list(shown.values())[1:] == ["a sticker"]
    assert replies == {2: 1}
    assert MsgLog.get(MsgLog.slave_message_id == "r").msg_type != MsgType.Text.name
