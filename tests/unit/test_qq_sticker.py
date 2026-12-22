import datetime
import io
import logging
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from telegram import Chat, Message, Sticker, StickerSet
from telegram.error import BadRequest, RetryAfter, TimedOut

from efb_telegram_master import qq_sticker
from efb_telegram_master.db import MsgLog
from efb_telegram_master.qq_sticker import (
    SET_RETRY_SECONDS,
    VENDOR_KEY,
    NotConvertible,
    QQStickers,
    make_sticker,
    sticker_digest,
)
from tests.unit.test_live_aggregate import source
from tests.unit.test_live_aggregate_runtime import complete, runtime  # noqa: F401
from tests.unit.test_live_aggregate_source import (
    processor,
    remove,
    restart,
    send_images,
)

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
        self.calls: list[str] = []
        self.errors: list[Exception] = []
        """Raised by the next set writes, in order."""

    def _write(self, call):
        self.calls.append(call)
        if self.errors:
            raise self.errors.pop(0)

    async def get_sticker_set(self, name):
        self.calls.append("get_sticker_set")
        if name not in self.sets:
            raise BadRequest("STICKERSET_INVALID")
        return StickerSet(name, name, [Sticker(file_id, file_id + "-unique", 512, 512, False, True, "regular")
                                       for file_id in self.sets[name]], "regular")

    async def create_new_sticker_set(self, user_id, name, title, stickers, sticker_type):
        self._write("create_new_sticker_set")
        self.sets[name] = [f"{name}-{len(stickers) - 1}"]

    async def add_sticker_to_set(self, user_id, name, sticker):
        self._write("add_sticker_to_set")
        self.sets[name].append(f"{name}-{len(self.sets[name])}")


@pytest.fixture
def stickers(runtime):  # noqa: F811
    manager = runtime
    bot = FakeStickerBot()
    qq = QQStickers(manager.channel.db, lambda: bot, "etm_bot", 1)
    qq.start()
    manager.channel.qq_stickers = qq
    manager.channel.flag.config["text_aggregation"] = True
    sent, errors = [], []

    def send_sticker(chat_id, sticker, **kwargs):
        sent.append(sticker if isinstance(sticker, str) else "upload")  # else a sticker file of its own
        manager.transport.calls.append(("send_sticker", chat_id, sticker, kwargs))
        if errors:
            raise errors.pop(0)
        file_id = sticker if isinstance(sticker, str) else f"upload-{len(sent)}"
        message = Message(len(manager.transport.messages) + 1, datetime.datetime.now().astimezone(),
                          Chat(chat_id, "supergroup"),
                          sticker=Sticker(file_id, file_id + "-unique", 512, 512, False, True, "regular"))
        manager.transport.messages[message.message_id] = message
        return message

    def edit_message_reply_markup(chat_id, message_id, reply_markup=None, **kwargs):
        manager.transport.calls.append(("edit_message_reply_markup", chat_id, reply_markup, {"message_id": message_id}))
        return manager.transport.messages[message_id]

    manager.transport.send_sticker = send_sticker
    manager.transport.edit_message_reply_markup = edit_message_reply_markup
    try:
        yield SimpleNamespace(manager=manager, handler=processor(manager), bot=bot, sent=sent, errors=errors, qq=qq)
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
    assert stickers.sent == ["upload", "upload"]
    assert stickers.bot.calls == []  # a picture seen once goes into no set
    assert [row.media_type for row in MsgLog.select().where(MsgLog.media_type.is_null(False))
            .order_by(MsgLog.master_msg_id)] == ["VideoSticker", "Text", "VideoSticker"]


def test_a_sticker_joins_a_set_when_it_comes_again_and_is_then_sent_by_its_file_id(stickers, monkeypatch):
    mark_images(monkeypatch)
    stickers.manager.channel.flag.config["text_aggregation"] = False
    for uid, author in (("first", "Alice"), ("second", "Bob"), ("third", "Carol")):
        send_images(stickers.manager, stickers.handler, (uid, author, "A.png"))
    assert stickers.sent == ["upload", "upload", "qq_stickers_by_etm_bot-0"]
    assert stickers.bot.sets == {"qq_stickers_by_etm_bot": ["qq_stickers_by_etm_bot-0"]}


def qq_warnings(caplog):
    return [record.getMessage() for record in caplog.records
            if record.name == qq_sticker.__name__ and record.levelno == logging.WARNING]


