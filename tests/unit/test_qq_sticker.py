import datetime
import io
import logging
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from ehforwarderbot import MsgType
from PIL import Image
from telegram import Chat, Message, Sticker, StickerSet
from telegram.error import BadRequest, Forbidden, RetryAfter, TimedOut

from efb_telegram_master import custom_emoji, qq_sticker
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
    drain,
    processor,
    remove,
    restart,
    send_images,
    send_private_text,
)

MOCKS = Path(__file__).parent.parent / "mocks"
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")


def gif(frames, frame_ms, size=(64, 48), background=0):
    images = [Image.new("RGB", size, (index * 10 % 256, 0, 0)) for index in range(frames)]
    out = io.BytesIO()
    images[0].save(out, "GIF", save_all=True, append_images=images[1:], duration=frame_ms, loop=0, disposal=2)
    content = bytearray(out.getvalue())
    content[11] = background  # the background color index
    return bytes(content)


def test_a_still_picture_becomes_a_webp_with_a_512_pixel_side():
    sticker_format, content, _ = make_sticker((MOCKS / "A.png").read_bytes())
    assert sticker_format == "static"
    image = Image.open(io.BytesIO(content))
    assert image.format == "WEBP" and max(image.size) == 512


@needs_ffmpeg
@pytest.mark.parametrize("frames, frame_ms, background", [
    (10, 60, 0), (32, 100, 0),  # 0.6 s, and 3.2 s played faster
    (10, 60, 255)])  # a background color outside the palette
def test_an_animated_gif_becomes_a_short_small_webm(frames, frame_ms, background):
    sticker_format, content, filename = make_sticker(gif(frames, frame_ms, background=background))
    assert (sticker_format, filename) == ("video", "sticker.webm")
    assert content[:4] == b"\x1a\x45\xdf\xa3" and len(content) <= 256 * 1024


@needs_ffmpeg
def test_a_long_animation_that_must_fit_is_cut_and_a_shorter_one_is_kept_whole():
    assert qq_sticker.animation(gif(32, 100), must_fit=True) == (32, 3.2)
    assert qq_sticker.animation(gif(50, 100), must_fit=True) == (29, 2.9)
    assert qq_sticker.animation(gif(12, [250] * 11 + [5000]), must_fit=True) == (12, 2.9)
    sticker_format, content, _ = make_sticker(gif(50, 100), must_fit=True)
    assert sticker_format == "video" and content[:4] == b"\x1a\x45\xdf\xa3"


@pytest.mark.parametrize("background", [0, 255])
def test_an_animation_too_long_to_speed_up_stays_a_picture(background):
    with pytest.raises(NotConvertible, match="animation of 5.00 s is too long"):
        make_sticker(gif(50, 100, background=background))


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
        if name in self.sets:
            raise BadRequest("sticker set name is already occupied")
        self.sets[name] = [f"{name}-{index}" for index in range(len(stickers))]

    async def add_sticker_to_set(self, user_id, name, sticker):
        self._write("add_sticker_to_set")
        if name not in self.sets:
            raise BadRequest("STICKERSET_INVALID")
        if len(self.sets[name]) >= 120:
            raise BadRequest("STICKERS_TOO_MUCH")
        self.sets[name].append(f"{name}-{len(self.sets[name])}")


def new_worker(manager, bot):
    qq = manager.channel.qq_stickers = QQStickers(
        manager.channel.db, lambda: bot, "etm_bot", 1, lambda: manager._outbound_scheduler.wake_event.set())
    qq.start()
    return qq


@pytest.fixture
def stickers(runtime):  # noqa: F811
    manager = runtime
    bot = FakeStickerBot()
    qq = new_worker(manager, bot)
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


def mark_images(monkeypatch, text="", **vendor_specific):
    """Let ``send_images`` send every picture with the QQ sticker mark, and with ``text``."""
    from tests.unit import test_live_aggregate_source as helpers
    make_source = helpers.source

    def marked_source(*args, **kwargs):
        message = make_source(*args, **kwargs)
        message.vendor_specific = {VENDOR_KEY: True, **vendor_specific}
        message.text = text
        return message

    monkeypatch.setattr(helpers, "source", marked_source)


