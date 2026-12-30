"""A sticker is sent beside the texts: it parts them only where it stands in the chat."""
# ruff: noqa: F811 (the fixtures from other modules)
import datetime
from types import SimpleNamespace

import pytest
from ehforwarderbot import MsgType
from telegram import Chat, Message, Sticker

from efb_telegram_master.bot_pool import BotPool
from efb_telegram_master.db import MsgLog
from efb_telegram_master.qq_sticker import VENDOR_KEY
from efb_telegram_master.slave_message import SlaveMessageProcessor
from tests.unit.test_live_aggregate_runtime import append, complete, runtime  # noqa: F401
from tests.unit.test_live_aggregate_source import drain, processor, send_picture
from tests.unit.test_message_parts import message_of
from tests.unit.test_sender_selection import Limiter, _auxiliary


@pytest.fixture
def chat(runtime):
    """The processor of a chat with text aggregation, where a sticker is a message like the others."""
    runtime.channel.flag.config.update(text_aggregation=True, text_aggregation_window_seconds=0)
    transport = runtime.transport

    def send_sticker(chat_id, sticker, **_):
        number = len(transport.messages) + 1
        transport.messages[number] = Message(
            number, datetime.datetime.now().astimezone(), Chat(chat_id, "supergroup"),
            sticker=Sticker(sticker, "unique", "regular", 512, 512, False, False))
        return transport.messages[number]

    transport.send_sticker = send_sticker
    runtime.channel.qq_stickers = SimpleNamespace(
        sticker=lambda file, name, shop_id: "file-id", is_making=lambda sticker: False)
    return processor(runtime)


def text(chat, uid):
    chat.send_message(message_of(uid, uid))


def sticker(chat):
    chat.send_message(message_of("sticker", "s.png", **{VENDOR_KEY: True}))


def shown(runtime):
    """The source messages in each Telegram message, in the order of the chat."""
    logs = sorted(MsgLog.select(), key=lambda log: int(log.master_msg_id.rsplit(".", 1)[1]))
    return [[child["source_id"] for child in log.aggregate["children"]] if log.aggregate else log.slave_message_id
            for log in logs]


def test_texts_around_a_sticker_that_is_not_sent_yet_share_a_message(runtime, chat):
    text(chat, "one")
    complete(runtime)
    sticker(chat)
    text(chat, "two")
    text(chat, "three")
    drain(runtime)
    assert shown(runtime) == [["one", "two", "three"], "sticker"]


@pytest.mark.parametrize("queued_before", [True, False])
def test_a_text_after_a_sent_sticker_stands_below_it(runtime, chat, queued_before):
    text(chat, "one")
    complete(runtime)
    sticker(chat)
    if queued_before:  # The text came first, but the sticker is sent before it.
        later, runtime.live_aggregation.deadline = runtime.live_aggregation.deadline, lambda row: (
            float("inf") if row.priority >= 0 else None)
        text(chat, "two")
        complete(runtime)
        runtime.live_aggregation.deadline = later
    else:
        drain(runtime)
        text(chat, "two")
    text(chat, "three")
    drain(runtime)
    text(chat, "four")
    drain(runtime)
    assert shown(runtime) == [["one"], "sticker", ["two", "three", "four"]]


@pytest.mark.parametrize("sticker_is_sent", [True, False])
def test_a_text_joins_the_photo_unless_a_sticker_stands_between(runtime, chat, sticker_is_sent):
    send_picture(runtime, chat, "photo")
    complete(runtime)
    sticker(chat)
    if sticker_is_sent:
        drain(runtime)
    text(chat, "text")
    drain(runtime)
    assert shown(runtime) == (["photo", "sticker", ["text"]] if sticker_is_sent else [["photo", "text"], "sticker"])


@pytest.fixture
def send_large_file(runtime, chat, monkeypatch, tmp_path):
    monkeypatch.setattr(SlaveMessageProcessor, "LOW_FILE_BYTES", 1)
    runtime.transport.send_document = lambda chat_id, document, caption, **_: runtime.transport.send_sticker(chat_id, "f")
    path = tmp_path / "a.bin"
    path.write_bytes(b"content")

    def send():
        message = message_of("file", "text")
        message.type, message.text, message.filename, message.mime = MsgType.File, "", "a.bin", "application/octet-stream"
        message.path = path
        with path.open("rb") as message.file:
            chat.send_message(message)

    return send


def test_a_large_file_parts_texts_only_where_it_stands(runtime, chat, send_large_file):
    text(chat, "one")
    complete(runtime)
    send_large_file()
    text(chat, "two")
    drain(runtime)
    assert shown(runtime) == [["one", "two"], "file"]


@pytest.mark.parametrize("file_is_sent", [True, False])
def test_a_picture_posted_again_after_a_large_file_is_shown(runtime, chat, send_large_file, file_is_sent):
    send_picture(runtime, chat, "picture")
    complete(runtime)
    send_large_file()
    if file_is_sent:
        drain(runtime)
    send_picture(runtime, chat, "again")
    drain(runtime)
    assert [call[0] for call in runtime.transport.calls].count("send_photo") == 2
    assert sorted(shown(runtime)) == ["again", "file", "picture"]


def test_the_bot_of_a_message_adds_to_it_while_it_can(runtime):
    """After the preferred bot had to rest once, the main bot's message goes on by the main bot."""
    preferred = _auxiliary(700)
    preferred.bot = runtime.transport
    runtime._rate_limiter, runtime.me = Limiter(), None
    runtime.bot_pool = BotPool([preferred], runtime)
    runtime.select_sender = super(type(runtime), runtime).select_sender
    key, _ = append(runtime, "one", 1)
    runtime.bot_pool.record_successful_auxiliary_send(key[0], 700)
    preferred.peek_delay.return_value = 60.0
    complete(runtime)
    preferred.peek_delay.return_value = 0.0
    append(runtime, "two", 2)
    complete(runtime)
    assert shown(runtime) == [["one", "two"]]
    runtime._rate_limiter.delay = 60.0  # The main bot has to rest: nobody waits for it.
    append(runtime, "three", 3)
    complete(runtime)
    assert shown(runtime) == [["one", "two"], ["three"]]
    assert [log.sender_bot_id for log in MsgLog.select().order_by(MsgLog.master_msg_id)] == [None, "700"]
