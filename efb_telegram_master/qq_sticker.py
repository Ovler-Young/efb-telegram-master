"""QQ sticker images sent as Telegram stickers; a sticker that comes again is reused by every bot.

The QQ slave marks a picture that QQ calls a sticker with ``VENDOR_KEY``. Every copy is
queued as a sticker at once, the first one too, and uploaded by the bot that sends the
message. When the same picture comes again, its sticker is also added to one of the main
bot's sticker sets, owned by the first admin; the file ID of the sticker in the set is
saved under the SHA-256 of the picture and sent for every later copy. A sticker in a set
can be sent by every bot with that file ID, so no bot uploads the picture again. While no
set can be written (for example after a flood limit), a later copy tries again.

A still picture is converted before its message is queued. A GIF takes longer: its message
is queued with a name for the sticker, which one background thread makes, and waits for it
for up to ``MAKING_SECONDS``. A sticker that is not there by then, or that a restart lost, is
made when the message is sent. The other messages of the chat do not wait for a sticker.

A picture that cannot become a sticker (too long or too large after conversion, unreadable,
or refused by Telegram) is sent as a photo or GIF, and the reason is logged.
"""

import hashlib
import io
import itertools
import logging
import math
import os
import re
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import IO, TYPE_CHECKING, Any

import peewee
import telegram
from ehforwarderbot.constants import MsgType
from PIL import Image
from telegram import InputFile, InputSticker, Sticker
from telegram.error import TelegramError

from . import utils
from .custom_emoji import (
    Dropped,
    StickerSets,
    has_marker,
    highest_set_index,
    refused_seconds,
)

if TYPE_CHECKING:
    from .db import DatabaseManager

logger = logging.getLogger(__name__)
Made = tuple[str, bytes, str]  # what make_sticker returns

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
LAST_VIDEO_ATTEMPT = (63, 10)
"""Tried after those for a sticker that must fit."""
PENDING_PREFIX = "pending:"
"""A queued sticker that is still a GIF: this prefix and the SHA-256 of the GIF."""
MAKING_SECONDS = 60.0
"""How long a queued message waits for its sticker."""
KEPT_STICKERS = 32
"""Made stickers kept in memory until the messages that wait for them are sent."""
QUEUE_SIZE = 50
JOIN_TIMEOUT = 5.0
SET_RETRY_SECONDS = 600.0
"""How long stickers are sent without a set after a failed set write that names no wait."""
_PICTURE_MARKERS = ("sticker_",)  # STICKER_FILE_INVALID, STICKER_VIDEO_LONG, ...: not in a set


class NotConvertible(Exception):
    """The picture cannot become a sticker Telegram accepts."""


def is_marked(msg: Any) -> bool:
    """Whether the message is a QQ sticker picture that may be sent as a sticker."""
    return (not msg.edit and msg.type in (MsgType.Image, MsgType.Animation) and msg.file is not None
            and not msg.text and not msg.commands
            and (msg.vendor_specific or {}).get(VENDOR_KEY) is True)


def animation(data: bytes, must_fit: bool = False) -> tuple[int, float] | None:
    """The frames and seconds of an animated GIF, or ``None`` for a still picture.

    Of an animation that is too long for a sticker but ``must_fit``, those of its beginning.

    Raises:
        NotConvertible: the picture is unreadable, or too long for a sticker.
    """
    try:
        image = Image.open(io.BytesIO(data))
        frames = getattr(image, "n_frames", 1)
        if image.format != "GIF" or frames <= 1:
            return None
        image.info.pop("background", None)  # Pillow before 10.2 cannot seek if it is outside the palette
        durations = []
        for index in range(frames):
            image.seek(index)
            delay = image.info.get("duration") or 0
            durations.append(delay if delay >= 20 else 100)  # as browsers play tiny delays
    except (OSError, ValueError, Image.DecompressionBombError) as error:
        raise NotConvertible(f"unreadable picture: {error}") from error
    seconds = sum(durations) / 1000
    if seconds > VIDEO_SECONDS * MAX_SPEED_UP:
        if must_fit:
            starts = itertools.accumulate(durations[:-1], initial=0)
            return sum(start < VIDEO_SECONDS * 1000 for start in starts), VIDEO_SECONDS
        raise NotConvertible(f"animation of {seconds:.2f} s is too long")
    return frames, seconds