def finish(stickers):
    """Wait until the background thread has nothing to do, send the queue and return the Telegram calls."""
    deadline = time.monotonic() + 20
    while stickers.qq._pending and time.monotonic() < deadline:
        time.sleep(0.01)
    drain(stickers.manager)
    return [call[0] for call in stickers.manager.transport.calls]


def send(stickers, *images):
    send_images(stickers.manager, stickers.handler, *images, drain=False)
    return finish(stickers)


@needs_ffmpeg
def test_marked_pictures_are_sent_as_stickers_and_a_repeat_in_the_run_becomes_a_line(stickers, monkeypatch):
    mark_images(monkeypatch)
    send(stickers, ("photo", "Alice", "A.png"))
    calls = send(stickers, ("again", "Bob", "A.png"), ("gif", "Carol", "animation_0.gif"))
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
        send(stickers, (uid, author, "A.png"))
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
    for module in (qq_sticker, custom_emoji):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now[0]))
    stickers.bot.errors.extend([error] * failures)
    for uid, later in (("first", 0), ("fails", 0), ("paused", seconds - 1), ("tried again", 2)):
        now[0] += later
        send(stickers, (uid, "Alice", "A.png"))
    assert stickers.sent == ["upload"] * 4
    assert stickers.bot.sets == {"qq_stickers_by_etm_bot": ["qq_stickers_by_etm_bot-0"]}
    assert stickers.bot.calls.count("create_new_sticker_set") == failures + 1
    warnings = qq_warnings(caplog)
    assert len(warnings) == 1 and str(error) in warnings[0]


@pytest.mark.parametrize("error, writes", [
    (Forbidden("bot was blocked by the user"), 1), (BadRequest("STICKER_FILE_INVALID"), 2)])
def test_a_picture_that_no_set_takes_is_still_sent_as_a_sticker(stickers, monkeypatch, caplog, error, writes):
    mark_images(monkeypatch)
    stickers.manager.channel.flag.config["text_aggregation"] = False
    stickers.bot.errors.append(error)
    for uid in ("first", "fails", "third"):
        send(stickers, (uid, "Alice", "A.png"))
    assert stickers.sent == ["upload"] * 3
    assert stickers.bot.calls.count("create_new_sticker_set") == writes
    assert ("until the next start" in caplog.text) == isinstance(error, Forbidden)


@pytest.mark.parametrize("seen, there, file_id", [
    (120, 120, "qq_stickers_2_by_etm_bot-0"), (5, 120, "qq_stickers_2_by_etm_bot-0"),
    (5, None, "qq_stickers_by_etm_bot-0"), (None, 5, "qq_stickers_by_etm_bot-5"),
], ids=["full", "full-since", "gone", "name-taken"])
def test_a_sticker_goes_into_a_set_with_room_whatever_happened_since_the_look_up(
        stickers, monkeypatch, seen, there, file_id):
    mark_images(monkeypatch)
    stickers.manager.channel.flag.config["text_aggregation"] = False
    bot, look_up = stickers.bot, stickers.bot.get_sticker_set

    def fill_set(count):
        bot.sets.clear()
        if count is not None:
            bot.sets["qq_stickers_by_etm_bot"] = ["other"] * count

    async def first_look_up(name):
        bot.get_sticker_set = look_up
        try:
            return await look_up(name)
        finally:
            fill_set(there)

    fill_set(seen)
    bot.get_sticker_set = first_look_up
    for uid in ("first", "second", "third"):
        send(stickers, (uid, "Alice", "A.png"))
    assert stickers.sent == ["upload", "upload", file_id]


def test_a_stop_ends_the_wait_for_the_next_set_write(stickers, monkeypatch, caplog):
    mark_images(monkeypatch)
    stickers.manager.channel.flag.config["text_aggregation"] = False
    monkeypatch.setattr(custom_emoji, "WRITE_INTERVAL", 30.0)
    for uid, file in (("a", "A.png"), ("a again", "A.png"), ("b", "B.png")):
        send(stickers, (uid, "Alice", file))
    send_images(stickers.manager, stickers.handler, ("b again", "Alice", "B.png"), drain=False)
    stickers.qq.stop()
    assert not stickers.qq._thread.is_alive()
    assert stickers.bot.sets == {"qq_stickers_by_etm_bot": ["qq_stickers_by_etm_bot-0"]}
    assert qq_warnings(caplog) == []


