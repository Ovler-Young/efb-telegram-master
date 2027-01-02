"""What Telegram is told about a video that is too large for it to read."""

import asyncio
import json
import os
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

import pytest
from PIL import Image
from telegram import Bot, InputFile, InputMediaVideo
from telegram.request import BaseRequest

from efb_telegram_master import bot_manager, utils
from efb_telegram_master.outbound import (
    RICH_MEDIA_KEY,
    OutboundQueueScheduler,
    QueueRequest,
)
from tests.unit.test_delivery_uncertainty import setup_manager
from tests.unit.test_unconfirmed_edits import _run

LARGE = 10 * 1024 * 1024 + 1
NOTHING = (None, None, None, None)


class Telegram(BaseRequest):
    """A bot whose uploads end here: for each video what it is told, with the thumbnail's size."""

    read_timeout = 5

    def __init__(self):
        self.bot, self.videos, self.on_text = Bot("1:token", request=self, local_mode=True), [], None

    def __getattr__(self, name):
        return lambda *args, **kwargs: asyncio.run(getattr(self.bot, name)(*args, **kwargs))

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **timeouts):
        sent, method = request_data.parameters, url.rsplit("/", 1)[1]
        entries = {"sendVideo": lambda: [sent], "editMessageMedia": lambda: [sent["media"]], "sendMessage": list,
                   "sendRichMessage": lambda: [entry["media"] for entry in sent["rich_message"]["media"]]}[method]()
        for entry in entries:
            thumbnail = entry.get("thumbnail")
            if thumbnail:
                upload = request_data.multipart_data[thumbnail.removeprefix("attach://")][1]
                # A queued file is still unread; one that ETM made is bytes.
                thumbnail = Image.open(BytesIO(upload) if isinstance(upload, bytes) else upload).size
            self.videos.append((entry.get("width"), entry.get("height"), entry.get("duration"), thumbnail))
        if method == "sendMessage":
            self.on_text()
        video = {"file_id": "id", "file_unique_id": "id", "width": 1, "height": 1, "duration": 0}
        answer = {"message_id": 100, "date": 0, "chat": {"id": 42, "type": "supergroup"}, "video": video,
                  "rich_message": {"blocks": [{"type": "video", "video": video}] * len(entries)}}
        return 200, json.dumps({"ok": True, "result": answer}).encode()


@pytest.fixture
def videos(tmp_path):
    """The path of a small video, and of the same one with a turn and more bytes."""
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is not installed")
    small, large = tmp_path / "small.mp4", tmp_path / "large.mp4"
    utils._run_ffmpeg_command(["ffmpeg", "-f", "lavfi", "-i", "testsrc=size=640x480:rate=5:duration=3",
                               "-c:v", "mpeg4", str(small)])
    utils._run_ffmpeg_command(["ffmpeg", "-display_rotation", "90", "-i", str(small), "-c", "copy", str(large)])
    os.truncate(large, LARGE)
    return small, large


def _queue(queue, operation, by_path, *files, chat_id=42, **kwargs):
    """Queue a call with files that are read from where they are, as with a local Bot API server, or from a copy."""
    queue.enqueue_many([QueueRequest(operation, (), {"chat_id": chat_id, "_send_mode": "eventual", **kwargs},
                                     cleanup_files=tuple(map(str, files)) if by_path else ())],
                       lambda name: getattr(Bot("1:token"), name))


def _manager(queue, telegram):
    manager = setup_manager(queue)
    manager._bot = telegram
    return manager


@pytest.mark.parametrize("by_path", [True, False])
@pytest.mark.parametrize("operation, arguments, others", [
    ("send_video", lambda large, small: {"video": large}, []),
    ("edit_message_media", lambda large, small: {
        "media": InputMediaVideo(large), "message_id": 100, "_required_sender_bot_id": "__main__"}, []),
    ("send_message", lambda large, small: {
        "text": "text", "parse_mode": "HTML", RICH_MEDIA_KEY: [InputMediaVideo(large)]}, []),
    ("send_message", lambda large, small: {
        "text": "text", RICH_MEDIA_KEY: [InputMediaVideo(large), InputMediaVideo(small)]}, [NOTHING]),
], ids=["alone", "edit", "caption", "merged"])
def test_a_large_video_has_its_shown_size_length_and_thumbnail(
        tmp_path, make_queue, videos, operation, arguments, others, by_path):
    queue, telegram, (small, large) = make_queue(tmp_path), Telegram(), videos
    _queue(queue, operation, by_path, small, large, **arguments(large.as_uri(), small.as_uri()))
    _run(_manager(queue, telegram))
    assert telegram.videos == [(480, 640, 3, (240, 320)), *others]  # Telegram reads the small one itself.


def test_what_the_source_says_about_a_large_video_is_kept(tmp_path, make_queue, videos):
    queue, telegram = make_queue(tmp_path), Telegram()
    _queue(queue, "send_message", False, text="text",
           **{RICH_MEDIA_KEY: [InputMediaVideo(videos[1].as_uri(), width=9, height=16, duration=7)]})
    _run(_manager(queue, telegram))
    assert telegram.videos == [(9, 16, 7, (240, 320))]


def test_a_large_video_has_the_thumbnail_the_source_gives(tmp_path, make_queue, videos):
    queue, telegram, picture = make_queue(tmp_path), Telegram(), BytesIO()
    Image.new("RGB", (320, 180), "red").save(picture, "JPEG")
    thumbnail = InputFile(picture.getvalue(), filename="thumbnail.jpg")
    _queue(queue, "send_message", False, text="text",
           **{RICH_MEDIA_KEY: [InputMediaVideo(videos[1].as_uri(), thumbnail=thumbnail)]})
    _run(_manager(queue, telegram))
    assert telegram.videos == [(480, 640, 3, (320, 180))]


def test_a_large_file_that_cannot_be_read_goes_out_as_it_is(tmp_path, make_queue, caplog):
    queue, telegram, broken = make_queue(tmp_path), Telegram(), tmp_path / "broken.mp4"
    broken.touch()
    os.truncate(broken, LARGE)
    _queue(queue, "send_video", False, video=broken.as_uri())
    _run(_manager(queue, telegram))
    assert telegram.videos == [NOTHING]
    assert "Could not read" in caplog.text and "Traceback" not in caplog.text


def test_a_message_of_another_chat_goes_out_while_a_large_video_is_read(tmp_path, make_queue, monkeypatch):
    queue, telegram, large = make_queue(tmp_path), Telegram(), tmp_path / "large.mp4"
    reading, other_sent = threading.Event(), threading.Event()

    def read(path):
        reading.set()
        assert other_sent.wait(10)
        return {}
    monkeypatch.setattr(bot_manager, "video_details", read)
    large.touch()
    os.truncate(large, LARGE)
    _queue(queue, "send_video", False, video=large.as_uri())
    with ThreadPoolExecutor(2) as executor:
        manager = _manager(queue, telegram)
        manager._outbound_scheduler = OutboundQueueScheduler(queue, manager, executor, 2)
        _run(manager, passes=1)
        assert reading.wait(5)
        telegram.on_text = other_sent.set
        _queue(queue, "send_message", False, chat_id=43, text="other")
        _run(manager, passes=1)
    assert other_sent.is_set() and telegram.videos == [NOTHING]