@pytest.mark.parametrize("error, failures, seconds", [
    (RetryAfter(30), 1, 30),
    (BadRequest("Stickersets_too_much"), 1, SET_RETRY_SECONDS),
    (BadRequest("Stickerset_invalid"), 3, SET_RETRY_SECONDS),  # every try in the set write fails
])
def test_a_failed_set_write_is_logged_and_tried_again_after_a_pause(
        stickers, monkeypatch, caplog, error, failures, seconds):
    mark_images(monkeypatch)
    stickers.manager.channel.flag.config["text_aggregation"] = False
    now = [1000.0]
    monkeypatch.setattr(qq_sticker, "time", SimpleNamespace(monotonic=lambda: now[0]))
    stickers.bot.errors.extend([error] * failures)
    for uid, later in (("first", 0), ("fails", 0), ("paused", seconds - 1), ("tried again", 2)):
        now[0] += later
        send_images(stickers.manager, stickers.handler, (uid, "Alice", "A.png"))
    assert stickers.sent == ["upload"] * 4
    assert stickers.bot.sets == {"qq_stickers_by_etm_bot": ["qq_stickers_by_etm_bot-0"]}
    assert stickers.bot.calls.count("create_new_sticker_set") == failures + 1
    warnings = qq_warnings(caplog)
    assert len(warnings) == 1 and str(error) in warnings[0]


def test_a_marked_picture_that_cannot_be_a_sticker_is_sent_as_today_and_logged_once(
        stickers, monkeypatch, tmp_path, caplog):
    mark_images(monkeypatch)
    stickers.manager.channel.flag.config["text_aggregation"] = False
    path = tmp_path / "long.gif"
    path.write_bytes(gif(50, 100))
    calls = send_images(stickers.manager, stickers.handler, ("long", "Alice", str(path)), ("again", "Bob", str(path)))
    assert calls == ["send_animation", "send_animation"]
    assert stickers.bot.calls == []
    [warning] = qq_warnings(caplog)
    assert "message long " in warning and warning.endswith("animation of 5.00 s is too long")


@pytest.mark.parametrize("file, expected", [("A.png", "send_photo"), ("animation_0.gif", "send_animation")])
def test_a_marked_picture_with_text_is_sent_with_its_caption_as_today(stickers, monkeypatch, file, expected):
    mark_images(monkeypatch, text="look at this")
    calls = send_images(stickers.manager, stickers.handler, ("mixed", "Alice", file))
    assert calls == [expected]
    assert stickers.manager.transport.calls[0][2].endswith("look at this")
    assert stickers.bot.calls == []


@needs_ffmpeg
@pytest.mark.parametrize("sender", [None, "700"])
@pytest.mark.parametrize("aggregation", [False, True])
def test_a_removed_sticker_says_so_in_its_buttons(stickers, monkeypatch, caplog, aggregation, sender):
    mark_images(monkeypatch)
    manager, senders = stickers.manager, []
    manager.channel.flag.config["text_aggregation"] = aggregation
    manager.sender_id = sender
    manager.record_queued_success = lambda row, result, selection: senders.append(selection.sender_bot_id)
    send_images(manager, stickers.handler, ("gif", "Alice", "animation_0.gif"))
    with ThreadPoolExecutor(1) as executor:  # the edit waits until the queue has sent it
        removal = executor.submit(remove, stickers.handler, "gif")
        while not removal.done() or manager._outbound_queue.has_waiting_rows():
            if manager._outbound_queue.has_waiting_rows():
                complete(manager)
        removal.result()
    operation, _, markup, _ = manager.transport.calls[-1]
    assert operation == "edit_message_reply_markup"
    assert markup.inline_keyboard[-1][0].text == "[message removed]"
    assert senders == [sender, sender]  # only the bot that sent the sticker can edit it
    assert "Failed to mark" not in caplog.text and "discarded" not in caplog.text


@needs_ffmpeg
@pytest.mark.parametrize("in_set, file, picture, media_type", [
    (False, "A.png", "send_photo", "Photo"), (True, "animation_0.gif", "send_animation", "Animation")])