@pytest.mark.parametrize("too_long", [True, False])
def test_a_marked_picture_that_cannot_be_a_sticker_is_sent_as_a_picture_with_the_reason_logged(
        stickers, monkeypatch, tmp_path, caplog, too_long):
    mark_images(monkeypatch)
    stickers.manager.channel.flag.config["text_aggregation"] = False
    path = tmp_path / ("long.gif" if too_long else "broken.png")
    path.write_bytes(gif(50, 100) if too_long else (MOCKS / "A.png").read_bytes()[:200])
    calls = send(stickers, ("one", "Alice", str(path)), ("two", "Bob", str(path)))
    assert calls == ["send_animation" if too_long else "send_photo"] * 2
    reason = "animation of 5.00 s is too long" if too_long else "unreadable picture"
    warnings = qq_warnings(caplog)
    assert len(warnings) == 2 and all(reason in warning for warning in warnings)
    assert "message one " in warnings[0] and "message two " in warnings[1]


def test_a_still_saved_as_refused_is_tried_again(stickers, monkeypatch):
    mark_images(monkeypatch)
    digest, _ = sticker_digest(io.BytesIO((MOCKS / "A.png").read_bytes()))
    stickers.manager.channel.db.add_qq_sticker(digest, None, None)
    assert send(stickers, ("still", "Alice", "A.png")) == ["send_sticker"]
    assert stickers.manager.channel.db.get_qq_sticker(digest).sent_without_set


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
    send(stickers, ("gif", "Alice", "animation_0.gif"))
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


@pytest.fixture
def making(stickers, monkeypatch):
    """Marked pictures whose GIFs the background thread finishes only once this event is set."""
    release, make = threading.Event(), qq_sticker.make_sticker

    def held(data):
        if qq_sticker.animation(data) is None:
            return make(data)
        if threading.current_thread() is stickers.qq._thread:
            release.wait(10)
        return "video", b"webm", "sticker.webm"

    monkeypatch.setattr(qq_sticker, "make_sticker", held)
    mark_images(monkeypatch)
    yield release
    release.set()


def send_text(stickers, uid, **vendor_specific):
    message = source(uid, uid)
    message.chat.members.append(message.author)
    message.vendor_specific = vendor_specific
    stickers.handler.send_message(message)


@pytest.mark.parametrize("worker", ["busy", "stopped"])
def test_a_still_is_a_sticker_whatever_the_background_thread_does(stickers, making, worker):
    if worker == "stopped":
        stickers.qq.stop()
    else:
        stickers.qq.sticker(io.BytesIO(gif(2, 100)), "another chat")
    send_images(stickers.manager, stickers.handler, ("still", "Alice", "A.png"), drain=False)
    complete(stickers.manager)
    assert stickers.sent == ["upload"]


def test_gifs_that_come_while_one_is_being_made_are_stickers_and_no_line_stands_above_the_first(
        stickers, making, tmp_path):
    other = tmp_path / "other.gif"
    other.write_bytes(gif(2, 100))
    send_images(stickers.manager, stickers.handler, ("first", "Alice", "animation_0.gif"),
                ("again", "Bob", "animation_0.gif"), ("other", "Carol", str(other)), drain=False)
    making.set()
    assert finish(stickers) == ["send_sticker"] * 3


def test_no_message_waits_for_a_gif_being_made(stickers, making):
    manager = stickers.manager
    send_images(manager, stickers.handler, ("gif", "Alice", "animation_0.gif"), drain=False)
    send_text(stickers, "「Alice：[Image]」\n- - - - -\nbehind the GIF")  # a QQ reply to the GIF
    stickers.handler.get_slave_msg_dest = lambda msg: ("Alice:", (-200, None))
    send_private_text(manager, stickers.handler, "another chat")
    complete(manager)
    complete(manager)
    assert [call[:2] for call in manager.transport.calls] == [("send_message", -100), ("send_message", -200)]
    assert "「Alice：[Image]」" in manager.transport.calls[0][2]
    manager._outbound_scheduler.dispatch_once()
    assert not manager._outbound_scheduler.in_flight
    manager._outbound_scheduler.wake_event.clear()
    making.set()
    assert manager._outbound_scheduler.wake_event.wait(10)
    assert finish(stickers)[2:] == ["send_sticker"]


