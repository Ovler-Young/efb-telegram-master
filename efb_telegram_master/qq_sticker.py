"""QQ sticker images sent as Telegram stickers; a sticker that comes again is reused by every bot.

The QQ slave marks a picture that QQ calls a sticker with ``VENDOR_KEY``. The first
time a picture arrives, it is converted and the bot that sends the message uploads it
as a sticker of its own. When the same picture comes again, it is sent the same way and
its sticker is also added to one of the main bot's sticker sets, owned by the first
admin; the file ID of the sticker in the set is saved under the SHA-256 of the picture
and sent for every later copy. A sticker in a set can be sent by every bot with that
file ID, so no bot uploads the picture again. While no set can be written (for example
after a flood limit), a later copy tries again.

Pictures that cannot become a sticker (too long or too large after conversion,
unreadable, or refused by Telegram) are saved as refused and keep being sent as
photos or GIFs. Conversion and uploads run on one background thread; a message waits
for its sticker only for a bounded time, and only when no other new picture is queued
ahead of it.
"""

import asyncio
import datetime
import hashlib
import io
import logging
import os
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass, field
from typing import IO, TYPE_CHECKING, Any, TypeVar

import peewee
import telegram
from ehforwarderbot.constants import MsgType
from PIL import Image
from telegram import InputFile, InputSticker, Sticker
from telegram.error import (
    BadRequest,
    Forbidden,
    InvalidToken,
    RetryAfter,
    TelegramError,
)

from . import utils
from .custom_emoji import highest_set_index, user_emoji_set_name

if TYPE_CHECKING:
    from .db import DatabaseManager

logger = logging.getLogger(__name__)
T = TypeVar("T")

VENDOR_KEY = "blueset.telegram.qq_sticker"
"""A slave sets this ``vendor_specific`` key to ``True`` on an image message that QQ marks as a sticker."""
STICKER_KEY = "_qq_sticker"
"""The ``send_sticker`` arguments, stored on the message while it is sent: its picture is queued as this
sticker, and sent as the picture only if Telegram refuses the sticker."""

SET_BASE_NAME = "qq_stickers"
SET_TITLE = "QQ stickers"
SET_LIMIT = 120
STICKER_EMOJI = "🙂"
STICKER_SIDE = 512
STATIC_LIMIT = 512 * 1024
VIDEO_LIMIT = 256 * 1024
VIDEO_SECONDS = 2.9
"""Length of a video sticker; Telegram allows at most 3 seconds."""
MAX_SPEED_UP = 1.5
"""A longer animation is played faster to fit, up to this factor; one that needs more stays a GIF."""
VIDEO_ATTEMPTS = ((40, 30), (50, 20), (58, 15))
"""(VP9 quality, highest frame rate) tried in order until the video sticker is small enough."""
WAIT_SECONDS = 20.0
QUEUE_SIZE = 50
WRITE_INTERVAL = 1.0
JOIN_TIMEOUT = 5.0
SET_RETRY_SECONDS = 600.0
"""How long stickers are sent without a set after a failed set write that names no wait."""
MAX_SET_INDEX = 99_999
_SET_FULL_MARKERS = ("stickers_too_much", "too many stickers")
_SET_MISSING_MARKERS = ("stickerset_invalid",)
_SET_TAKEN_MARKERS = ("occupied",)
_PICTURE_MARKERS = ("sticker_",)  # STICKER_FILE_INVALID, STICKER_VIDEO_LONG, ...: the file is refused
# Errors that mean this bot cannot make stickers for the owner at all.
_REFUSAL_MARKERS = ("peer_id_invalid", "user_id_invalid", "user_is_bot", "not enough rights")


class NotConvertible(Exception):
    """The picture cannot become a sticker Telegram accepts."""


def is_marked(msg: Any) -> bool:
    """Whether the message is a QQ sticker picture that may be sent as a sticker."""
    return (not msg.edit and msg.type in (MsgType.Image, MsgType.Animation) and msg.file is not None
            and not msg.text and not msg.commands
            and (msg.vendor_specific or {}).get(VENDOR_KEY) is True)