def make_sticker(data: bytes, must_fit: bool = False) -> tuple[str, bytes, str]:
    """Convert a picture to ``(format, content, filename)`` of a sticker for a sticker set.

    A still picture becomes a WEBP whose longer side is 512 pixels; an animated GIF
    becomes a VP9 WEBM of the same size, at most 3 seconds and 256 KB. One that
    ``must_fit`` is cut if it is too long, gets a lower quality if it is too large, and
    is made at a low CPU priority, as no message waits for it.

    Raises:
        NotConvertible: the picture cannot become such a sticker.
        Exception: ffmpeg failed or timed out; another try may succeed.
    """
    animated = animation(data, must_fit)
    if animated is None:
        return "static", _static_sticker(data), "sticker.webp"
    return "video", _video_sticker(data, *animated, must_fit), "sticker.webm"


def _sticker_size(width: int, height: int) -> tuple[int, int]:
    scale = STICKER_SIDE / max(width, height)
    return max(1, round(width * scale)), max(1, round(height * scale))


def _static_sticker(data: bytes) -> bytes:
    try:
        image = Image.open(io.BytesIO(data)).convert("RGBA")
    except (OSError, ValueError, Image.DecompressionBombError) as error:
        raise NotConvertible(f"unreadable picture: {error}") from error
    image = image.resize(_sticker_size(*image.size), Image.Resampling.LANCZOS)
    for quality in (90, 75, 50):
        out = io.BytesIO()
        image.save(out, "WEBP", quality=quality)
        if out.tell() <= STATIC_LIMIT:
            return out.getvalue()
    raise NotConvertible("still sticker over 512 KB")


def _with_browser_delays(data: bytes) -> bytes:
    """The GIF with 100 ms for each delay of 10 ms, as browsers play it; ffmpeg takes 10 ms as it is, and so
    dropped most frames of such a GIF, or all of them."""
    return re.sub(rb"(?<=\x21\xf9\x04.)\x01\x00(?=.\x00[\x21\x2c])", b"\x0a\x00", data, flags=re.DOTALL)