@pytest.mark.parametrize("restarted", [False, True])
def test_the_texts_around_a_waiting_sticker_stay_two_messages_above_it(stickers, making, make_queue, caplog, restarted):
    manager = stickers.manager
    manager.channel.flag.config["text_aggregation_window_seconds"] = 0
    send_text(stickers, "first")
    drain(manager)
    send_text(stickers, "before")
    send_images(manager, stickers.handler, ("gif", "Alice", "animation_0.gif"), drain=False)
    if restarted:
        restart(manager, make_queue=make_queue)
    send_text(stickers, "after")
    send_text(stickers, "last")
    complete(manager)
    complete(manager)
    assert [call[0] for call in manager.transport.calls] == ["send_message", "edit_message_text", "send_message"]
    assert "never resolve" not in caplog.text, "a text was linked to the sticker"
    making.set()
    assert finish(stickers)[3:] == ["send_sticker"]
    assert [[text for text in ("first", "before", "after", "last") if text in call[2]]
            for call in manager.transport.calls[:3]] == [["first"], ["first", "before"], ["after", "last"]]


@pytest.mark.parametrize("local_api", [False, True])  # a local Bot API server reads the GIF from a shared directory
def test_a_gif_still_being_made_at_a_restart_is_sent_once_as_a_sticker(
        stickers, making, monkeypatch, make_queue, tmp_path, local_api):
    manager, shared = stickers.manager, tmp_path / "shared"
    shared.mkdir()
    manager.channel.flag.config.update(local_tdlib_api=local_api, api_base_file_url=shared.as_uri())
    send_images(manager, stickers.handler, ("gif", "Alice", "animation_0.gif"), drain=False)
    monkeypatch.setattr(qq_sticker, "JOIN_TIMEOUT", 0)
    stickers.qq.stop()
    manager._outbound_scheduler.dispatch_once()
    assert not manager._outbound_scheduler.in_flight and len(list(shared.iterdir())) == local_api
    restart(manager, make_queue=make_queue)
    new_worker(manager, stickers.bot)
    drain(manager)
    assert [call[0] for call in manager.transport.calls] == ["send_sticker"]
    assert manager.transport.calls[0][2].input_file_content == b"webm"
    assert not [*manager._outbound_queue.media_dir.iterdir(), *shared.iterdir()]
    manager.channel.qq_stickers.stop()


@pytest.mark.parametrize("names_author, restarted", [(False, False), (True, False), (False, True)])  # QQ names none
@pytest.mark.parametrize("aggregation", [True, False])
def test_a_gif_recalled_while_it_is_being_made_is_not_sent(
        stickers, making, make_queue, aggregation, names_author, restarted):
    manager = stickers.manager
    manager.channel.flag.config["text_aggregation"] = aggregation
    send_images(manager, stickers.handler, ("gif", "Alice", "animation_0.gif"), drain=False)
    if restarted:
        restart(manager, make_queue=make_queue)
    remove(stickers.handler, "gif", names_author=names_author)
    making.set()
    assert finish(stickers) == []
    assert not list(manager._outbound_queue.media_dir.iterdir())
    assert not stickers.handler._pending_slave_messages
    assert send(stickers, ("later", "Bob", "animation_0.gif")) == ["send_sticker"]


def submit(manager):
    """Send the next row, but leave Telegram's answer to it unread."""
    scheduler = manager._outbound_scheduler
    scheduler.dispatch_once()
    [submitted] = scheduler.in_flight.values()
    submitted.future.result(timeout=2)