def make_sticker(data: bytes) -> tuple[str, bytes, str]:
    """Convert a picture to ``(format, content, filename)`` of a sticker for a sticker set.

    A still picture becomes a WEBP whose longer side is 512 pixels; an animated GIF
    becomes a VP9 WEBM of the same size, at most 3 seconds and 256 KB.

    Raises:
        NotConvertible: the picture cannot become such a sticker.
        Exception: ffmpeg failed or timed out; another try may succeed.
    """
    try:
        image = Image.open(io.BytesIO(data))
        frames = getattr(image, "n_frames", 1)
        if image.format != "GIF" or frames <= 1:
            return "static", _static_sticker(image), "sticker.webp"
        durations = []
        for index in range(frames):
            image.seek(index)
            delay = image.info.get("duration") or 0
            durations.append(delay if delay >= 20 else 100)  # as browsers and ffmpeg play tiny delays
    except (OSError, ValueError, Image.DecompressionBombError) as error:
        raise NotConvertible(f"unreadable picture: {error}") from error
    return "video", _video_sticker(data, len(durations), sum(durations) / 1000), "sticker.webm"


def _sticker_size(width: int, height: int) -> tuple[int, int]:
    scale = STICKER_SIDE / max(width, height)
    return max(1, round(width * scale)), max(1, round(height * scale))


def _static_sticker(image: Image.Image) -> bytes:
    image = image.convert("RGBA")
    image = image.resize(_sticker_size(*image.size), Image.Resampling.LANCZOS)
    for quality in (90, 75, 50):
        out = io.BytesIO()
        image.save(out, "WEBP", quality=quality)
        if out.tell() <= STATIC_LIMIT:
            return out.getvalue()
    raise NotConvertible("still sticker over 512 KB")


def _video_sticker(data: bytes, frames: int, seconds: float) -> bytes:
    factor = min(1.0, VIDEO_SECONDS / seconds) if seconds > 0 else 1.0
    if factor < 1 / MAX_SPEED_UP:
        raise NotConvertible(f"animation of {seconds:.2f} s is too long")
    source_rate = frames / (seconds * factor) if seconds > 0 else 30
    with tempfile.TemporaryDirectory() as directory:
        source = os.path.join(directory, "in.gif")
        target = os.path.join(directory, "out.webm")
        with open(source, "wb") as file:
            file.write(data)
        for quality, highest_rate in VIDEO_ATTEMPTS:
            rate = max(1, min(highest_rate, round(source_rate)))
            utils._run_ffmpeg_command([
                "ffmpeg", "-y", "-loglevel", "error", "-i", source,
                "-vf", (f"setpts=PTS*{factor:.5f},fps={rate},"
                        f"scale={STICKER_SIDE}:{STICKER_SIDE}:force_original_aspect_ratio=decrease"
                        ":force_divisible_by=2:flags=lanczos,format=yuva420p"),
                "-t", f"{VIDEO_SECONDS}", "-an", "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p",
                "-b:v", "0", "-crf", str(quality), "-deadline", "good", "-cpu-used", "4",
                "-row-mt", "1", "-threads", "2", target,
            ])
            with open(target, "rb") as file:
                content = file.read()
            if len(content) <= VIDEO_LIMIT:
                return content
    raise NotConvertible("video sticker over 256 KB")


def sticker_digest(file: IO[bytes]) -> tuple[str, bytes]:
    """The SHA-256 (hex) and the bytes of a message file, which is rewound."""
    data = file.read()
    file.seek(0)
    return hashlib.sha256(data).hexdigest(), data


class _Dropped(Exception):
    """This picture gets no sticker now; nothing is saved, so a later copy tries again."""


class _SetFailed(Exception):
    """No sticker set can be written now; the sticker is sent without one and a later copy tries again."""

    def __init__(self, reason: object, seconds: float = SET_RETRY_SECONDS):
        super().__init__(reason)
        self.seconds = seconds


@dataclass
class _Job:
    digest: str
    data: bytes
    source: str
    repeat: bool
    """The picture was sent before without a set; its sticker now goes into one."""
    done: threading.Event = field(default_factory=threading.Event)
    sticker: InputFile | None = None


