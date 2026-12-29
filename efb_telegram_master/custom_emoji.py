"""Custom emoji for slave users: configuration, saved ids, and the in-memory lookup.

Earlier releases generated one custom emoji per slave user from the user's avatar
and saved its id in the ``useremojicache`` table (and, before that, in
``topiciconcache``). This module reads those rows once at startup into a dict, so
that sending a message needs only a dict lookup, never database or network work.
Emoji for new users are created on one background thread (``UserEmojiCreator``),
which also replaces an author's emoji when their avatar has changed.

``StickerSets`` puts the emoji, and the stickers of ``qq_sticker``, into sticker sets.
"""

import asyncio
import datetime
import hashlib
import html
import io
import logging
import math
import re
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Coroutine, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, BinaryIO

import telegram
from ehforwarderbot.exceptions import EFBOperationNotSupported
from PIL import Image
from telegram import InputSticker, Sticker
from telegram.error import (
    BadRequest,
    Forbidden,
    InvalidToken,
    RetryAfter,
    TelegramError,
)

if TYPE_CHECKING:
    from .db import DatabaseManager

logger = logging.getLogger(__name__)

DEFAULT_STICKER_SET_NAME = "etm_user_avatars"
MAX_STICKER_SET_NAME_LENGTH = 64

# One of these is stored as the sticker's emoji and shown as the fallback text.
FALLBACK_EMOJIS = ("😀", "🙂", "😄", "😊", "😎", "🤖", "💬", "📨", "📌", "⭐")

USER_KEY_PREFIX = "member-user:"
USER_AVATAR_KEY_PREFIX = "member:"
PLACEHOLDER_KEY_PREFIX = "member-placeholder:"

USER_EMOJI_TABLE = "useremojicache"
TOPIC_ICON_TABLE = "topiciconcache"

_HASH_SUFFIX = re.compile(r"^(.+):[0-9A-Fa-f]{64}$")
_BARE_HASH = re.compile(r"^[0-9A-Fa-f]{64}$")

# Key formats written by earlier releases, as counted in the startup log.
KEY_BARE_HASH = "bare-hash"
KEY_MEMBER_HASH = "member:uid:hash"
KEY_USER = "member-user:uid"
KEY_USER_HASH = "member-user:uid:hash"
KEY_PLACEHOLDER = "member-placeholder"
KEY_UNKNOWN = "unknown"


def fallback_emoji(uid: str) -> str:
    """The emoji character stored with a user's sticker, chosen from the user id."""
    return FALLBACK_EMOJIS[hashlib.sha1(uid.encode("utf-8")).digest()[0] % len(FALLBACK_EMOJIS)]


def user_emoji_set_name(base_name: str, index: int, bot_username: str | None) -> str:
    """Sticker set name ``<base>[_<index>]_by_<bot username>`` (at most 64 characters).

    The index is omitted for the first set. A ``_by_<bot username>`` already
    present on ``base_name`` is not repeated.
    """
    suffix = f"_by_{bot_username}" if bot_username else ""
    if suffix and base_name.lower().endswith(suffix.lower()):
        base_name = base_name[:-len(suffix)]
    base_name = base_name.rstrip("_") or "etm"
    index_suffix = "" if index <= 1 else f"_{index}"
    max_base_len = MAX_STICKER_SET_NAME_LENGTH - len(index_suffix) - len(suffix)
    return f"{base_name[:max_base_len].rstrip('_')}{index_suffix}{suffix}"