@pytest.mark.parametrize("sender", [None, "700"])
@pytest.mark.parametrize("aggregation, restarted", [(True, False), (False, False), (True, True)])
def test_a_sticker_recalled_while_it_is_being_sent_says_so_once_it_is_out(
        stickers, monkeypatch, make_queue, caplog, aggregation, restarted, sender):
    mark_images(monkeypatch)
    manager, senders = stickers.manager, []
    manager.channel.flag.config["text_aggregation"] = aggregation
    manager.sender_id = sender
    manager.record_queued_success = lambda row, result, selection: senders.append(selection.sender_bot_id)
    send_images(manager, stickers.handler, ("still", "Alice", "A.png"), drain=False)
    stickers.handler.get_slave_msg_dest = lambda msg: (f"{msg.author.long_name}:", (-100, None))
    submit(manager)
    for _ in range(2):  # the second one changes nothing
        remove(stickers.handler, "still")
    # A later sticker waits only for rows that are not low.
    assert manager._outbound_queue.connection.execute(
        "SELECT COUNT(*) FROM outbound_queue WHERE priority >= 0").fetchone()[0] == 0
    if restarted:
        restart(manager, make_queue=make_queue)  # a sticker whose answer was not read is sent once more
        sender = manager.sender_id = "800"  # by another bot
    else:
        manager._outbound_scheduler.harvest_completed()
    drain(manager)
    assert [call[0] for call in manager.transport.calls] == [
        "send_sticker"] * (1 + restarted) + ["edit_message_reply_markup"]
    assert [row[0].text for row in manager.transport.calls[-1][2].inline_keyboard] == ["Alice:", "[message removed]"]
    assert senders == [sender, sender]
    assert "discarded" not in caplog.text
    [log] = MsgLog.select()
    assert log.source_member["status"] == "removed"


def test_a_large_file_recalled_while_it_is_being_sent_is_marked_by_the_bot_that_sent_it(runtime):  # noqa: F811
    manager, handler, senders = runtime, processor(runtime), []
    manager.channel.flag.config["text_aggregation"] = True
    manager.record_queued_success = lambda row, result, selection: senders.append(
        (row.operation, selection.sender_bot_id))
    manager.transport.send_document = lambda chat_id, document, **kwargs: manager.transport.send_photo(
        chat_id, document, **kwargs)
    handler.LOW_FILE_BYTES = 1
    message = source("large", "x" * 2000)  # too long for a caption, so an attachment with all of it follows
    message.chat.members.append(message.author)
    message.type, message.path, message.filename = MsgType.File, MOCKS / "A.png", "A.png"
    message.mime, message.file = "image/png", message.path.open("rb")
    manager.sender_id = "700"
    handler.send_message(message)
    submit(manager)
    remove(handler, "large")
    manager._outbound_scheduler.harvest_completed()
    manager.sender_id = "800"  # sends the attachment
    drain(manager)
    assert senders[:3] == [("send_document", "700"), ("send_document", "800"), ("edit_message_caption", "700")]


@pytest.mark.parametrize("being_sent", [False, True])
def test_an_edit_of_a_sticker_that_is_not_out_yet_sends_no_second_message(stickers, monkeypatch, caplog, being_sent):
    mark_images(monkeypatch)
    manager = stickers.manager
    send_images(manager, stickers.handler, ("still", "Alice", "A.png"), drain=False)
    if being_sent:
        submit(manager)
    with (MOCKS / "A.png").open("rb") as file:
        message = source("still", "changed")
        message.chat.members.append(message.author)
        message.type, message.file, message.path = MsgType.Image, file, Path(file.name)
        message.mime, message.filename = "image/png", "A.png"
        message.edit = message.edit_media = True
        stickers.handler.send_message(message)
    manager._outbound_scheduler.harvest_completed()
    drain(manager)
    assert [call[0] for call in manager.transport.calls] == ["send_sticker" if being_sent else "send_photo"]
    assert ("is still being sent" in caplog.text) == being_sent


@pytest.mark.parametrize("fails", [False, True])
def test_a_background_thread_that_never_finishes_holds_a_gif_only_for_a_time(
        stickers, making, monkeypatch, caplog, fails):
    manager = stickers.manager
    send_images(manager, stickers.handler, ("gif", "Alice", "animation_0.gif"), drain=False)
    monkeypatch.setattr("efb_telegram_master.bot_manager.MAKING_SECONDS", 0)
    if fails:
        monkeypatch.setattr(qq_sticker, "make_sticker", Mock(side_effect=NotConvertible("video sticker over 256 KB")))
    drain(manager)
    assert [call[0] for call in manager.transport.calls] == ["send_animation" if fails else "send_sticker"]
    assert ("its sticker was not made (video sticker over 256 KB)" in caplog.text) == fails