class QQStickers:
    """Makes stickers of QQ sticker pictures on one background thread; repeated ones go into the main bot's sets."""

    def __init__(self, db: 'DatabaseManager', bot_factory: Callable[[], telegram.Bot],
                 bot_username: str | None, owner_user_id: int):
        self._db = db
        self._bot_factory = bot_factory
        self._bot_username = bot_username
        self._owner = owner_user_id
        self._available = True
        self._set_index = 1
        self._set_exists: bool | None = None  # None: look the set up before the next write
        self._set_count = 0
        self._queue: deque[_Job] = deque()
        self._pending: set[str] = set()
        self._sets_paused_until = 0.0  # worker thread only
        self._lock = threading.Lock()
        self._wakeup = threading.Condition(self._lock)
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._bot: telegram.Bot | None = None
        self._next_write_at = 0.0

    # -- send path ---------------------------------------------------------

    def sticker(self, file: IO[bytes], source: str) -> str | InputFile | None:
        """What to send for this picture: the file ID of its sticker in a set, a sticker file
        for the sending bot to upload, or ``None`` to send the picture as before.

        A picture not in a set yet waits up to ``WAIT_SECONDS`` for its sticker when no other
        new picture is queued ahead of it; otherwise it is queued for later copies and sent as
        before. ``source`` names the QQ chat and message in the log.
        """
        if not self._available or self._thread is None or self._stopping.is_set():
            return None
        digest, data = sticker_digest(file)
        try:
            row = self._db.get_qq_sticker(digest)
        except peewee.PeeweeException:
            logger.debug("QQ sticker lookup failed; sending the picture as before.", exc_info=True)
            return None
        if row is not None and not row.sent_without_set:
            return row.file_id
        with self._lock:
            if digest in self._pending or len(self._queue) >= QUEUE_SIZE or not self._available:
                return None
            wait = not self._queue
            job = _Job(digest, data, source, repeat=row is not None)
            self._queue.append(job)
            self._pending.add(digest)
            self._wakeup.notify()
        if wait and job.done.wait(WAIT_SECONDS):
            return job.sticker
        return None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        try:
            set_names = self._db.qq_sticker_set_names()
        except peewee.PeeweeException as error:
            self._make_unavailable(f"reading saved stickers failed: {error}")
            return
        self._set_index = highest_set_index(set_names, SET_BASE_NAME, self._bot_username)
        self._thread = threading.Thread(target=self._run, name="ETM QQ sticker maker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop the worker and wait for it for a bounded time; queued pictures are dropped."""
        with self._lock:
            self._stopping.set()
            self._drop_queue()
            self._wakeup.notify_all()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(JOIN_TIMEOUT)

    def _drop_queue(self) -> None:
        while self._queue:
            job = self._queue.popleft()
            self._pending.discard(job.digest)
            job.done.set()

    # -- worker ------------------------------------------------------------

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        try:
            self._bot = self._bot_factory()
            while True:
                with self._lock:
                    while not self._queue and not self._stopping.is_set():
                        self._wakeup.wait()
                    if self._stopping.is_set():
                        return
                    job = self._queue.popleft()
                try:
                    job.sticker = self._make(job)
                except _Dropped as reason:
                    logger.info("No QQ sticker for %s now: %s", job.digest[:16], reason)
                except Exception:
                    logger.info("No QQ sticker for %s now.", job.digest[:16], exc_info=True)
                finally:
                    with self._lock:
                        self._pending.discard(job.digest)
                    job.done.set()
        except Exception:
            logger.warning("QQ sticker worker stopped after an unexpected error.", exc_info=True)
        finally:
            if self._bot is not None:
                with suppress(Exception):
                    self._loop.run_until_complete(self._bot.request.shutdown())
            self._loop.close()

    def _make(self, job: _Job) -> InputFile | None:
        try:
            sticker_format, content, filename = make_sticker(job.data)
            if not job.repeat:
                self._save(job.digest, None, None, sent_without_set=True)
            elif time.monotonic() >= self._sets_paused_until:
                name, file_id = self._add(InputSticker(InputFile(content, filename=filename, attach=True),
                                                       [STICKER_EMOJI], sticker_format))
                self._save(job.digest, file_id, name)
                logger.info("Added QQ sticker %s to sticker set %s.", job.digest[:16], name)
                # This copy is still uploaded: right after the add, Telegram may refuse the file ID to other bots.
        except NotConvertible as reason:
            logger.warning("QQ sticker picture in %s stays a picture: %s", job.source, reason)
            self._save(job.digest, None, None)
            return None
        except _SetFailed as error:
            self._sets_paused_until = time.monotonic() + error.seconds
            logger.warning("Could not add a QQ sticker to a sticker set; stickers are sent without a set "
                           "for %.0f s: %s", error.seconds, error)
        return InputFile(content, filename=filename)  # the sending bot uploads it as a sticker of its own

    def _call(self, coroutine: Coroutine[Any, Any, T]) -> T:
        assert self._loop is not None
        return self._loop.run_until_complete(coroutine)

    def _add(self, sticker: InputSticker) -> tuple[str, str]:
        """Add the sticker to the current set and return ``(set name, file ID)``.

        Raises:
            NotConvertible: Telegram refused the sticker file.
            _SetFailed: no set could be written now.
        """
        assert self._bot is not None
        last_error = ""
        for _ in range(6):
            name = user_emoji_set_name(SET_BASE_NAME, self._set_index, self._bot_username)
            if self._set_exists is None:
                self._look_up(name)
                continue
            if self._set_count >= SET_LIMIT:
                if self._set_index >= MAX_SET_INDEX:
                    self._make_unavailable(f"all {MAX_SET_INDEX} sticker sets are full")
                    raise _Dropped("no sticker set has room")
                self._set_index, self._set_exists = self._set_index + 1, None
                continue
            self._pace()
            count_before = self._set_count if self._set_exists else 0
            try:
                if self._set_exists:
                    self._call(self._bot.add_sticker_to_set(user_id=self._owner, name=name, sticker=sticker))
                else:
                    title = SET_TITLE if self._set_index <= 1 else f"{SET_TITLE} {self._set_index}"
                    self._call(self._bot.create_new_sticker_set(
                        user_id=self._owner, name=name, title=title, stickers=[sticker],
                        sticker_type=Sticker.REGULAR))
            except BadRequest as error:
                text, last_error = error.message.lower(), f": {error}"
                if any(marker in text for marker in _SET_FULL_MARKERS):
                    self._set_count = SET_LIMIT
                    continue
                if any(marker in text for marker in _SET_MISSING_MARKERS + _SET_TAKEN_MARKERS):
                    self._set_exists = None
                    continue
                if any(marker in text for marker in _PICTURE_MARKERS):
                    raise NotConvertible(f"Telegram refused it: {error}") from error
                raise self._set_failed(error) from error
            except TelegramError as error:
                self._set_exists = None  # a lost reply may hide a write that happened
                raise self._set_failed(error) from error
            stickers = self._look_up(name)
            if len(stickers) <= count_before:
                raise _SetFailed(f"sticker set {name} did not grow after the upload")
            return name, stickers[-1].file_id
        raise _SetFailed(f"no sticker set could be written{last_error}")

    def _look_up(self, name: str) -> tuple[Sticker, ...]:
        """Read the set and note whether it exists and how full it is."""
        assert self._bot is not None
        try:
            stickers = self._call(self._bot.get_sticker_set(name)).stickers
        except TelegramError as error:
            if not (isinstance(error, BadRequest)
                    and any(marker in error.message.lower() for marker in _SET_MISSING_MARKERS)):
                raise self._set_failed(error) from error
            self._set_exists, self._set_count = False, 0
            return ()
        self._set_exists, self._set_count = True, len(stickers)
        return stickers

    def _pace(self) -> None:
        delay = self._next_write_at - time.monotonic()
        if delay > 0 and self._stopping.wait(delay):
            raise _Dropped("stopping")
        self._next_write_at = time.monotonic() + WRITE_INTERVAL

    def _set_failed(self, error: TelegramError) -> Exception:
        """What a failed set call raises: the bot may make no stickers at all, or no set can be written now."""
        if isinstance(error, (Forbidden, InvalidToken)) or (
                isinstance(error, BadRequest) and any(marker in error.message.lower() for marker in _REFUSAL_MARKERS)):
            self._make_unavailable(f"Telegram refused to make stickers: {error}")
            return _Dropped(str(error))
        if isinstance(error, RetryAfter):
            value = error.retry_after
            return _SetFailed(error, value.total_seconds() if isinstance(value, datetime.timedelta) else float(value))
        return _SetFailed(error)

    def _save(self, digest: str, file_id: str | None, set_name: str | None, sent_without_set: bool | None = None) -> None:
        if self._stopping.is_set():
            raise _Dropped("stopping")  # the database may be closed
        self._db.add_qq_sticker(digest, file_id, set_name, sent_without_set)

    def _make_unavailable(self, reason: str) -> None:
        with self._lock:
            if not self._available:
                return
            self._available = False
            self._drop_queue()
        logger.warning("QQ stickers are unavailable for this session: %s", reason)