def _video_sticker(data: bytes, frames: int, seconds: float, must_fit: bool = False) -> bytes:
    factor = min(1.0, VIDEO_SECONDS / seconds) if seconds > 0 else 1.0
    source_rate = frames / (seconds * factor) if seconds > 0 else 30
    with tempfile.TemporaryDirectory() as directory:
        source = os.path.join(directory, "in.gif")
        target = os.path.join(directory, "out.webm")
        with open(source, "wb") as file:
            file.write(_with_browser_delays(data))
        for quality, highest_rate in (*VIDEO_ATTEMPTS, LAST_VIDEO_ATTEMPT) if must_fit else VIDEO_ATTEMPTS:
            rate = max(1, min(highest_rate, round(source_rate)))
            utils._run_ffmpeg_command([
                *(["nice"] if must_fit else []), "ffmpeg", "-y", "-loglevel", "error",
                "-abort_on", "empty_output_stream", "-i", source,  # else a video without frames is a success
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


class _SetFailed(Exception):
    """No sticker set can be written now; stickers are sent without one and a later copy tries again."""

    def __init__(self, reason: object, seconds: float = SET_RETRY_SECONDS) -> None:
        super().__init__(reason)
        self.seconds = seconds


class QQStickers:
    """Makes stickers of QQ sticker pictures; repeated ones go into the main bot's sets.

    One background thread converts GIFs and writes the sets. ``wake`` is called when a sticker
    that a queued message waits for is made.
    """

    def __init__(self, db: 'DatabaseManager', bot_factory: Callable[[], telegram.Bot],
                 bot_username: str | None, owner_user_id: int, wake: Callable[[], object]) -> None:
        self._db = db
        self._bot_factory = bot_factory
        self._bot_username = bot_username
        self._owner = owner_user_id
        self._wake = wake
        self._set_index = 1
        self._queue: deque[tuple[str, bytes, Made | None]] = deque()
        self._pending: set[str] = set()
        self._made: dict[str, Made | str] = {}  # by digest: the sticker, or why there is none
        self._sets_paused_until = 0.0  # worker thread only
        self._lock = threading.Lock()
        self._wakeup = threading.Condition(self._lock)
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None
        self._sets: StickerSets  # the worker's own

    # -- send path ---------------------------------------------------------

    def sticker(self, file: IO[bytes], source: str, shop_id: str | None = None) -> str | InputFile | None:
        """What to queue for this picture: the file ID of its sticker in a set, a sticker file for
        the sending bot to upload, or for a GIF a name that ``sticker_file`` turns into that file.
        A sticker of QQ's shop with this ID comes from the pack of its series if there is one.

        ``None`` sends the picture itself; the reason is logged with ``source``, which names the
        QQ chat and message.
        """
        try:
            digest, data = sticker_digest(file)
            try:
                row = (self._db.get_qq_sticker(shop_id) if shop_id else None) or self._db.get_qq_sticker(digest)
            except peewee.PeeweeException:
                logger.debug("QQ sticker lookup failed; making the sticker again.", exc_info=True)
                row = None
            if row is not None and row.file_id:
                return row.file_id
            if animation(data) is None:
                made = make_sticker(data)
                self._submit(digest, data, made)
                return InputFile(made[1], filename=made[2])
            if row is not None and not row.sent_without_set:
                raise NotConvertible("an earlier copy could not become a sticker")
            self._submit(digest, data)
            return PENDING_PREFIX + digest
        except Exception as error:
            logger.warning("QQ sticker picture in %s is sent as a picture: %s", source, error,
                           exc_info=not isinstance(error, NotConvertible))
            return None

    def _submit(self, digest: str, data: bytes, made: Made | None = None) -> None:
        with self._lock:
            if (self._thread is None or self._stopping.is_set() or digest in self._pending
                    or len(self._queue) >= QUEUE_SIZE):
                return
            if isinstance(self._made.get(digest), str):
                del self._made[digest]  # try again for this copy
            self._queue.append((digest, data, made))
            self._pending.add(digest)
            self._wakeup.notify()

    def is_making(self, sticker: str) -> bool:
        """Whether the message with this queued sticker name should wait for the background thread."""
        digest = sticker.removeprefix(PENDING_PREFIX)
        with self._lock:
            return digest in self._pending and digest not in self._made

    def sticker_file(self, sticker: str, picture: Callable[[], bytes]) -> InputFile:
        """The file of a queued sticker name, made now from its picture if it is not there.

        Raises:
            Exception: it cannot be made.
        """
        digest = sticker.removeprefix(PENDING_PREFIX)
        with self._lock:
            made = self._made.get(digest)
        if made is None:
            made = self._convert(digest, picture())
        if isinstance(made, str):
            raise NotConvertible(made)
        return InputFile(made[1], filename=made[2])

    def _convert(self, digest: str, data: bytes) -> Made:
        """Make the sticker and keep it, or the reason there is none, for the messages that wait for it."""
        try:
            made = make_sticker(data)
        except Exception as error:
            self._keep(digest, str(error))
            raise
        self._keep(digest, made)
        return made

    def _keep(self, digest: str, made: Made | str) -> None:
        with self._lock:
            self._made[digest] = made
            if len(self._made) > KEPT_STICKERS:
                del self._made[next(iter(self._made))]
        self._wake()

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        try:
            set_names = self._db.qq_sticker_set_names()
        except peewee.PeeweeException as error:
            self._pause_sets(_SetFailed(f"reading saved stickers failed: {error}", math.inf))
        else:
            self._set_index = highest_set_index(set_names, SET_BASE_NAME, self._bot_username)
        self._thread = threading.Thread(target=self._run, name="ETM QQ sticker maker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop the worker and wait for it for a bounded time.

        Queued pictures are dropped but stay pending, so their messages wait for the next start.
        """
        with self._lock:
            self._stopping.set()
            self._queue.clear()
            self._wakeup.notify_all()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(JOIN_TIMEOUT)

    # -- worker ------------------------------------------------------------

    def _run(self) -> None:
        self._sets = StickerSets(
            bot=self._bot_factory(), owner=self._owner, base_name=SET_BASE_NAME, bot_username=self._bot_username,
            limit=SET_LIMIT, sticker_type=Sticker.REGULAR, index=self._set_index,
            title=lambda index: SET_TITLE if index <= 1 else f"{SET_TITLE} {index}", stopping=self._stopping)
        try:
            while True:
                with self._lock:
                    while not self._queue and not self._stopping.is_set():
                        self._wakeup.wait()
                    if self._stopping.is_set():
                        return
                    digest, data, made = self._queue.popleft()
                try:
                    self._make(digest, data, made)
                except Dropped as reason:
                    logger.info("QQ sticker %s goes into no set now: %s", digest[:16], reason)
                except Exception:
                    logger.info("QQ sticker %s was not made or saved now.", digest[:16], exc_info=True)
                finally:
                    with self._lock:
                        self._pending.discard(digest)
        finally:
            self._sets.close()

    def _make(self, digest: str, data: bytes, made: Made | None) -> None:
        """Make the sticker if it is not made yet, then put a repeated one into a set."""
        if made is None:
            with self._lock:
                kept = self._made.get(digest)
            try:
                made = kept if isinstance(kept, tuple) else self._convert(digest, data)
            except NotConvertible:
                self._save(digest, None, None)
                return
        if self._stopping.is_set():
            return  # the database may be closed
        row = self._db.get_qq_sticker(digest)
        if row is None or not (row.file_id or row.sent_without_set):
            self._save(digest, None, None, sent_without_set=True)
        elif not row.file_id and time.monotonic() >= self._sets_paused_until:
            sticker_format, content, filename = made
            try:
                name, file_id = self._add(InputSticker(InputFile(content, filename=filename, attach=True),
                                                       [STICKER_EMOJI], sticker_format))
            except _SetFailed as error:
                self._pause_sets(error)
                return
            self._save(digest, file_id, name)
            logger.info("Added QQ sticker %s to sticker set %s.", digest[:16], name)

    def _pause_sets(self, error: _SetFailed) -> None:
        self._sets_paused_until = time.monotonic() + error.seconds
        logger.warning("QQ stickers are sent without a sticker set %s: %s",
                       "until the next start" if error.seconds == math.inf else f"for {error.seconds:.0f} s", error)

    def _add(self, sticker: InputSticker) -> tuple[str, str]:
        """Add the sticker to the current set and return ``(set name, file ID)``.

        Raises:
            Dropped: Telegram refused the sticker file in a set.
            _SetFailed: no set could be written now.
        """
        try:
            name, position = self._sets.add(sticker)
            stickers = self._sets.read(name)
        except TelegramError as error:
            if has_marker(error, _PICTURE_MARKERS):
                raise Dropped(f"Telegram refused it: {error}") from error
            raise self._set_failed(error) from error
        if len(stickers) <= position:
            raise _SetFailed(f"sticker set {name} did not grow after the upload")
        return name, stickers[-1].file_id

    @staticmethod
    def _set_failed(error: TelegramError) -> _SetFailed:
        """What a failed set call raises: the bot may make no sets at all, or no set can be written now."""
        return _SetFailed(error, refused_seconds(error) or SET_RETRY_SECONDS)

    def _save(self, digest: str, file_id: str | None, set_name: str | None, sent_without_set: bool | None = None) -> None:
        if self._stopping.is_set():
            raise Dropped("stopping")  # the database may be closed
        self._db.add_qq_sticker(digest, file_id, set_name, sent_without_set)
