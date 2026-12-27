"""Messages delivered late show when they were first sent."""

import datetime
import re

import pytest
from ehforwarderbot.chat import ChatNotificationState

from efb_telegram_master.custom_emoji import AuthorEmojiHeader, UserEmoji
from efb_telegram_master.db import MsgLog
from tests.unit.test_live_aggregate import source
from tests.unit.test_live_aggregate_runtime import complete, runtime  # noqa: F401
from tests.unit.test_live_aggregate_source import drain, processor, send_images
from tests.unit.test_message_parts import send as send_parts
from tests.unit.test_qq_sticker import mark_images, stickers  # noqa: F401

SENT = 1797413871  # 2026-12-16 17:37:51 in the default display time zone
FIRST = "<code>2026-12-16 17:37:51</code>"
SECOND = "<code>2026-12-16 17:38:51</code>"


def dated_processor(manager, times):
    """A processor whose messages carry the source time that ``times`` holds for their uid, if any."""
    handler = processor(manager)
    send = handler.send_message

    def send_dated(message):
        if message.uid in times:
            message.vendor_specific = {
                **(message.vendor_specific or {}), "blueset.telegram.source_time": times[message.uid]}
        return send(message)

    handler.send_message = send_dated
    return handler


def send_text(handler, uid, notification=ChatNotificationState.ALL):
    message = source(uid, f"text {uid}")
    message.chat.notification = notification
    message.chat.members.append(message.author)
    handler.send_message(message)


def test_merged_texts_show_their_own_date_and_a_live_text_only_its_time(runtime):  # noqa: F811
    runtime.channel.flag.config.update(text_aggregation=True, text_aggregation_window_seconds=0)
    handler = dated_processor(runtime, {"one": SENT, "two": SENT + 60})
    before = datetime.datetime.now()
    for uid in ("one", "two", "live"):
        send_text(handler, uid)
    complete(runtime)
    [(operation, _, text, _)] = runtime.transport.calls
    assert operation == "send_message"
    assert re.fullmatch(rf"Alice: {FIRST}\ntext one\n\nAlice: {SECOND}\ntext two\n\n"
                        r"Alice: <code>\d\d:\d\d:\d\d</code>\ntext live", text), text
    assert MsgLog.get().time >= before  # the message log keeps the time of delivery


def test_a_picture_and_the_text_that_joins_its_caption_show_their_dates(runtime):  # noqa: F811
    runtime.channel.flag.config["text_aggregation"] = True
    handler = dated_processor(runtime, {"photo": SENT, "text": SENT + 60})
    send_images(runtime, handler, ("photo", "Alice", "A.png"))
    send_text(handler, "text")
    complete(runtime)
    photo, joined = runtime.transport.calls
    assert photo[0] == "send_photo" and photo[2].startswith(f"Alice: {FIRST}\n")
    assert joined[0] == "edit_message_caption"
    assert joined[2] == f"Alice: {FIRST}\n\n\nAlice: {SECOND}\ntext text"


def test_a_gif_shows_its_date_and_its_repeat_joins_with_its_own(runtime):  # noqa: F811
    runtime.channel.flag.config["text_aggregation"] = True
    handler = dated_processor(runtime, {"gif": SENT, "again": SENT + 60})
    assert send_images(runtime, handler, ("gif", "Alice", "animation_0.gif"),
                       ("again", "Bob", "animation_0.gif")) == ["send_animation", "send_message"]
    assert runtime.transport.calls[0][2].startswith(f"Alice: {FIRST}\n")
    assert runtime.transport.calls[1][2] == f"Bob: {SECOND}\n(+1)"


def test_a_sticker_stays_a_sticker_with_its_date_on_a_button_of_its_own(stickers, monkeypatch):  # noqa: F811
    mark_images(monkeypatch)
    handler = dated_processor(stickers.manager, {"photo": SENT})
    assert send_images(stickers.manager, handler, ("photo", "Alice", "A.png")) == ["send_sticker"]
    markup = stickers.manager.transport.calls[0][3]["reply_markup"]
    assert [[button.text for button in row] for row in markup.inline_keyboard] == [
        ["Alice:"], ["2026-12-16 17:37:51"]]


def test_a_dated_header_keeps_the_author_custom_emoji(runtime):  # noqa: F811
    handler = dated_processor(runtime, {"one": SENT})
    header = AuthorEmojiHeader("🙂 Alice:", UserEmoji("5001", "🙂"), 0)
    handler.get_slave_msg_dest = lambda msg: (header, (-100, None))
    send_text(handler, "one")
    complete(runtime)
    assert runtime.transport.calls[0][2] == (
        f'<tg-emoji emoji-id="5001">🙂</tg-emoji> Alice: {FIRST}\ntext one')


@pytest.mark.parametrize("late", [True, False])
def test_only_a_late_message_makes_no_sound_and_a_muted_chat_gets_neither(runtime, late):  # noqa: F811
    uids = ("alone", "one", "two", "parts", "parts_1", "photo", "muted")
    handler = dated_processor(runtime, dict.fromkeys(uids, SENT) if late else {})
    del handler.is_silent  # The helper's stand-in for the real one.
    send_text(handler, "alone")
    runtime.channel.flag.config.update(text_aggregation=True, message_muted_on_slave="mute")
    send_text(handler, "one")
    send_text(handler, "two")
    send_parts(handler, "parts", "first", "second")
    send_text(handler, "muted", ChatNotificationState.NONE)
    drain(runtime)
    send_images(runtime, handler, ("photo", "Alice", "A.png"))
    assert [(operation, re.findall("text \\w+|first|second", text), request["disable_notification"])
            for operation, _, text, request in runtime.transport.calls] == [
        ("send_message", ["text alone"], late), ("send_message", ["text one", "text two"], late),
        ("send_message", ["first", "second"], late), ("send_photo", [], late)]
