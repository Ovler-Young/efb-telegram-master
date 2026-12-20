import datetime
import io
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from telegram import Chat, Message, Sticker, StickerSet
from telegram.error import BadRequest

from efb_telegram_master.db import MsgLog
from efb_telegram_master.qq_sticker import (
    VENDOR_KEY,
    NotConvertible,
    QQStickers,
    make_sticker,
)
from tests.unit.test_live_aggregate_runtime import complete, runtime  # noqa: F401
from tests.unit.test_live_aggregate_source import processor, remove, send_images

MOCKS = Path(__file__).parent.parent / "mocks"
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")


def gif(frames, frame_ms, size=(64, 48)):
    images = [Image.new("RGB", size, (index * 10 % 256, 0, 0)) for index in range(frames)]
    out = io.BytesIO()
    images[0].save(out, "GIF", save_all=True, append_images=images[1:], duration=frame_ms, loop=0)
    return out.getvalue()


def test_a_still_picture_becomes_a_webp_with_a_512_pixel_side():
    sticker_format, content, _ = make_sticker((MOCKS / "A.png").read_bytes())
    assert sticker_format == "static"
    image = Image.open(io.BytesIO(content))
    assert image.format == "WEBP" and max(image.size) == 512


@needs_ffmpeg
@pytest.mark.parametrize("frames, frame_ms", [(10, 60), (32, 100)])  # 0.6 s, and 3.2 s played faster
def test_an_animated_gif_becomes_a_short_small_webm(frames, frame_ms):
    sticker_format, content, filename = make_sticker(gif(frames, frame_ms))
    assert (sticker_format, filename) == ("video", "sticker.webm")
    assert content[:4] == b"\x1a\x45\xdf\xa3" and len(content) <= 256 * 1024


def test_an_animation_too_long_to_speed_up_stays_a_picture():
    with pytest.raises(NotConvertible):
        make_sticker(gif(50, 100))


class FakeStickerBot:
    """Telegram's sticker set calls, with every sticker kept in memory."""

    def __init__(self):
        self.sets: dict[str, list[str]] = {}
        self.uploads = 0

    async def get_sticker_set(self, name):
        if name not in self.sets:
            raise BadRequest("STICKERSET_INVALID")
        return StickerSet(name, name, [Sticker(file_id, file_id + "-unique", 512, 512, False, True, "regular")
                                       for file_id in self.sets[name]], "regular")

    async def create_new_sticker_set(self, user_id, name, title, stickers, sticker_type):
        self.uploads += 1
        self.sets[name] = [f"{name}-{len(stickers) - 1}"]

    async def add_sticker_to_set(self, user_id, name, sticker):
        self.uploads += 1
        self.sets[name].append(f"{name}-{len(self.sets[name])}")


@pytest.fixture
def stickers(runtime):  # noqa: F811
    manager = runtime
    bot = FakeStickerBot()
    qq = QQStickers(manager.channel.db, lambda: bot, "etm_bot", 1)
    qq.start()
    manager.channel.qq_stickers = qq
    manager.channel.flag.config["text_aggregation"] = True
    sent = []

    def send_sticker(chat_id, sticker, **kwargs):
        sent.append(sticker)
        manager.transport.calls.append(("send_sticker", chat_id, sticker, kwargs))
        message = Message(len(manager.transport.messages) + 1, datetime.datetime.now().astimezone(),
                          Chat(chat_id, "supergroup"),
                          sticker=Sticker(sticker, sticker + "-unique", 512, 512, False, True, "regular"))
        manager.transport.messages[message.message_id] = message
        return message

    def edit_message_reply_markup(chat_id, message_id, reply_markup=None, **kwargs):
        manager.transport.calls.append(("edit_message_reply_markup", chat_id, reply_markup, {"message_id": message_id}))
        return manager.transport.messages[message_id]

    manager.transport.send_sticker = send_sticker
    manager.transport.edit_message_reply_markup = edit_message_reply_markup
    try:
        yield SimpleNamespace(manager=manager, handler=processor(manager), bot=bot, sent=sent)
    finally:
        qq.stop()


def mark_images(monkeypatch, text=""):
    """Let ``send_images`` send every picture with the QQ sticker mark, and with ``text``."""
    from tests.unit import test_live_aggregate_source as helpers
    make_source = helpers.source

    def marked_source(*args, **kwargs):
        message = make_source(*args, **kwargs)
        message.vendor_specific = {VENDOR_KEY: True}
        message.text = text
        return message

    monkeypatch.setattr(helpers, "source", marked_source)