def _id_map(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {str(key): item for key, item in value.items() if isinstance(item, str) and item}


@dataclass(frozen=True)
class CustomEmojiConfig:
    """The ``user_emoji`` section and per-bot opt-ins."""

    enabled: bool = True
    sticker_set_name: str = DEFAULT_STICKER_SET_NAME
    owner_user_id: int | None = None
    custom_emoji_ids: Mapping[str, str] = field(default_factory=dict)
    auxiliary_tokens: frozenset[str] = frozenset()
    """Tokens of the ``auxiliary_bots`` entries with ``custom_emoji: true``."""

    @classmethod
    def from_channel_config(cls, config: Mapping[str, Any]) -> 'CustomEmojiConfig':
        section: Any = config.get("user_emoji")
        present = isinstance(section, Mapping)
        if not isinstance(section, Mapping):
            section = dict[str, object]()
        name = section.get("sticker_set_name", DEFAULT_STICKER_SET_NAME)
        if not isinstance(name, str) or not name:
            name = DEFAULT_STICKER_SET_NAME
        owner = section.get("owner_user_id")
        if not isinstance(owner, int) or isinstance(owner, bool):
            admins = config.get("admins")
            owner = admins[0] if isinstance(admins, list) and admins and isinstance(admins[0], int) else None
        auxiliary = config.get("auxiliary_bots")
        return cls(
            enabled=present and bool(section.get("enabled", True)),
            sticker_set_name=name,
            owner_user_id=owner,
            custom_emoji_ids=_id_map(section.get("custom_emoji_ids")),
            auxiliary_tokens=frozenset(
                entry["token"] for entry in auxiliary if isinstance(entry, Mapping)
                and entry.get("custom_emoji") is True and isinstance(entry.get("token"), str)
            ) if isinstance(auxiliary, list) else frozenset(),
        )


@dataclass(frozen=True)
class UserEmoji:
    custom_emoji_id: str
    fallback: str


@dataclass(frozen=True)
class SavedEmoji:
    """The saved emoji of a user, as the avatar check needs it."""

    custom_emoji_id: str
    sticker_set_name: str | None
    avatar_hash: str | None
    """Fingerprint of the avatar the emoji shows; ``None`` for an emoji made by an earlier release, which is remade."""


def _timestamp(value: Any) -> float:
    """Seconds for a stored timestamp, whether the column returned a datetime or text; 0 if unreadable."""
    if isinstance(value, datetime.datetime):
        return value.timestamp()
    if isinstance(value, str):
        try:
            return datetime.datetime.fromisoformat(value).timestamp()
        except ValueError:
            return 0.0
    return 0.0


def classify_key(key: str) -> tuple[str, str | None, bool]:
    """Return ``(format, user uid, uid is saved without an avatar hash)`` for a cache key."""
    if key.startswith(USER_KEY_PREFIX):
        rest = key[len(USER_KEY_PREFIX):]
        hashed = _HASH_SUFFIX.match(rest)
        if hashed:
            return KEY_USER_HASH, hashed.group(1), False
        return (KEY_USER, rest, True) if rest else (KEY_UNKNOWN, None, False)
    if key.startswith(USER_AVATAR_KEY_PREFIX):
        hashed = _HASH_SUFFIX.match(key[len(USER_AVATAR_KEY_PREFIX):])
        return (KEY_MEMBER_HASH, hashed.group(1), False) if hashed else (KEY_UNKNOWN, None, False)
    if key.startswith(PLACEHOLDER_KEY_PREFIX):
        return KEY_PLACEHOLDER, None, False
    if _BARE_HASH.match(key):
        return KEY_BARE_HASH, None, False
    return KEY_UNKNOWN, None, False


class CustomEmojiStore:
    """Slave user id -> custom emoji, held in memory.

    ``lookup`` only reads a dict, so it is safe on the send path and while a
    background thread calls ``record``.
    """

    def __init__(self, db: 'DatabaseManager', config: CustomEmojiConfig) -> None:
        self._db = db
        self.config = config
        self._index: dict[str, str] = {}  # uid -> custom emoji id
        self._saved: dict[str, SavedEmoji] = {}  # uid -> saved generated emoji (never a configured one)
        self.sticker_set_names: frozenset[str] = frozenset()
        """Sticker set names found in the saved rows."""
        self._write_lock = threading.Lock()

    def load(self) -> None:
        """Read both legacy tables once and build the index. Call before the store is shared."""
        rows = self._db.read_custom_emoji_rows()
        user_rows = rows.get(USER_EMOJI_TABLE, [])
        topic_rows = rows.get(TOPIC_ICON_TABLE, [])
        counts: dict[str, Counter[str]] = {USER_EMOJI_TABLE: Counter(), TOPIC_ICON_TABLE: Counter()}
        # uid -> (rank, -timestamp, saved emoji); the smallest rank and newest row win.
        best: dict[str, tuple[int, float, SavedEmoji]] = {}
        set_names: set[str] = set()
        for table, table_rows, direct_rank in ((USER_EMOJI_TABLE, user_rows, 1), (TOPIC_ICON_TABLE, topic_rows, 2)):
            for key, emoji_id, updated_at, set_name, avatar_hash in table_rows:
                key_format, uid, direct = classify_key(key)
                if set_name:
                    set_names.add(set_name)
                counts[table][key_format] += 1
                if uid is None or not emoji_id:
                    continue
                current = best.get(uid)
                if direct:
                    candidate = (direct_rank, 0.0, SavedEmoji(emoji_id, set_name, avatar_hash))
                elif current is not None and current[0] < 3:
                    continue  # a saved row for the user itself wins; skip reading the timestamp
                else:
                    candidate = (3, -_timestamp(updated_at), SavedEmoji(emoji_id, set_name, None))
                if current is None or candidate[:2] < current[:2]:
                    best[uid] = candidate
        # Turned off, only the ids written in the configuration are used.
        saved = {uid: emoji for uid, (_, _, emoji) in best.items()
                 if uid not in self.config.custom_emoji_ids} if self.config.enabled else {}
        index = {uid: emoji.custom_emoji_id for uid, emoji in saved.items()}
        index.update(self.config.custom_emoji_ids)
        self._index = index
        self._saved = saved
        self.sticker_set_names = frozenset(set_names)
        logger.info(
            "Custom emoji cache loaded: %s users (%s from configuration), %s",
            len(index), len(self.config.custom_emoji_ids),
            "; ".join(f"{table}: {len(table_rows)} rows ({self._format_counts(counts[table])})"
                      for table, table_rows in ((USER_EMOJI_TABLE, user_rows), (TOPIC_ICON_TABLE, topic_rows))),
        )

    @staticmethod
    def _format_counts(counts: Mapping[str, int]) -> str:
        return ", ".join(f"{name}={count}" for name, count in sorted(counts.items())) or "none"

    def lookup(self, uid: str) -> UserEmoji | None:
        emoji_id = self._index.get(uid)
        return UserEmoji(emoji_id, fallback_emoji(uid)) if emoji_id else None

    def saved(self, uid: str) -> SavedEmoji | None:
        """The generated emoji saved for ``uid``; ``None`` for configured ids and unknown users."""
        return self._saved.get(uid)

    def record(self, uid: str, custom_emoji_id: str, sticker_set_name: str, avatar_hash: str | None) -> UserEmoji:
        """Save a new emoji for ``uid`` as ``member-user:<uid>`` and make it available to ``lookup``.

        A row that already exists for that key is kept as it is, and its emoji is the one used.
        """
        with self._write_lock:
            stored = SavedEmoji(*self._db.add_user_emoji_cache(
                USER_KEY_PREFIX + uid, custom_emoji_id, sticker_set_name, avatar_hash))
            if stored.custom_emoji_id != custom_emoji_id:
                logger.warning("Custom emoji row for user %s already exists; keeping the saved one.", uid)
            if uid not in self.config.custom_emoji_ids:
                self._index[uid] = stored.custom_emoji_id
                self._saved[uid] = stored
            return self.lookup(uid)  # type: ignore[return-value]

    def replace(self, uid: str, custom_emoji_id: str, sticker_set_name: str, avatar_hash: str) -> None:
        """Save the emoji made from ``uid``'s changed avatar in the ``member-user:<uid>`` row and use it from now on."""
        with self._write_lock:
            self._db.replace_user_emoji_cache(USER_KEY_PREFIX + uid, custom_emoji_id, sticker_set_name, avatar_hash)
            self._saved[uid] = SavedEmoji(custom_emoji_id, sticker_set_name, avatar_hash)
            self._index[uid] = custom_emoji_id


_EMOJI_TAG = re.compile(r'<tg-emoji emoji-id="[^"<>]*">([^<]*)</tg-emoji>')

BODY_EMOJI_VENDOR_KEY = "blueset.telegram.custom_emoji"
"""A slave may list custom emoji in a message's text under this ``vendor_specific`` key.

The value is a list of ``(start, end, custom_emoji_id)``: ``start`` and ``end`` are offsets into
``message.text`` as Python string indices, like the keys of ``substitutions``, and the text in that
range is the emoji stored with the sticker, which is shown wherever the custom emoji cannot be.
"""


def custom_emoji_tag(custom_emoji_id: str, fallback: str) -> str:
    """HTML for a custom emoji, showing ``fallback`` where custom emoji are not shown."""
    return f'<tg-emoji emoji-id="{html.escape(custom_emoji_id)}">{html.escape(fallback)}</tg-emoji>'


def body_custom_emoji(message: Any) -> dict[tuple[int, int], str]:
    """The custom emoji a slave listed in a message's text, keyed by range like ``substitutions``.

    Entries that are malformed, outside the text, or overlap a mention or an earlier entry are left out;
    their text is then shown as it is.
    """
    listed = (getattr(message, "vendor_specific", None) or {}).get(BODY_EMOJI_VENDOR_KEY)
    if not isinstance(listed, (list, tuple)):
        return {}
    length = len(message.text or "")
    taken = list(getattr(message, "substitutions", None) or {})
    ranges: dict[tuple[int, int], str] = {}
    for entry in listed:
        if (isinstance(entry, (list, tuple)) and len(entry) == 3
                and type(entry[0]) is int and type(entry[1]) is int
                and 0 <= entry[0] < entry[1] <= length and isinstance(entry[2], str) and entry[2]
                and not any(entry[0] < end and start < entry[1] for start, end in taken)):
            ranges[(entry[0], entry[1])] = entry[2]
            taken.append((entry[0], entry[1]))
    return ranges


class AuthorEmojiHeader(str):
    """A group message header that names an author whose custom emoji is known.

    As text it is the plain header, with the author's fallback emoji where the
    custom emoji goes, so every place that uses the header as text keeps working.
    An HTML send asks ``html_with_emoji`` for the header with the custom emoji tag.
    """

    emoji: UserEmoji
    offset: int

    def __new__(cls, text: str, emoji: UserEmoji, offset: int) -> 'AuthorEmojiHeader':
        header = super().__new__(cls, text)
        header.emoji = emoji
        header.offset = offset
        return header

    def html_with_emoji(self) -> str:
        """The header as HTML: text escaped, the fallback emoji replaced by its custom emoji tag."""
        end = self.offset + len(self.emoji.fallback)
        tag = custom_emoji_tag(self.emoji.custom_emoji_id, self.emoji.fallback)
        return html.escape(self[:self.offset]) + tag + html.escape(self[end:])


class DatedHeader(str):
    """A message header followed by the time its message was first sent, which an HTML send shows in monospace."""

    header: str
    timestamp: str

    def __new__(cls, header: str, timestamp: str) -> 'DatedHeader':
        dated = super().__new__(cls, f"{header} {timestamp}".lstrip())
        dated.header = header
        dated.timestamp = timestamp
        return dated

    def html_with_emoji(self) -> str:
        """The header as HTML, with the author's custom emoji if the header has one."""
        header = self.header
        header_html = header.html_with_emoji() if isinstance(header, AuthorEmojiHeader) else html.escape(header)
        return f"{header_html} <code>{self.timestamp}</code>".lstrip()


def strip_custom_emoji_tag(content: str) -> str:
    """Replace every custom emoji tag the bridge wrote, in a header or a message body, with its fallback emoji.

    Message text is escaped when it is queued, so a tag typed by a user never
    matches and what the user wrote is never changed.
    """
    return _EMOJI_TAG.sub(r"\1", content)


class AuthorEmojiState(Enum):
    ABSENT = "absent"
    QUEUED = "queued"
    CREATING = "creating"
    READY = "ready"
    """Saved: loaded from a row at startup, or created and recorded in this session."""
    FAILED = "failed"
    """Creating or replacing failed; a new request or check is accepted only after the author's retry time."""
    CHECK_QUEUED = "check queued"
    """A ready author's avatar check waits for the worker."""
    CHECKING = "checking"
    """The worker loads the avatar and compares it with the one the saved emoji shows."""


class FeatureState(Enum):
    ENABLED = "enabled"
    DISABLED_BY_CONFIG = "disabled-by-config"
    UNAVAILABLE = "unavailable"
    """Telegram refused the bot, or saving keeps failing; no more emoji are created this session."""


STICKER_SET_LIMIT = 200
QUEUE_SIZE = 100
CHECK_QUEUE_SIZE = 50
# Each check downloads the avatar from the slave channel; avatars change rarely, and a late refresh only
# affects later messages. A message from a private chat checks its author sooner than one from a group.
GROUP_AVATAR_RECHECK_INTERVAL = 7 * 24 * 3600.0
PRIVATE_AVATAR_RECHECK_INTERVAL = 24 * 3600.0
WRITE_INTERVAL = 1.0
RETRY_BASE = 600.0
RETRY_CAP = 12 * 3600.0
SAVE_FAILURE_LIMIT = 3
JOIN_TIMEOUT = 5.0
CUSTOM_EMOJI_SIZE = 100
_SET_FULL_MARKERS = ("stickers_too_much", "too many stickers")
_SET_MISSING_MARKERS = ("stickerset_invalid",)
# The sticker may still go into this set or another one: look again.
_SET_CHANGED_MARKERS = (*_SET_FULL_MARKERS, *_SET_MISSING_MARKERS, "occupied")
# Errors that mean this bot cannot make stickers for the owner at all.
_REFUSAL_MARKERS = ("peer_id_invalid", "user_id_invalid", "user_is_bot", "not enough rights")


def has_marker(error: TelegramError, markers: Iterable[str]) -> bool:
    return isinstance(error, BadRequest) and any(marker in error.message.lower() for marker in markers)


def refused_seconds(error: TelegramError) -> float:
    """How long Telegram takes no more stickers: 0 if it names no wait, no end if it takes none from this bot."""
    if isinstance(error, (Forbidden, InvalidToken)) or has_marker(error, _REFUSAL_MARKERS):
        return math.inf
    if isinstance(error, RetryAfter):
        value = error.retry_after
        return value.total_seconds() if isinstance(value, datetime.timedelta) else float(value)
    return 0.0


def user_emoji_set_index(name: str, base_name: str, bot_username: str | None) -> int | None:
    """The ``n`` for which ``user_emoji_set_name(base_name, n, bot_username)`` is ``name``; ``None`` if there is none."""
    match = re.search(r"_(\d+)_by_[^_]", name) if bot_username else re.search(r"_(\d+)$", name)
    for index in (int(match.group(1)), 1) if match else (1,):
        if user_emoji_set_name(base_name, index, bot_username).lower() == name.lower():
            return index
    return None


def highest_set_index(set_names: Iterable[str], base_name: str, bot_username: str | None) -> int:
    """The largest ``n`` such that ``user_emoji_set_name(base_name, n, bot_username)`` is in ``set_names``; 1 if none."""
    return max([1] + [index for name in set_names
                      if (index := user_emoji_set_index(name, base_name, bot_username)) is not None])


def make_avatar_png(picture: BinaryIO) -> tuple[bytes, str]:
    """Crop the picture to a centred square and scale it to a 100x100 PNG.

    Returns the PNG and a fingerprint of its pixels, which does not depend on how the PNG is encoded.
    """
    picture.seek(0)
    image = Image.open(picture).convert("RGBA")
    side = min(image.size)
    left = (image.size[0] - side) // 2
    top = (image.size[1] - side) // 2
    image = image.crop((left, top, left + side, top + side))
    image = image.resize((CUSTOM_EMOJI_SIZE, CUSTOM_EMOJI_SIZE), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue(), hashlib.sha256(image.tobytes()).hexdigest()


@dataclass
class _Author:
    state: AuthorEmojiState = AuthorEmojiState.ABSENT
    failures: int = 0
    retry_at: float = 0.0
    load_avatar: Callable[[], BinaryIO] | None = None
    added_to: tuple[str, int] | None = None
    """(set name, position in the set) of the sticker added for this author, while its custom emoji id is still to be read back."""
    unsaved: tuple[str, str] | None = None
    """(custom emoji id, set name) uploaded to Telegram but not saved yet."""
    avatar_hash: str | None = None
    """Fingerprint of the avatar the new emoji is made from."""
    replaces: SavedEmoji | None = None
    """The saved emoji of an author whose avatar changed; the new emoji takes its place."""
    png: bytes | None = None
    """The changed avatar as a sticker, kept until the replacement is saved."""
    replaced: tuple[str, int, frozenset[str]] | None = None
    """(set name, position of the old sticker, custom emoji ids before) of a set whose old sticker was replaced,
    while the new id is still to be read back."""


class Dropped(Exception):
    """This sticker is not made, or goes into no set now; a later message tries again."""


@dataclass
class StickerSets:
    """The sticker sets of one kind that a bot makes for an owner, one after the other. For one worker thread."""

    bot: telegram.Bot
    """Has its own connection pool, so it never takes connections from message sending."""
    owner: int
    base_name: str
    bot_username: str | None
    index: int
    """Number of the current set, which gets the next sticker."""
    limit: int
    sticker_type: str
    title: Callable[[int], str]
    stopping: threading.Event
    """Set to give up a write that waits for its time."""
    _exists: bool | None = None  # None: look the current set up before the next write
    _count: int = 0
    _next_write_at: float = 0.0
    _loop: asyncio.AbstractEventLoop = field(default_factory=asyncio.new_event_loop)

    def close(self) -> None:
        with suppress(Exception):
            self._loop.run_until_complete(self.bot.request.shutdown())
        self._loop.close()

    def add(self, sticker: InputSticker) -> tuple[str, int]:
        """Add the sticker to the current set, moving to the next set when it is full.

        Returns the set's name and the sticker's position in it.

        Raises:
            TelegramError: Telegram did not take it, or its answer was lost.
            Dropped: the worker is to stop.
        """
        for tries_left in (2, 1, 0):
            name = self._open_set()
            try:
                if self._exists:
                    self.write(self.bot.add_sticker_to_set, name=name, sticker=sticker)
                else:
                    self.write(self.bot.create_new_sticker_set, name=name, title=self.title(self.index),
                               stickers=[sticker], sticker_type=self.sticker_type)
                break
            except TelegramError as error:
                if has_marker(error, _SET_FULL_MARKERS):
                    self._count = self.limit
                else:
                    self._exists = None  # it may be gone, or a lost reply may hide that it was made
                if not tries_left or not has_marker(error, _SET_CHANGED_MARKERS):
                    raise
        position, self._exists, self._count = self._count, True, self._count + 1
        return name, position

    def _open_set(self) -> str:
        """The name of a set with room, which need not exist yet."""
        while True:
            name = user_emoji_set_name(self.base_name, self.index, self.bot_username)
            if self._exists is None:
                self.read(name)
            if self._count < self.limit:
                return name
            self.index, self._exists = self.index + 1, None

    def read(self, name: str) -> tuple[Sticker, ...]:
        """The stickers of a set, none if it does not exist. Notes how full the current set is."""
        stickers: tuple[Sticker, ...] | None = None
        try:
            stickers = self._loop.run_until_complete(self.bot.get_sticker_set(name)).stickers
        except BadRequest as error:
            if not has_marker(error, _SET_MISSING_MARKERS):
                raise
        if name == user_emoji_set_name(self.base_name, self.index, self.bot_username):
            self._exists, self._count = stickers is not None, len(stickers or ())
        return stickers or ()

    def write(self, method: Callable[..., Coroutine[Any, Any, bool]], **arguments: Any) -> None:
        """Change one of the owner's sets, once the pause after the last change or a flood wait is over."""
        delay = self._next_write_at - time.monotonic()
        if delay > 0 and self.stopping.wait(delay):
            raise Dropped("stopping")
        self._next_write_at = time.monotonic() + WRITE_INTERVAL
        try:
            self._loop.run_until_complete(method(user_id=self.owner, **arguments))
        except RetryAfter as error:
            self._next_write_at = time.monotonic() + refused_seconds(error)
            raise


class UserEmojiCreator:
    """Creates custom emoji from slave users' avatars on one background thread.

    ``request`` and ``refresh`` are cheap enough for the send path: they read
    only memory and never block. Avatar fetches, image work, Telegram calls and
    saving happen on the worker thread. New authors are served before avatar
    checks.
    """

    def __init__(
        self,
        store: CustomEmojiStore,
        bot_factory: Callable[[], telegram.Bot],
        bot_username: str | None,
        title: str,
    ) -> None:
        self._store = store
        self._bot_factory = bot_factory
        self._bot_username = bot_username
        self._title = title
        self.feature_state = FeatureState.ENABLED if store.config.enabled else FeatureState.DISABLED_BY_CONFIG
        self._authors: dict[str, _Author] = {}
        self._queue: deque[str] = deque()
        self._checks: deque[str] = deque()
        self._checked_at: dict[str, float] = {}  # uid -> time its avatar was last checked or loaded
        self._lock = threading.Lock()
        self._wakeup = threading.Condition(self._lock)
        self._stopping = threading.Event()
        self._left_behind = False
        self._thread: threading.Thread | None = None
        self._sets: StickerSets  # the worker's own
        self._save_failures = 0

    # -- send path ---------------------------------------------------------

    def request(self, uid: str, load_avatar: Callable[[], BinaryIO]) -> None:
        """Queue creation of ``uid``'s emoji unless it exists, is pending, or failed recently.

        ``load_avatar`` runs later on the worker thread and returns the
        avatar image. Drops the request when the queue is full.
        """
        if self.feature_state is not FeatureState.ENABLED or self._stopping.is_set():
            return
        if self._store.lookup(uid) is not None:
            return
        with self._lock:
            author = self._authors.get(uid)
            if author is None:
                author = _Author()
            elif author.state is not AuthorEmojiState.ABSENT and not (
                    author.state is AuthorEmojiState.FAILED and time.monotonic() >= author.retry_at):
                return
            if len(self._queue) >= QUEUE_SIZE:
                logger.debug("Custom emoji queue is full; not creating an emoji for %s now.", uid)
                return
            self._authors[uid] = author
            author.state = AuthorEmojiState.QUEUED
            author.load_avatar = load_avatar
            self._queue.append(uid)
            self._wakeup.notify()

    def refresh(self, uid: str, load_avatar: Callable[[], BinaryIO], private_chat: bool = False) -> None:
        """Queue a check of ``uid``'s avatar when its saved emoji was last checked long enough ago.

        How long is enough depends on the chat of the message that asks: a private
        chat's interval is shorter than a group's. A changed avatar gets a new emoji
        in place of the old one. ``load_avatar`` runs later on the worker thread.
        Configured ids are never checked.
        """
        if self.feature_state is not FeatureState.ENABLED or self._stopping.is_set():
            return
        now = time.monotonic()
        interval = PRIVATE_AVATAR_RECHECK_INTERVAL if private_chat else GROUP_AVATAR_RECHECK_INTERVAL
        checked_at = self._checked_at.get(uid)
        if (checked_at is not None and now - checked_at < interval) or self._store.saved(uid) is None:
            return
        with self._lock:
            author = self._authors.get(uid)
            if author is None:
                author = _Author(state=AuthorEmojiState.READY)
            elif not (author.state is AuthorEmojiState.FAILED and now >= author.retry_at):
                return
            if len(self._checks) >= CHECK_QUEUE_SIZE:
                logger.debug("Custom emoji check queue is full; not checking the avatar of %s now.", uid)
                return
            self._authors[uid] = author
            author.state = AuthorEmojiState.CHECK_QUEUED
            author.load_avatar = load_avatar
            self._checks.append(uid)
            self._checked_at[uid] = now
            self._wakeup.notify()

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self.feature_state is not FeatureState.ENABLED or self._thread is not None:
            return
        if self._store.config.owner_user_id is None:
            self._make_unavailable("no sticker set owner: set user_emoji.owner_user_id or admins")
            return
        self._thread = threading.Thread(target=self._run, name="ETM custom emoji creator", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop the worker and wait for it for a bounded time; queued requests are dropped."""
        with self._lock:
            self._stopping.set()
            self._queue.clear()
            self._checks.clear()
            self._authors.clear()
            self._wakeup.notify_all()
        thread = self._thread
        if thread is None or thread is threading.current_thread():
            return
        thread.join(JOIN_TIMEOUT)
        if thread.is_alive():
            self._left_behind = True
            logger.warning("Custom emoji worker did not stop within %.1f s; leaving it behind.", JOIN_TIMEOUT)

    # -- worker ------------------------------------------------------------

    def _run(self) -> None:
        config = self._store.config
        assert config.owner_user_id is not None
        self._sets = StickerSets(
            bot=self._bot_factory(), owner=config.owner_user_id, base_name=config.sticker_set_name,
            bot_username=self._bot_username, limit=STICKER_SET_LIMIT, sticker_type=Sticker.CUSTOM_EMOJI,
            index=highest_set_index(self._store.sticker_set_names, config.sticker_set_name, self._bot_username),
            title=lambda index: self._title, stopping=self._stopping)
        try:
            while True:
                with self._lock:
                    while not self._queue and not self._checks and not self._stopping.is_set():
                        self._wakeup.wait()
                    if self._stopping.is_set():
                        return
                    uid = (self._queue or self._checks).popleft()
                    author = self._authors[uid]
                    author.state = (AuthorEmojiState.CHECKING if author.state is AuthorEmojiState.CHECK_QUEUED
                                    else AuthorEmojiState.CREATING)
                if author.state is AuthorEmojiState.CHECKING:
                    self._check(uid, author)
                else:
                    self._create(uid, author)
        except Exception:
            logger.warning("Custom emoji worker stopped after an unexpected error.", exc_info=True)
        finally:
            self._sets.close()

    def _check(self, uid: str, author: _Author) -> None:
        """Compare the avatar with the one the saved emoji shows; a changed avatar continues as a creation."""
        if author.replaces is None:  # not a retry of a replacement that failed
            load_avatar, author.load_avatar = author.load_avatar, None
            saved = self._store.saved(uid)
            try:
                if load_avatar is None or saved is None:
                    raise Dropped("no avatar source")
                png, avatar_hash = self._avatar_png(load_avatar)
            except Dropped as failure:
                logger.debug("Avatar of %s not checked; keeping its custom emoji: %s", uid, failure)
                with self._lock:
                    self._authors.pop(uid, None)
                return
            if saved.avatar_hash == avatar_hash:
                with self._lock:
                    self._authors.pop(uid, None)
                return
            # An emoji saved without a fingerprint was made by an earlier release and is remade once.
            logger.debug("Avatar of %s changed or not known; replacing its custom emoji %s.", uid, saved.custom_emoji_id)
            author.replaces, author.png, author.avatar_hash = saved, png, avatar_hash
        with self._lock:
            author.state = AuthorEmojiState.CREATING
        self._create(uid, author)

    def _create(self, uid: str, author: _Author) -> None:
        try:
            if author.unsaved is None:
                if author.added_to is None and author.replaced is None:
                    png = author.png
                    if png is None:
                        load_avatar, author.load_avatar = author.load_avatar, None
                        if load_avatar is None:
                            raise Dropped("no avatar source")
                        png, author.avatar_hash = self._avatar_png(load_avatar)
                    if author.replaces is not None:
                        author.replaced = self._replace(uid, png, author.replaces)
                    if author.replaced is None:
                        author.added_to = self._sets.add(self._sticker(uid, png))
                if author.replaced is not None:
                    author.unsaved = self._read_back_replaced(*author.replaced)
                else:
                    assert author.added_to is not None
                    author.unsaved = self._read_back(*author.added_to)
            self._save(uid, author)
        except Dropped as failure:
            self._fail(uid, author, str(failure))
        except TelegramError as error:
            if refused_seconds(error) == math.inf:
                self._make_unavailable(f"Telegram refused to create the emoji: {error}")
            self._fail(uid, author, f"Telegram error: {error}", refused_seconds(error))
        except Exception as error:
            logger.warning("Failed to create a custom emoji for %s.", uid, exc_info=True)
            self._fail(uid, author, f"{type(error).__name__}: {error}")

    def _avatar_png(self, load_avatar: Callable[[], BinaryIO]) -> tuple[bytes, str]:
        try:
            picture = load_avatar()
        except EFBOperationNotSupported:
            raise Dropped("the slave channel does not provide avatars") from None
        except Exception as error:
            raise Dropped(f"avatar unavailable: {type(error).__name__}: {error}") from error
        if picture is None:
            raise Dropped("no avatar")
        try:
            return make_avatar_png(picture)
        except Exception as error:
            raise Dropped(f"avatar image unreadable: {type(error).__name__}: {error}") from error
        finally:
            with suppress(Exception):
                picture.close()

    @staticmethod
    def _sticker(uid: str, png: bytes) -> InputSticker:
        return InputSticker(
            sticker=png,
            emoji_list=[fallback_emoji(uid)],
            format="static",
            keywords=["etm-" + hashlib.sha1(uid.encode("utf-8")).hexdigest()[:16]],
        )

    def _read_back(self, name: str, position: int) -> tuple[str, str]:
        """The custom emoji id of the sticker added at ``position`` of the set ``name``.

        Other authors' stickers may have been added since, so the last sticker is not necessarily this one.
        """
        stickers = self._sets.read(name)
        emoji_id = stickers[position].custom_emoji_id if position < len(stickers) else None
        if not emoji_id:
            raise Dropped(f"sticker set {name} has no new custom emoji")
        return emoji_id, name

    def _replace(self, uid: str, png: bytes, old: SavedEmoji) -> tuple[str, int, frozenset[str]] | None:
        """Put the new sticker in place of the old one in its set.

        Returns the set's name, the old sticker's position and the set's custom emoji ids before the replacement;
        ``None`` when the old sticker is not in one of this bot's user emoji
        sets any more, and the new sticker is added like a new author's.
        """
        name = old.sticker_set_name
        if not name or user_emoji_set_index(name, self._store.config.sticker_set_name, self._bot_username) is None:
            return None
        stickers = self._sets.read(name)
        position = next((index for index, sticker in enumerate(stickers)
                         if sticker.custom_emoji_id == old.custom_emoji_id), None)
        if position is None:
            return None
        self._sets.write(self._sets.bot.replace_sticker_in_set, name=name, old_sticker=stickers[position].file_id,
                         sticker=self._sticker(uid, png))
        return name, position, frozenset(sticker.custom_emoji_id for sticker in stickers if sticker.custom_emoji_id)

    def _read_back_replaced(self, name: str, position: int, before: frozenset[str]) -> tuple[str, str]:
        """The custom emoji id of the sticker that replaced an old one at ``position`` of the set ``name``.

        Telegram puts the new sticker where the old one was; stickers of other authors may have been added since.
        """
        stickers = self._sets.read(name)
        emoji_id = stickers[position].custom_emoji_id if position < len(stickers) else None
        if not emoji_id or emoji_id in before:
            raise Dropped(f"sticker set {name} has no new custom emoji at position {position}")
        return emoji_id, name

    def _save(self, uid: str, author: _Author) -> None:
        assert author.unsaved is not None
        custom_emoji_id, set_name = author.unsaved
        if self._left_behind:
            raise Dropped("stopping")  # stop gave up waiting, so the database may be closed
        self._checked_at[uid] = time.monotonic()  # the emoji shows the avatar just loaded
        try:
            if author.replaces is not None:
                assert author.avatar_hash is not None
                self._store.replace(uid, custom_emoji_id, set_name, author.avatar_hash)
            else:
                self._store.record(uid, custom_emoji_id, set_name, author.avatar_hash)
        except Exception as error:
            self._save_failures += 1
            if self._save_failures >= SAVE_FAILURE_LIMIT:
                self._make_unavailable(f"saving custom emoji failed {self._save_failures} times: {error}")
            raise Dropped(f"saving failed: {type(error).__name__}: {error}") from error
        self._save_failures = 0
        with self._lock:
            self._authors.pop(uid, None)  # the store knows the emoji now
        logger.info("%s custom emoji for %s: custom_emoji_id=%s sticker_set=%s",
                    "Created" if author.replaces is None else "Replaced", uid, custom_emoji_id, set_name)

    def _fail(self, uid: str, author: _Author, reason: str, retry_after: float = 0.0) -> None:
        with self._lock:
            author.failures += 1
            delay = min(RETRY_BASE * 2 ** (author.failures - 1), RETRY_CAP)
            author.retry_at = time.monotonic() + max(delay, retry_after)
            author.state = AuthorEmojiState.FAILED
            if author.replaces is not None:
                self._checked_at.pop(uid, None)  # the next message retries the replacement once retry_at has passed
        logger.debug("No custom emoji for %s (attempt %d, next try in %.0f s): %s",
                     uid, author.failures, max(delay, retry_after), reason)

    def _make_unavailable(self, reason: str) -> None:
        with self._lock:
            if self.feature_state is not FeatureState.ENABLED:
                return
            self.feature_state = FeatureState.UNAVAILABLE
            for queue in (self._queue, self._checks):
                while queue:
                    self._authors.pop(queue.popleft())
        logger.warning("Custom emoji for slave users are unavailable for this session: %s", reason)
