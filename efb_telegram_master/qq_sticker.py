"""QQ sticker images sent as Telegram stickers, each uploaded once and reused by every bot.

The QQ slave marks a picture that QQ calls a sticker with ``VENDOR_KEY``. The first
time a picture arrives, it is converted and added to one of the main bot's sticker
sets, owned by the first admin; the file ID of the sticker in the set is saved under
the SHA-256 of the picture and sent for every later copy. A sticker in a set can be
sent by every bot with that file ID, so no bot uploads the picture again.

Pictures that cannot become a sticker (too long or too large after conversion,
unreadable, or refused by Telegram) are saved as refused and keep being sent as
photos or GIFs. Conversion and uploads run on one background thread; a message waits
for its sticker only for a bounded time, and only when that thread is idle.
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
FILE_ID_KEY = "_qq_sticker_file_id"
"""The sticker's file ID, stored on the message while it is sent."""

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
MAX_SET_INDEX = 99_999
_SET_FULL_MARKERS = ("stickers_too_much", "too many stickers")
_SET_MISSING_MARKERS = ("stickerset_invalid",)
_SET_TAKEN_MARKERS = ("occupied",)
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


@dataclass
class _Job:
    digest: str
    data: bytes
    done: threading.Event = field(default_factory=threading.Event)
    file_id: str | None = None


class QQStickers:
    """Turns QQ sticker pictures into stickers of the main bot's sets on one background thread."""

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
        self._busy = False
        self._paused_until = 0.0
        self._lock = threading.Lock()
        self._wakeup = threading.Condition(self._lock)
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._bot: telegram.Bot | None = None
        self._next_write_at = 0.0

    # -- send path ---------------------------------------------------------

    def file_id(self, file: IO[bytes]) -> str | None:
        """The file ID of the sticker made from this picture, or ``None`` to send the picture as before.

        A picture seen for the first time waits up to ``WAIT_SECONDS`` for its sticker when the
        worker is idle; otherwise it is queued for later copies and sent as before.
        """
        if not self._available or self._thread is None or self._stopping.is_set():
            return None
        digest, data = sticker_digest(file)
        try:
            known, file_id = self._db.get_qq_sticker(digest)
        except peewee.PeeweeException:
            logger.debug("QQ sticker lookup failed; sending the picture as before.", exc_info=True)
            return None
        if known:
            return file_id
        with self._lock:
            if (digest in self._pending or len(self._queue) >= QUEUE_SIZE
                    or time.monotonic() < self._paused_until or not self._available):
                return None
            idle = not self._queue and not self._busy
            job = _Job(digest, data)
            self._queue.append(job)
            self._pending.add(digest)
            self._wakeup.notify()
        if idle and job.done.wait(WAIT_SECONDS):
            return job.file_id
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
                    self._busy = True
                try:
                    job.file_id = self._make(job)
                except _Dropped as reason:
                    logger.info("No QQ sticker for %s now: %s", job.digest[:16], reason)
                except Exception:
                    logger.info("No QQ sticker for %s now.", job.digest[:16], exc_info=True)
                finally:
                    with self._lock:
                        self._pending.discard(job.digest)
                        self._busy = False
                    job.done.set()
        except Exception:
            logger.warning("QQ sticker worker stopped after an unexpected error.", exc_info=True)
        finally:
            if self._bot is not None:
                with suppress(Exception):
                    self._loop.run_until_complete(self._bot.request.shutdown())
            self._loop.close()

    def _make(self, job: _Job) -> str | None:
        try:
            sticker_format, content, filename = make_sticker(job.data)
        except NotConvertible as reason:
            logger.info("QQ picture %s stays a picture: %s", job.digest[:16], reason)
            self._save(job.digest, None, None)
            return None
        added = self._add(InputSticker(InputFile(content, filename=filename, attach=True), [STICKER_EMOJI], sticker_format))
        if added is None:
            self._save(job.digest, None, None)
            return None
        name, file_id = added
        self._save(job.digest, file_id, name)
        logger.info("Added QQ sticker %s to sticker set %s.", job.digest[:16], name)
        return file_id

    def _call(self, coroutine: Coroutine[Any, Any, T]) -> T:
        assert self._loop is not None
        return self._loop.run_until_complete(coroutine)

    def _add(self, sticker: InputSticker) -> tuple[str, str] | None:
        """Add the sticker to the current set and return ``(set name, file ID)``; ``None`` if Telegram refuses it."""
        assert self._bot is not None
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
                text = error.message.lower()
                if any(marker in text for marker in _SET_FULL_MARKERS):
                    self._set_count = SET_LIMIT
                    continue
                if any(marker in text for marker in _SET_MISSING_MARKERS + _SET_TAKEN_MARKERS):
                    self._set_exists = None
                    continue
                self._telegram_failed(error)
                logger.info("Telegram refused a QQ sticker: %s", error)
                return None
            except TelegramError as error:
                self._set_exists = None  # a lost reply may hide a write that happened
                self._telegram_failed(error)
                raise _Dropped(f"Telegram error: {error}") from error
            stickers = self._look_up(name)
            if len(stickers) <= count_before:
                raise _Dropped(f"sticker set {name} did not grow after the upload")
            return name, stickers[-1].file_id
        raise _Dropped("no sticker set could be written")

    def _look_up(self, name: str) -> tuple[Sticker, ...]:
        """Read the set and note whether it exists and how full it is."""
        assert self._bot is not None
        try:
            stickers = self._call(self._bot.get_sticker_set(name)).stickers
        except BadRequest as error:
            if not any(marker in error.message.lower() for marker in _SET_MISSING_MARKERS):
                raise _Dropped(f"reading sticker set {name} failed: {error}") from error
            self._set_exists, self._set_count = False, 0
            return ()
        except TelegramError as error:
            self._telegram_failed(error)
            raise _Dropped(f"reading sticker set {name} failed: {error}") from error
        self._set_exists, self._set_count = True, len(stickers)
        return stickers

    def _pace(self) -> None:
        delay = self._next_write_at - time.monotonic()
        if delay > 0 and self._stopping.wait(delay):
            raise _Dropped("stopping")
        self._next_write_at = time.monotonic() + WRITE_INTERVAL

    def _telegram_failed(self, error: TelegramError) -> None:
        if isinstance(error, (Forbidden, InvalidToken)) or (
                isinstance(error, BadRequest) and any(marker in error.message.lower() for marker in _REFUSAL_MARKERS)):
            self._make_unavailable(f"Telegram refused to make stickers: {error}")
            raise _Dropped(str(error))
        if isinstance(error, RetryAfter):
            value = error.retry_after
            seconds = value.total_seconds() if isinstance(value, datetime.timedelta) else float(value)
            with self._lock:
                self._paused_until = time.monotonic() + seconds
            self._next_write_at = max(self._next_write_at, time.monotonic() + seconds)

    def _save(self, digest: str, file_id: str | None, set_name: str | None) -> None:
        if self._stopping.is_set():
            raise _Dropped("stopping")  # the database may be closed
        self._db.add_qq_sticker(digest, file_id, set_name)

    def _make_unavailable(self, reason: str) -> None:
        with self._lock:
            if not self._available:
                return
            self._available = False
            self._drop_queue()
        logger.warning("QQ stickers are unavailable for this session: %s", reason)