@needs_ffmpeg
def test_marked_pictures_are_sent_as_stickers_and_a_repeat_in_the_run_becomes_a_line(stickers, monkeypatch):
    mark_images(monkeypatch)
    calls = send_images(stickers.manager, stickers.handler, ("photo", "Alice", "A.png"),
                        ("again", "Bob", "A.png"), ("gif", "Carol", "animation_0.gif"))
    assert calls == ["send_sticker", "send_message", "send_sticker"]
    assert stickers.manager.transport.calls[1][2].endswith("\n(+1)")
    assert stickers.sent == ["qq_stickers_by_etm_bot-0", "qq_stickers_by_etm_bot-1"]
    assert [row.media_type for row in MsgLog.select().where(MsgLog.media_type.is_null(False))
            .order_by(MsgLog.master_msg_id)] == ["VideoSticker", "Text", "VideoSticker"]


@needs_ffmpeg
def test_a_sticker_seen_before_is_sent_by_its_file_id_without_an_upload(stickers, monkeypatch):
    mark_images(monkeypatch)
    stickers.manager.channel.flag.config["text_aggregation"] = False
    send_images(stickers.manager, stickers.handler, ("gif", "Alice", "animation_0.gif"))
    send_images(stickers.manager, stickers.handler, ("later", "Bob", "animation_0.gif"))
    assert stickers.sent == ["qq_stickers_by_etm_bot-0"] * 2
    assert stickers.bot.uploads == 1


def test_a_marked_picture_that_cannot_be_a_sticker_is_sent_as_today(stickers, monkeypatch, tmp_path):
    mark_images(monkeypatch)
    path = tmp_path / "long.gif"
    path.write_bytes(gif(50, 100))
    calls = send_images(stickers.manager, stickers.handler, ("long", "Alice", str(path)))
    assert calls == ["send_animation"]
    assert stickers.bot.uploads == 0


@pytest.mark.parametrize("file, expected", [("A.png", "send_photo"), ("animation_0.gif", "send_animation")])
def test_a_marked_picture_with_text_is_sent_with_its_caption_as_today(stickers, monkeypatch, file, expected):
    mark_images(monkeypatch, text="look at this")
    calls = send_images(stickers.manager, stickers.handler, ("mixed", "Alice", file))
    assert calls == [expected]
    assert stickers.manager.transport.calls[0][2].endswith("look at this")
    assert stickers.bot.uploads == 0


@needs_ffmpeg
@pytest.mark.parametrize("aggregation", [False, True])
def test_a_removed_sticker_says_so_in_its_buttons(stickers, monkeypatch, caplog, aggregation):
    mark_images(monkeypatch)
    stickers.manager.channel.flag.config["text_aggregation"] = aggregation
    send_images(stickers.manager, stickers.handler, ("gif", "Alice", "animation_0.gif"))
    stickers.manager.edit_message_reply_markup = stickers.manager.transport.edit_message_reply_markup
    remove(stickers.handler, "gif")
    while stickers.manager._outbound_queue.has_waiting_rows():
        complete(stickers.manager)
    operation, _, markup, _ = stickers.manager.transport.calls[-1]
    assert operation == "edit_message_reply_markup"
    assert markup.inline_keyboard[-1][0].text == "[message removed]"
    assert "Failed to mark" not in caplog.text and "discarded" not in caplog.text


def hold_first_upload(stickers):
    """Keep the first sticker upload waiting; returns (entered, release) events."""
    entered, release = threading.Event(), threading.Event()
    original = stickers.bot.create_new_sticker_set

    async def held(*args, **kwargs):
        entered.set()
        release.wait(10)
        return await original(*args, **kwargs)

    stickers.bot.create_new_sticker_set = held
    return entered, release


def send_while_held(stickers, during):
    """Send a new marked GIF, run ``during`` while its sticker is being made, then send everything."""
    entered, release = hold_first_upload(stickers)
    first = threading.Thread(target=send_images, args=(stickers.manager, stickers.handler,
                                                       ("first", "Alice", "animation_0.gif")), kwargs={"drain": False})
    first.start()
    assert entered.wait(10)
    during()
    release.set()
    first.join(30)
    while stickers.manager._outbound_queue.has_waiting_rows():
        complete(stickers.manager)
    return [call[0] for call in stickers.manager.transport.calls]


@needs_ffmpeg
def test_a_repeat_while_the_sticker_is_being_made_still_becomes_a_line(stickers, monkeypatch):
    mark_images(monkeypatch)
    calls = send_while_held(stickers, lambda: send_images(
        stickers.manager, stickers.handler, ("second", "Bob", "animation_0.gif"), drain=False))
    assert calls == ["send_animation", "send_message"]
    assert stickers.manager.transport.calls[1][2].endswith("\n(+1)")


@needs_ffmpeg
def test_a_recall_while_the_sticker_is_being_made_withdraws_it(stickers, monkeypatch):
    mark_images(monkeypatch)
    stickers.manager.channel.flag.config["text_aggregation"] = False
    calls = send_while_held(stickers, lambda: remove(stickers.handler, "first"))
    assert calls == []