def test_a_refused_sticker_is_sent_once_as_its_picture_even_after_a_restart(
        stickers, monkeypatch, caplog, make_queue, in_set, file, picture, media_type):
    mark_images(monkeypatch)
    manager, content = stickers.manager, (MOCKS / file).read_bytes()
    if in_set:
        manager.channel.db.add_qq_sticker(sticker_digest(io.BytesIO(content))[0], "set-file-id", "a_set")
    monkeypatch.setattr(stickers.handler, "_resolve_reply_target", lambda *args: 7)
    send_images(manager, stickers.handler, ("refused", "Alice", file, source("quoted")), drain=False)
    restart(manager, make_queue=make_queue)
    received, send = [], getattr(manager.transport, picture)
    monkeypatch.setattr(manager.transport, picture, lambda chat_id, media, **kwargs: (
        received.append(media.input_file_content.read()), send(chat_id, media, **kwargs))[1])
    stickers.errors.append(BadRequest("Wrong file identifier/http url specified"))
    while manager._outbound_queue.has_waiting_rows():
        complete(manager)
    sticker_call, picture_call = manager.transport.calls
    assert (sticker_call[0], picture_call[0]) == ("send_sticker", picture)
    assert stickers.sent == ["set-file-id" if in_set else "upload"] and received == [content]
    assert picture_call[2].startswith("Alice:")
    assert all(call[3]["reply_to_message_id"] == 7 and call[3]["allow_sending_without_reply"]
               for call in (sticker_call, picture_call))
    assert [(row.slave_message_id, row.media_type) for row in MsgLog.select()] == [("refused", media_type)]
    assert not list(manager._outbound_queue.media_dir.iterdir())
    assert [record.levelname for record in caplog.records
            if "refused the sticker" in record.getMessage()] == ["WARNING"]


def test_a_sticker_whose_answer_is_lost_is_not_also_sent_as_its_picture(stickers, monkeypatch):
    mark_images(monkeypatch)
    scheduler = stickers.manager._outbound_scheduler
    stickers.errors.extend([TimedOut(), TimedOut()])
    send_images(stickers.manager, stickers.handler, ("lost", "Alice", "A.png"), drain=False)
    for _ in range(3):  # sent once more, then held
        scheduler._row_not_before.clear()
        scheduler.dispatch_once()
        for submitted in scheduler.in_flight.values():
            submitted.future.exception(timeout=2)
        scheduler.harvest_completed()
    assert [call[0] for call in stickers.manager.transport.calls] == ["send_sticker", "send_sticker"]
    [(hold,)] = stickers.manager._outbound_queue.connection.execute(
        "SELECT delivery_hold FROM outbound_queue").fetchall()
    assert hold.startswith("uncertain:TimedOut")


def send_while_held(stickers, monkeypatch, during, image=("first", "Alice", "animation_0.gif")):
    """Send a new marked picture, run ``during`` while its sticker is being made, then send everything.

    ``during`` may return a thread that sends too; it is waited for before the sends go out.
    """
    entered, release = threading.Event(), threading.Event()
    make = qq_sticker.make_sticker

    def held(data):
        if not entered.is_set():
            entered.set()
            release.wait(10)
        return make(data)

    monkeypatch.setattr(qq_sticker, "make_sticker", held)
    first = threading.Thread(target=send_images, args=(stickers.manager, stickers.handler, image),
                             kwargs={"drain": False})
    first.start()
    assert entered.wait(10)
    other = during()
    release.set()
    first.join(30)
    if other is not None:
        other.join(30)
    while stickers.manager._outbound_queue.has_waiting_rows():
        complete(stickers.manager)
    return [call[0] for call in stickers.manager.transport.calls]


@needs_ffmpeg
def test_a_repeat_while_the_sticker_is_being_made_still_becomes_a_line(stickers, monkeypatch):
    mark_images(monkeypatch)

    def during():
        send_images(stickers.manager, stickers.handler, ("second", "Bob", "animation_0.gif"), drain=False)

    calls = send_while_held(stickers, monkeypatch, during)
    assert calls == ["send_animation", "send_message"]
    assert stickers.manager.transport.calls[1][2].endswith("\n(+1)")


@needs_ffmpeg
def test_a_recall_while_the_sticker_is_being_made_withdraws_it(stickers, monkeypatch):
    mark_images(monkeypatch)
    stickers.manager.channel.flag.config["text_aggregation"] = False
    calls = send_while_held(stickers, monkeypatch, lambda: remove(stickers.handler, "first"))
    assert calls == []


def test_a_new_picture_waits_for_its_sticker_while_another_is_being_made(stickers, monkeypatch):
    mark_images(monkeypatch)
    stickers.manager.channel.flag.config["text_aggregation"] = False
    second = threading.Thread(target=send_images, args=(stickers.manager, stickers.handler, ("second", "Bob", "B.png")),
                              kwargs={"drain": False})

    def during():
        second.start()
        deadline = time.monotonic() + 10
        while not stickers.qq._queue and time.monotonic() < deadline:  # until it is queued behind the first
            time.sleep(0.01)
        return second

    calls = send_while_held(stickers, monkeypatch, during, image=("first", "Alice", "A.png"))
    assert calls == ["send_sticker", "send_sticker"]
