# coding=utf-8
from __future__ import annotations

import asyncio
import collections
import collections.abc
from enum import Enum
import html
import inspect
import logging
import numbers
import os
import pickle
import re
import signal
import tempfile
import threading
import time
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from functools import partial, wraps
from pathlib import Path
from typing import Any, TYPE_CHECKING, Callable, Collection, Coroutine, Iterator, List, Literal, Mapping, NamedTuple, Optional, ParamSpec, Protocol, TypeAlias, Tuple, TypeVar, cast
from urllib.parse import quote, urlparse, urlunparse
from unittest.mock import Mock, patch

import httpx
import telegram.constants
import telegram.error
from telegram import (
    File, ForumTopic, InlineKeyboardButton, InlineKeyboardMarkup, InputFile, InputMedia, InputMediaAnimation,
    InputMediaDocument, InputMediaVideo, ReplyParameters, Update, User,
)
from telegram import Message as TelegramMessage
from telegram.ext import Application, CallbackContext, MessageHandler, TypeHandler
from telegram.ext import _applicationbuilder as ptb_applicationbuilder
from telegram.request import HTTPXRequest

from .aggregate import utf16_length
from .auxiliary_bot import AuxiliaryBot
from .aggregation_states import ContextKind
from .bot_pool import BotPool
from .custom_emoji import AuthorEmojiHeader, DatedHeader, strip_custom_emoji_tag
from .delivery_states import OPERATOR_HOLD, Event, classify, next_state
from .locale_mixin import LocaleMixin
from .msg_type import TGMsgType, get_msg_type
from .outbound import (
    HISTORY_REPLAY_KEY,
    NothingPostedError,
    RICH_MEDIA_KEY,
    RICH_MEDIA_SLOT,
    RICH_MEDIA_TAGS,
    STICKER_PICTURE_KEY,
    SUPPLEMENTAL_KEY,
    QueuedDeliveryResult,
    HISTORY_SOURCE_PREFIX,
    OutboundQueue,
    OutboundQueueScheduler,
    QUEUED_OPERATIONS,
    EDIT_OPERATIONS,
    MESSAGE_CREATING_OPERATIONS,
    REPLY_SENDER_OPERATIONS,
    RETAINED_OPERATIONS,
    REFUSED_PICTURE_RETRY,
    UNCONFIRMED_EDIT_RETRY,
    UNCONFIRMED_SEND_RETRY,
    telegram_error_text,
    transport_definitely_not_sent,
    video_shape,
    IllegalAggregationTransitionError,
    QueueEnqueueError,
    QueueError,
    QueuePersistenceError,
    InvalidTelegramResponseError,
    QueueRequest,
    QueuedCall,
    RequiredSenderUnavailableError,
    SchedulerStoppedError,
    SenderSelection,
    SenderSelectionResult,
)
from .ptb_compat import Filters
from .qq_sticker import MAKING_SECONDS, PENDING_PREFIX, STICKER_KEY
from .rate_limiter import SlidingWindowRateLimiter
from .transfer_timeout import media_size, parse_transfer_min_mbps, transfer_timeout
from .utils import TELEGRAM_READS_VIDEO, TgChatMsgIDStr, message_id_to_str, video_details


BotChatKey: TypeAlias = Tuple[Optional[str], int]


class QueuedCompletionKind(str, Enum):
    RETRY_EVENTUAL = "retry_eventual"
    TERMINAL_FAILURE = "terminal_failure"
    DELIVERY_UNCERTAIN = "delivery_uncertain"
    SUCCESS = "success"


@dataclass(frozen=True)
class QueuedCompletionDecision:
    """The scheduler-facing terminal state for one completed queued call."""

    kind: QueuedCompletionKind
    retry_at: Optional[float] = None
    retry_reason: Optional[str] = None


class QueuedChatMigrationRetry(Exception):
    """Retry a retained call after handling Telegram chat migration."""

    def __init__(self, message: str, retry_delay: float = 0.0):
        super().__init__(message)
        self.retry_delay = retry_delay


class HistoryMediaAcquisitionError(Exception):
    """Saved media could not be acquired; no fallback send was attempted."""


class QueuedDbLogContext(NamedTuple):
    """Database log context carried by a queued send task."""
    etm_msg: 'ETMMsg'
    old_msg_id: Optional['OldMsgID'] = None
    on_complete: Optional[Callable[[], None]] = None


if TYPE_CHECKING:
    from . import TelegramChannel
    from .message import ETMMsg
    from .utils import OldMsgID

MAX_CALLBACK_QUERY_ANSWER_LENGTH = 200
P = ParamSpec("P")
T = TypeVar("T")
BotMethod: TypeAlias = Callable[..., object]
_INTERNAL_KWARGS = frozenset({
    'prefix',
    'suffix',
    '_sender_bot_id',
    '_slave_id',
    '_send_mode',
    '_force_main_bot',
    '_required_sender_bot_id',
    '_queued_db_log_context',
    '_live_aggregate',
    HISTORY_REPLAY_KEY,
    RICH_MEDIA_KEY,
    STICKER_PICTURE_KEY,
    SUPPLEMENTAL_KEY,
})

_CAPTION_LIMIT = int(telegram.constants.MessageLimit.CAPTION_LENGTH)
# The tag of a file in a text.
_RICH_FILE = re.compile("|".join(re.escape(tag).replace(r"\{\}", "[0-9]+") for tag in {*RICH_MEDIA_TAGS.values()}))
# operation -> (content argument name, its position, its length limit)
_QUEUED_CONTENT_SPECS = {
    "send_message": ("text", 1, int(telegram.constants.MessageLimit.MAX_TEXT_LENGTH)),
    "edit_message_text": ("text", 0, int(telegram.constants.MessageLimit.MAX_TEXT_LENGTH)),
    "send_audio": ("caption", 2, _CAPTION_LIMIT),
    "send_voice": ("caption", 2, _CAPTION_LIMIT),
    "send_video": ("caption", 2, _CAPTION_LIMIT),
    "send_document": ("caption", 2, _CAPTION_LIMIT),
    "send_animation": ("caption", 2, _CAPTION_LIMIT),
    "send_photo": ("caption", 2, _CAPTION_LIMIT),
    "edit_message_caption": ("caption", 3, _CAPTION_LIMIT),
}


class SyncBotProtocol(Protocol):
    def __getattr__(self, item: str) -> BotMethod:
        ...


class ChatIdentifier(Protocol):
    id: int


class ReplyTarget(Protocol):
    chat: ChatIdentifier
    message_id: int


class _UnusedJobQueueStub:
    """Prevent PTB from eagerly instantiating an unused JobQueue during builder setup."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        pass


class AsyncTelegramRuntime:
    """Thread-safe bridge into the PTB 22 event loop."""

    def __init__(self, logger: logging.Logger):
        self.logger = logger
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._ready = threading.Event()
        self._loop_thread_id: Optional[int] = None
        self._loop_thread: Optional[threading.Thread] = None
        self._owns_loop_thread = False
        self._lock = threading.Lock()

    def bind_loop(self, loop: asyncio.AbstractEventLoop, *, owns_thread: bool = False):
        old_loop = None
        old_thread = None
        with self._lock:
            if self._loop is loop:
                self._loop_thread_id = threading.get_ident()
                self._loop_thread = threading.current_thread()
                self._owns_loop_thread = owns_thread
                self._ready.set()
                return
            if self._owns_loop_thread and self._loop is not None:
                old_loop = self._loop
                old_thread = self._loop_thread
            self._loop = loop
            self._loop_thread_id = threading.get_ident()
            self._loop_thread = threading.current_thread()
            self._owns_loop_thread = owns_thread
            self._ready.set()
        if old_loop is not None and old_thread is not None and old_thread.ident != threading.get_ident():
            old_loop.call_soon_threadsafe(old_loop.stop)
            old_thread.join(timeout=5)

    def clear_loop(self, expected_loop: Optional[asyncio.AbstractEventLoop] = None):
        with self._lock:
            if expected_loop is not None and self._loop is not expected_loop:
                self.logger.debug(
                    "Skipping clear_loop for stale loop %r; runtime is bound to %r.",
                    expected_loop,
                    self._loop,
                )
                return
            self._loop = None
            self._loop_thread_id = None
            self._loop_thread = None
            self._owns_loop_thread = False
            self._ready.clear()

    def _ensure_background_loop(self):
        with self._lock:
            if self._ready.is_set() and self._loop is not None:
                return
            if self._loop_thread is not None and self._loop_thread.is_alive():
                return

            started = threading.Event()

            def runner():
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                self.bind_loop(loop, owns_thread=True)
                started.set()
                try:
                    loop.run_forever()
                finally:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                    loop.close()
                    self.clear_loop(loop)

            self._loop_thread = threading.Thread(
                target=runner,
                daemon=True,
                name="ETMAsyncTelegramRuntime",
            )
            self._loop_thread.start()

        if not started.wait(timeout=30):
            raise RuntimeError("Failed to start Telegram runtime loop thread.")

    def shutdown(self):
        loop = None
        thread = None
        with self._lock:
            if self._owns_loop_thread and self._loop is not None:
                loop = self._loop
                thread = self._loop_thread
        if loop is not None:
            loop.call_soon_threadsafe(loop.stop)
        if thread is not None and thread.ident != threading.get_ident():
            thread.join(timeout=5)
        if loop is None:
            self.clear_loop()

    def call_soon(self, callback: Callable[..., object], *args: object) -> bool:
        with self._lock:
            loop = self._loop
        if loop is None:
            return False
        loop.call_soon_threadsafe(callback, *args)
        return True

    def call(self, coroutine: Coroutine[object, object, T], timeout: Optional[float] = None) -> T:
        startup_wait_timeout = 2.0
        if not self._ready.wait(timeout=startup_wait_timeout):
            self.logger.debug(
                "Telegram runtime is not ready after %.1fs; starting the background runtime loop.",
                startup_wait_timeout,
            )
            self._ensure_background_loop()
        with self._lock:
            loop = self._loop
            loop_thread_id = self._loop_thread_id
        if loop is None:
            self._ensure_background_loop()
            with self._lock:
                loop = self._loop
                loop_thread_id = self._loop_thread_id
        if loop is None:
            raise RuntimeError("Telegram runtime loop is unavailable.")
        if threading.get_ident() == loop_thread_id:
            raise RuntimeError("Synchronous bot wrapper invoked from the PTB event loop thread.")
        future = asyncio.run_coroutine_threadsafe(coroutine, loop)
        try:
            return future.result(timeout)
        except FutureTimeoutError:
            future.cancel()
            raise


class SyncBotFacade:
    """Expose PTB 22 async Bot methods through synchronous wrappers."""

    def __init__(self, bot: telegram.Bot, runtime: AsyncTelegramRuntime):
        self._bot = bot
        self._runtime = runtime

    def __getattr__(self, item: str) -> BotMethod:
        attr = getattr(self._bot, item)
        if not callable(attr):
            raise AttributeError(f"{type(self._bot).__name__}.{item} is not callable")

        @wraps(attr)
        def wrapper(*args: object, **kwargs: object) -> object:
            return self._runtime.call(cast(Coroutine[object, object, object], attr(*args, **kwargs)))

        return wrapper


@dataclass
class QueuedSendPlaceholder:
    chat_id: int
    message_id: int
    date: int
    text: str
    task_id: str
    _queued_execution_pending: bool = True
    sender_bot_id: Optional[str] = None

    def __post_init__(self):
        self.chat = Mock()
        self.chat.id = self.chat_id


@dataclass
class SendReceipt:
    message: object
    sender_bot_id: Optional[str] = None
    queued: bool = False
    task_id: Optional[str] = None
    durable_db_logged: bool = False

    def __getattr__(self, item: str):
        return getattr(self.message, item)

    def __bool__(self):
        return self.message is not None

    @property
    def chat(self) -> ChatIdentifier:
        return cast(ReplyTarget, self.message).chat

    @property
    def message_id(self) -> int:
        return cast(ReplyTarget, self.message).message_id


def _has_callback_keyboard(reply_markup) -> bool:
    """Check if a reply_markup contains InlineKeyboardButtons with callback_data."""
    if not isinstance(reply_markup, InlineKeyboardMarkup):
        return False
    for row in reply_markup.inline_keyboard:
        for button in row:
            if button.callback_data and button.callback_data != "void":
                return True
    return False


class TelegramBotManager(LocaleMixin):
    """
    This is a wrapper of Telegram's message sending and editing methods.
    Used to deal with text/caption length overflow, parse_mode, document fallback, etc.

    Attributes:
        me (telegram.User): Telegram User
        admins (List[int]): List of admin user IDs.
        application (telegram.ext.Application): PTB application of the bot.
        dispatcher (telegram.ext.Application): Dispatcher-compatible application instance.
    """

    webhook = False
    _custom_emoji_auxiliary_ids: frozenset[str] = frozenset()
    """IDs of the auxiliary bots that may send custom emoji."""
    logger = logging.getLogger(__name__)
    DEFAULT_SEND_WORKER_COUNT = 8
    MAX_SEND_WORKER_COUNT = 64
    SEND_WORKER_COUNT_KEY = 'send_worker_count'
    DEFAULT_HTTPX_POOL_MULTIPLIER = 2.0
    HTTPX_POOL_MULTIPLIER_ENV = "ETM_HTTPX_POOL_MULTIPLIER"
    BLOCKING_SEND_TIMEOUT = 300.0
    BLOCKING_SEND_TARGET_SLAVE_ID = "__blocking__"
    TELEGRAM_RATE_LIMIT_FALLBACK_SECONDS = 60.0
    MEMBERSHIP_RECHECK_SECONDS = 0.25
    SHUTDOWN_DRAIN_TIMEOUT = 5.0
    SHUTDOWN_JOIN_GRACE = 1.0
    TRANSPORT_RETRY_SECONDS = 1.0
    UNCONFIRMED_SEND_COOLDOWN_SECONDS = 60.0
    # Telegram sometimes refuses a good picture for a while: the row is tried again after each of these waits. The rows
    # behind it wait too, and the caller that fills in a late picture waits for BLOCKING_SEND_TIMEOUT at most.
    REFUSED_PICTURE_WAITS = (5.0, 55.0, 180.0)
    # Low rows leave each bot this many of its sends in a chat for the other rows.
    LOW_ROW_SPARE_SENDS = 6
    # A wait of at most this on a GIF is no limit: the Bot API server tried for about 90 s, and Telegram failed each
    # time. The bot's next GIFs often fail too, so the other bots in a chat come first for GIFs for a while.
    GIF_FAILED_WAIT_SECONDS = 8.0
    GIF_LAST_CHOICE_SECONDS = 600.0
    _bot_chat_state_lock_initialization_lock = threading.Lock()

    # Type declarations for instance attributes assigned in __init__
    application: Application
    _bot: SyncBotProtocol
    _async_bot: telegram.Bot
    me: Optional[User]
    admins: List[int]
    dispatcher: Application
    bot_pool: Optional['BotPool']
    _send_worker_stop: threading.Event
    _stopping: threading.Event
    _cleanup_tls: threading.local
    _aux_recent_use: dict[int, float]

    class Decorators:
        logger = logging.getLogger(__name__)
        _POSITIONAL_CHAT_ID_INDICES = {
            'edit_message_text': 1,
            'edit_message_media': 1,
        }

        @classmethod
        def exception_filter(cls, exception: Exception):
            cls.logger.exception("Exception: %s while sending request to Telegram server.", exception)
            return isinstance(exception, telegram.error.TimedOut)

        @classmethod
        def retry_on_chat_migration(cls, fn: Callable):
            @wraps(fn)
            def retry_on_chat_migration_wrap(self: 'TelegramBotManager', *args, **kwargs):
                try:
                    return fn(self, *args, **kwargs)
                except telegram.error.ChatMigrated as e:
                    if 'chat_id' in kwargs:
                        chat_id = kwargs['chat_id']
                        self.channel.chat_binding.chat_migration_by_id(chat_id, e.new_chat_id)
                        kwargs['chat_id'] = e.new_chat_id
                        return fn(self, *args, **kwargs)
                    else:
                        chat_id_index = cls._POSITIONAL_CHAT_ID_INDICES.get(fn.__name__, 0)
                        chat_id = args[chat_id_index]
                        self.channel.chat_binding.chat_migration_by_id(chat_id, e.new_chat_id)
                        args = (
                            *args[:chat_id_index],
                            e.new_chat_id,
                            *args[chat_id_index + 1:],
                        )
                        return fn(self, *args, **kwargs)

            return retry_on_chat_migration_wrap

    @classmethod
    def _parse_send_worker_count(cls, config: Mapping[str, object]) -> int:
        """Concurrent outbound sends; the queue grants one permit per worker."""
        flags = config.get('flags')
        raw = flags.get(cls.SEND_WORKER_COUNT_KEY) if isinstance(flags, collections.abc.Mapping) else None
        try:
            parsed = int(str(raw))
        except (TypeError, ValueError):
            return cls.DEFAULT_SEND_WORKER_COUNT
        return max(1, min(cls.MAX_SEND_WORKER_COUNT, parsed))

    @classmethod
    def _default_connection_pool_size(cls, config: Mapping[str, object]) -> int:
        multiplier = cls.DEFAULT_HTTPX_POOL_MULTIPLIER
        multiplier_value = os.getenv(cls.HTTPX_POOL_MULTIPLIER_ENV)
        if multiplier_value:
            try:
                parsed_multiplier = float(multiplier_value)
            except ValueError:
                parsed_multiplier = multiplier
            if parsed_multiplier > 0:
                multiplier = parsed_multiplier
        # One connection must stay available per concurrent send; a pool smaller
        # than the worker count turns extra workers into waiting threads.
        return max(1, int(round(cls._parse_send_worker_count(config) * multiplier)))

    def __init__(self, channel: 'TelegramChannel'):
        self.channel: 'TelegramChannel' = channel
        config = self.channel.config
        self._transfer_min_mbps = parse_transfer_min_mbps(config.get("transfer_min_mbps"))
        self._stopping = threading.Event()

        req_kwargs = {
            'read_timeout': 15.0,
            'connection_pool_size': self._default_connection_pool_size(config),
        }
        conf_req_kwargs = config.get('request_kwargs')
        if isinstance(conf_req_kwargs, collections.abc.Mapping):
            req_kwargs.update(conf_req_kwargs)
        request_kwargs = self._normalize_request_kwargs(req_kwargs)
        self._request_kwargs = dict(request_kwargs)
        self._bot_identity_kwargs: dict[str, str] = {"token": config['token']}

        self.logger.debug("Setting up Telegram application and sync runtime...")
        if channel.flag('api_base_url'):
            self._bot_identity_kwargs["base_url"] = channel.flag('api_base_url')
        if channel.flag('api_base_file_url'):
            self._bot_identity_kwargs["base_file_url"] = channel.flag('api_base_file_url')
        self._local_mode = bool(channel.flag('local_tdlib_api'))
        request = self._build_request()
        get_updates_request = self._build_request()

        self._runtime = AsyncTelegramRuntime(self.logger)
        self._async_bot = self._build_bot(request=request, get_updates_request=get_updates_request)
        self._bot = SyncBotFacade(self._async_bot, self._runtime)
        with patch.object(ptb_applicationbuilder, "JobQueue", _UnusedJobQueueStub):
            self.application = (
                Application.builder()
                .bot(self._async_bot)
                # This channel does not use PTB's JobQueue features.
                .job_queue(None)
                .post_init(self._post_init)
                .post_shutdown(self._post_shutdown)
                .build()
            )

        if isinstance(config.get('webhook'), dict):
            self.logger.debug("Setting up webhook...")
            self.webhook = True
            self.logger.debug("Webhook is set...")

        self.logger.debug("Checking connection to Telegram bot API...")
        validation_bot = self._build_bot(
            request=self._build_request(),
            get_updates_request=self._build_request(),
        )
        me = self._runtime.call(validation_bot.get_me())
        assert me, "Invalid bot credential provided."
        self.me = me
        self.logger.debug("Connection to Telegram bot API is OK...")
        self.admins = config['admins']
        self.dispatcher = self.application

        # Each bot owns independent in-memory global and bot-chat limits.
        self._rate_limiter = SlidingWindowRateLimiter()

        self._cleanup_tls = threading.local()  # Thread-local for pending cleanup files
        self._shutdown_complete_event = threading.Event()
        self._graceful_stop_lock = threading.Lock()
        self._graceful_stop_complete = False
        self._manual_polling_stop_event: Optional[asyncio.Event] = None
        self._aux_recent_use: dict[int, float] = {}  # chat_id -> timestamp of last aux bot use
        self.logger.debug("Rate limiter initialized...")

        # Initialize auxiliary bot pool
        self.bot_pool: Optional[BotPool] = None
        aux_configs = config.get('auxiliary_bots', [])
        if aux_configs:
            self._init_bot_pool(aux_configs, config, channel)
        self.logger.debug("Bot pool initialization complete...")

        # The queue is initialized before accepting executor work.  A failed
        # SQLite setup leaves the file available for inspection and starts no worker.
        from concurrent.futures import ThreadPoolExecutor

        self._send_worker_stop = threading.Event()
        self._bot_chat_state_lock = threading.Lock()
        # A flood wait on GIFs is kept under (bot, "gif"), for every chat; any other one under (bot, chat).
        self._bot_chat_disabled_until: dict[tuple, float] = {}
        self._gif_last_choice_until: dict[str | None, float] = {}
        self._membership_failure_affinities: dict[BotChatKey, set[str]] = {}
        self._retry_after_report_at: dict[tuple[str, str, str], float] = {}
        self._queued_completion_callbacks: dict[int, Optional[Callable[[], None]]] = {}
        self._queued_db_log_context_lock = threading.Lock()
        self._last_metrics_snapshot = 0.0
        from .etm_metrics import Metrics
        metrics_top_n, metrics_endpoint = self._parse_metrics_config(config.get('metrics'), self.logger)
        self._metrics = Metrics(namespace="etm")
        channel.db.set_metrics(self._metrics)
        if self.bot_pool:
            for auxiliary in self.bot_pool.bots:
                auxiliary.bind_metrics(self._metrics)
        self._metrics_httpd = None

        self._send_worker_count = self._parse_send_worker_count(config)
        self._outbound_queue = OutboundQueue(
            channel.db._base_path, metrics=self._metrics,
            transfer_min_mbps=self._transfer_min_mbps,
            database=config.get('database', {}),
        )
        self._send_executor: ThreadPoolExecutor = ThreadPoolExecutor(
            max_workers=self._send_worker_count, thread_name_prefix="ETM-send",
        )
        self._outbound_finalization_lock = threading.Lock()
        self._outbound_resources_finalized = False
        self._outbound_scheduler = OutboundQueueScheduler(
            self._outbound_queue,
            self,
            executor=self._send_executor,
            worker_count=self._send_worker_count,
        )
        from .live_aggregate import LiveTextAggregation
        self.live_aggregation = LiveTextAggregation(self)
        self._register_runtime_metric_collectors(metrics_top_n)

        if metrics_endpoint is not None:
            metrics_host, metrics_port = metrics_endpoint
            self._metrics_httpd = self._start_metrics_endpoint(metrics_host, metrics_port)

        self.logger.debug("Durable outbound system initialized...")

        self.logger.debug("Adding base dispatchers...")
        self._add_base_dispatchers()
        self.logger.debug("Base dispatchers added...")

    @staticmethod
    def _normalize_request_kwargs(request_kwargs: Mapping[str, object]) -> dict[str, object]:
        """Translate ETM's legacy PTB 13 request settings to PTB 22 HTTPXRequest kwargs."""
        normalized: dict[str, object] = {}
        allowed = {
            "read_timeout",
            "write_timeout",
            "connect_timeout",
            "pool_timeout",
            "media_write_timeout",
            "http_version",
            "socket_options",
            "httpx_kwargs",
            "connection_pool_size",
        }
        for key in allowed:
            if key in request_kwargs:
                normalized[key] = request_kwargs[key]

        proxy = request_kwargs.get("proxy") or request_kwargs.get("proxy_url")
        username = request_kwargs.get("username")
        password = request_kwargs.get("password")
        proxy_auth_raw = request_kwargs.get("urllib3_proxy_kwargs")
        proxy_auth = proxy_auth_raw if isinstance(proxy_auth_raw, Mapping) else {}
        if username is None:
            username = proxy_auth.get("username")
        if password is None:
            password = proxy_auth.get("password")
        if proxy:
            parsed = urlparse(str(proxy))
            if username and password and "@" not in parsed.netloc:
                auth_netloc = f"{quote(str(username))}:{quote(str(password))}@{parsed.hostname or ''}"
                if parsed.port:
                    auth_netloc += f":{parsed.port}"
                proxy = urlunparse(
                    (
                        parsed.scheme,
                        auth_netloc,
                        parsed.path,
                        parsed.params,
                        parsed.query,
                        parsed.fragment,
                    )
                )
            normalized["proxy"] = proxy
        return normalized

    def file_transfer_timeout(self, base: float | None, size: int | None) -> float | None:
        return transfer_timeout(base, size, self._transfer_min_mbps)

    def _upload_timeout_kwargs(self, args: tuple, kwargs: Mapping[str, object]) -> dict:
        if self._transfer_min_mbps is None:
            return dict(kwargs)
        size = media_size((args, kwargs))
        result = dict(kwargs)
        if size:
            for key, default in (("read_timeout", 15.0), ("write_timeout", None)):
                configured = self._request_kwargs
                base = result.get(key, configured.get(
                    'media_write_timeout' if key == 'write_timeout' else key, default))
                if base is None or isinstance(base, (int, float)):
                    result[key] = self.file_transfer_timeout(base, size)
        return result

    def _build_request(self, connection_pool_size: int | None = None) -> HTTPXRequest:
        if connection_pool_size is None:
            connection_pool_size = cast(int, self._request_kwargs.get("connection_pool_size", 1))
        socket_options = self._request_kwargs.get("socket_options")
        http_version = self._request_kwargs.get("http_version")
        httpx_kwargs = self._request_kwargs.get("httpx_kwargs")
        proxy = self._request_kwargs.get("proxy")
        return HTTPXRequest(
            connection_pool_size=connection_pool_size,
            read_timeout=cast(Optional[float], self._request_kwargs.get("read_timeout")),
            write_timeout=cast(Optional[float], self._request_kwargs.get("write_timeout")),
            connect_timeout=cast(Optional[float], self._request_kwargs.get("connect_timeout")),
            pool_timeout=cast(Optional[float], self._request_kwargs.get("pool_timeout")),
            media_write_timeout=cast(Optional[float], self._request_kwargs.get("media_write_timeout")),
            http_version=cast(Literal["1.1", "2.0", "2"], http_version or "1.1"),
            socket_options=cast(
                Optional[
                    Collection[
                        tuple[int, int, int]
                        | tuple[int, int, bytes | bytearray]
                        | tuple[int, int, None, int]
                    ]
                ],
                socket_options,
            ),
            proxy=cast(Optional[str], proxy),
            httpx_kwargs=cast(Optional[dict[str, object]], httpx_kwargs),
        )

    def _build_bot(self, *, request: HTTPXRequest, get_updates_request: HTTPXRequest) -> telegram.Bot:
        base_url = self._bot_identity_kwargs.get("base_url")
        base_file_url = self._bot_identity_kwargs.get("base_file_url")
        if base_url is not None and base_file_url is not None:
            return telegram.Bot(
                token=self._bot_identity_kwargs["token"],
                base_url=base_url,
                base_file_url=base_file_url,
                local_mode=self._local_mode,
                request=request,
                get_updates_request=get_updates_request,
            )
        if base_url is not None:
            return telegram.Bot(
                token=self._bot_identity_kwargs["token"],
                base_url=base_url,
                local_mode=self._local_mode,
                request=request,
                get_updates_request=get_updates_request,
            )
        if base_file_url is not None:
            return telegram.Bot(
                token=self._bot_identity_kwargs["token"],
                base_file_url=base_file_url,
                local_mode=self._local_mode,
                request=request,
                get_updates_request=get_updates_request,
            )
        return telegram.Bot(
            token=self._bot_identity_kwargs["token"],
            local_mode=self._local_mode,
            request=request,
            get_updates_request=get_updates_request,
        )

    def build_standalone_bot(self) -> telegram.Bot:
        """A bot for this token with its own connection pool, for work that must not delay sends.

        It is not initialized; close it with ``bot.request.shutdown()``.
        """
        request = self._build_request(1)
        return self._build_bot(request=request, get_updates_request=request)

    async def _post_init(self, application: Application):
        self._runtime.bind_loop(asyncio.get_running_loop())
        for aux_bot in (self.bot_pool.bots if self.bot_pool else []):
            aux_bot.bind_runtime(self._runtime)
        if (
            not self._send_worker_stop.is_set()
            and not self._outbound_scheduler.stopping
            and getattr(self, "_send_worker_thread", None) is None
        ):
            self._send_worker_thread = threading.Thread(
                target=self._queued_send_worker,
                name="ETM queued send worker",
                daemon=True,
            )
            self._send_worker_thread.start()
        self._shutdown_complete_event.clear()


    async def _post_shutdown(self, application: Application):
        self._runtime.clear_loop()
        self._shutdown_complete_event.set()
        self.logger.debug("Telegram runtime loop is cleared; shutdown complete.")

    async def _shutdown_ptb_application(self):
        self.application.stop_running()

    async def _run_application_lifecycle(
        self,
        *,
        drop_pending_updates: bool,
        timeout: int | timedelta,
    ) -> None:
        """Own the asyncio loop for polling (replaces ``run_polling``).

        Matches PTB 22 ``Application.run_polling`` ordering: initialize → post_init →
        ``updater.start_polling`` → ``start`` → wait → ``updater.stop`` → ``stop`` →
        ``post_stop`` → ``shutdown`` → ``post_shutdown``. Teardown runs in ``finally`` so
        ``await application.shutdown()`` (HTTPX close) completes before this coroutine returns.
        """
        # Publish the stop event only after ``post_init`` binds the runtime loop.
        stop_event = asyncio.Event()
        try:
            await self.application.initialize()
            post_init = self.application.post_init
            if post_init:
                await post_init(self.application)

            self._manual_polling_stop_event = stop_event

            updater = self.application.updater
            if updater is None:
                raise RuntimeError("Application.run_polling requires an Updater.")

            def error_callback(exc: telegram.error.TelegramError) -> None:
                self.application.create_task(
                    self.application.process_error(error=exc, update=None)
                )

            await updater.start_polling(
                poll_interval=0.0,
                timeout=timeout,
                bootstrap_retries=0,
                allowed_updates=None,
                drop_pending_updates=drop_pending_updates,
                error_callback=error_callback,
            )
            await self.application.start()
            self.logger.debug("Application started; awaiting stop signal")
            await stop_event.wait()
            self.logger.debug("Stop signal received; tearing down")
        finally:
            self._manual_polling_stop_event = None
            try:
                updater = self.application.updater
                if updater is not None and updater.running:
                    await updater.stop()
                for task in asyncio.all_tasks() - {asyncio.current_task()}:
                    task.cancel()
                await asyncio.sleep(0)
            except Exception:
                self.logger.exception("Error during updater.stop")

            try:
                if self.application.running:
                    await self.application.stop()
            except Exception:
                self.logger.exception("Error during application.stop")

            try:
                post_stop = self.application.post_stop
                if post_stop:
                    await post_stop(self.application)
            except Exception:
                self.logger.exception("Error during post_stop")

            try:
                await self.application.shutdown()
            except Exception:
                self.logger.exception("Error during application.shutdown")

            try:
                post_shutdown = self.application.post_shutdown
                if post_shutdown:
                    await post_shutdown(self.application)
            except Exception:
                self.logger.exception("Error during post_shutdown")

    def as_async_callback(self, callback: Callable[P, T]) -> Callable[P, Coroutine[object, object, T]]:
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
            return await asyncio.to_thread(callback, *args, **kwargs)

        return wrapper

    def _add_base_dispatchers(self):
        whitelist_filter = ~Filters.user(user_id=self.admins)
        self.dispatcher.add_handler(
            MessageHandler(whitelist_filter, self.as_async_callback(lambda update, context: None))
        )
        # Register update_locale in a negative group so it runs BEFORE group 0
        # handlers and does NOT block them. PTB 22 runs one matching handler
        # per group; group 0 is the default and is where commands live.
        self.dispatcher.add_handler(
            TypeHandler(Update, self.as_async_callback(self.channel.update_locale)),
            group=-1,
        )

    def _make_send_receipt(
        self,
        message: object,
        sender_bot_id: Optional[str] = None,
        *,
        queued: bool = False,
        task_id: Optional[str] = None,
        durable_db_logged: bool = False,
    ) -> SendReceipt:
        return SendReceipt(
            message=message,
            sender_bot_id=sender_bot_id,
            queued=queued,
            task_id=task_id,
            durable_db_logged=durable_db_logged,
        )

    @staticmethod
    def _normalize_telegram_chat_id(value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, numbers.Integral):
            raise QueueEnqueueError("chat_id must be a non-Boolean integral value.")
        return int(value)

    @staticmethod
    def _strip_private_queue_metadata(kwargs: Mapping[str, object]) -> dict[str, object]:
        return {key: value for key, value in kwargs.items() if key not in _INTERNAL_KWARGS}

    @staticmethod
    def _queued_chat_id_argument(
        operation: str, args: tuple, kwargs: Mapping[str, object]
    ) -> object:
        chat_id_index = TelegramBotManager.Decorators._POSITIONAL_CHAT_ID_INDICES.get(operation, 0)
        return args[chat_id_index] if len(args) > chat_id_index else kwargs.get("chat_id")

    @staticmethod
    def _rewrite_queued_chat_id(
        operation: str, args: tuple, kwargs: dict, new_chat_id: int
    ) -> tuple[tuple, dict]:
        if "chat_id" in kwargs:
            migrated_kwargs = dict(kwargs)
            migrated_kwargs["chat_id"] = new_chat_id
            return args, migrated_kwargs
        chat_id_index = TelegramBotManager.Decorators._POSITIONAL_CHAT_ID_INDICES.get(
            operation, 0
        )
        migrated_args = list(args)
        migrated_args[chat_id_index] = new_chat_id
        return tuple(migrated_args), kwargs

    def _queued_operation_callable(self, operation: str) -> Callable[..., object]:
        method = self._queue_operation(operation)

        def queued_operation(*args: object, **kwargs: object) -> object:
            telegram_args = args[1:] if args and args[0] is self else args
            return method(*telegram_args, **kwargs)

        queued_operation.__name__ = operation
        return queued_operation

    @staticmethod
    def _affix_queued_content(content: object, prefix: object, suffix: object, parse_mode: object) -> str:
        text = str(content)
        prefix_text = f"{prefix}\n" if prefix else ""
        suffix_text = f"\n{suffix}" if suffix else ""
        if str(parse_mode).lower() == "html":
            if isinstance(prefix, (AuthorEmojiHeader, DatedHeader)):
                prefix_text = prefix.html_with_emoji() + "\n"
            else:
                prefix_text = html.escape(prefix_text)
            suffix_text = html.escape(suffix_text)
        return prefix_text + text + suffix_text

    def _route_affixed_queued_operation(
        self,
        operation: str,
        args: tuple,
        kwargs: Mapping[str, object],
        *,
        eventual_capable: bool,
        content_key: str,
        content_index: int,
        prefix: object = "",
        suffix: object = "",
    ) -> SendReceipt:
        queued_kwargs = dict(kwargs)
        prefix = queued_kwargs.pop("prefix", prefix)
        suffix = queued_kwargs.pop("suffix", suffix)
        queued_args = list(args)
        if len(queued_args) > content_index:
            content = queued_args[content_index]
            queued_args[content_index] = self._affix_queued_content(
                content, prefix, suffix, queued_kwargs.get("parse_mode", "")
            )
        else:
            content = queued_kwargs.get(content_key, "")
            queued_kwargs[content_key] = self._affix_queued_content(
                content, prefix, suffix, queued_kwargs.get("parse_mode", "")
            )
        return self._route_queued_operation(
            operation, tuple(queued_args), queued_kwargs, eventual_capable=eventual_capable
        )

    def _route_queued_operation(
        self,
        operation: str,
        args: tuple,
        kwargs: Mapping[str, object],
        *,
        eventual_capable: bool,
    ) -> SendReceipt:
        if operation not in QUEUED_OPERATIONS:
            raise QueueEnqueueError(f"Unsupported queued operation: {operation}")
        queued_kwargs = dict(kwargs)
        sender_bot_id = queued_kwargs.pop("_sender_bot_id", None)
        slave_id = queued_kwargs.pop("_slave_id", None)
        send_mode = queued_kwargs.pop("_send_mode", "blocking")
        force_main_bot = queued_kwargs.pop("_force_main_bot", False)
        queued_kwargs.pop("_required_sender_bot_id", None)
        db_log_context = queued_kwargs.pop("_queued_db_log_context", None)
        if db_log_context is not None and not isinstance(db_log_context, QueuedDbLogContext):
            raise QueueEnqueueError("_queued_db_log_context must be a QueuedDbLogContext when supplied.")
        if send_mode not in {"blocking", "eventual", "low"}:
            raise QueueEnqueueError("_send_mode must be 'blocking', 'eventual' or 'low'.")
        quoted = None
        reply_to = queued_kwargs.get("reply_to_message_id")
        if operation in REPLY_SENDER_OPERATIONS and reply_to is not None:
            # Telegram lets a bot quote its own message but not another bot's, so the bot that posted the
            # message sends the reply. If it cannot, or the message was deleted, the media goes out unquoted.
            quoted = self.channel.db.get_msg_log(master_msg_id=TgChatMsgIDStr(
                f"{self._queued_chat_id_argument(operation, args, queued_kwargs)}.{reply_to}"))
            queued_kwargs["allow_sending_without_reply"] = True
        sticker = queued_kwargs.pop(STICKER_KEY, None)
        if sticker is not None:
            # Queue the sticker instead of the picture; its row keeps the picture in case Telegram refuses the sticker.
            shared: dict[str, object] = {
                key: queued_kwargs[key]
                for key in ("message_thread_id", "reply_to_message_id", "disable_notification",
                            "allow_sending_without_reply") if key in queued_kwargs}
            operation, args, queued_kwargs = "send_sticker", args[:1], {
                **shared, **cast(dict, sticker), STICKER_PICTURE_KEY: (operation, args, queued_kwargs)}
        if quoted is not None:
            queued_kwargs["_required_sender_bot_id"] = quoted.sender_bot_id or "__main__"

        chat_id = self._queued_chat_id_argument(operation, args, queued_kwargs)
        normalized_chat_id = self._normalize_telegram_chat_id(chat_id)
        has_callback = _has_callback_keyboard(queued_kwargs.get("reply_markup"))
        cleanup_tls = getattr(self, "_cleanup_tls", None)
        cleanup_files = getattr(cleanup_tls, "pending_cleanup", [])[:]
        if cleanup_tls is not None:
            cleanup_tls.pending_cleanup = []

        function = self._queued_operation_callable(operation)
        function_args = (self,) + args
        aggregation = self.live_aggregation
        if aggregation._source_delivery.get() is not None:
            # Source receipts register buttons after durable finalization.
            slave_id = slave_id or aggregation._source_delivery.get()["key"][0]
            if sender_bot_id and not eventual_capable:
                queued_kwargs["_required_sender_bot_id"] = str(sender_bot_id)
            elif not eventual_capable or has_callback or force_main_bot:
                queued_kwargs["_required_sender_bot_id"] = "__main__"
            return self._enqueue_eventual_send(str(slave_id), normalized_chat_id,
                function, function_args, queued_kwargs, cleanup_files=cleanup_files,
                db_log_context=db_log_context)

        if eventual_capable and send_mode != "blocking" and slave_id and not has_callback:
            return self._enqueue_eventual_send(
                str(slave_id),
                normalized_chat_id,
                function,
                function_args,
                queued_kwargs,
                send_mode=send_mode,
                cleanup_files=cleanup_files,
                db_log_context=db_log_context,
            )

        blocking_kwargs = dict(queued_kwargs)
        required_sender_bot_id = str(sender_bot_id) if sender_bot_id and not eventual_capable else None
        if required_sender_bot_id is not None:
            blocking_kwargs["_required_sender_bot_id"] = required_sender_bot_id
        if force_main_bot or (eventual_capable and has_callback) or (
            not eventual_capable and required_sender_bot_id is None
        ):
            blocking_kwargs["_required_sender_bot_id"] = "__main__"
        if send_mode == "low" and not eventual_capable:
            blocking_kwargs["_send_mode"] = "low"
        return self._enqueue_blocking_send_and_wait(
            str(slave_id) if slave_id else None,
            normalized_chat_id,
            function,
            function_args,
            blocking_kwargs,
            cleanup_files=cleanup_files,
            db_log_context=db_log_context,
        )

    def _call_direct_operation(
        self, operation: str, args: tuple, kwargs: Mapping[str, object]
    ) -> object:
        return getattr(self._bot, operation)(
            *args, **self._upload_timeout_kwargs(args, self._strip_private_queue_metadata(kwargs)))

    @staticmethod
    def _parse_metrics_config(metrics_cfg: object, logger) -> tuple[int, Optional[tuple[str, int]]]:
        top_n = 20
        if metrics_cfg is None:
            return top_n, None
        if not isinstance(metrics_cfg, collections.abc.Mapping):
            logger.warning("Invalid metrics config, Prometheus endpoint disabled: %s", metrics_cfg)
            return top_n, None

        try:
            parsed_top_n = int(metrics_cfg.get('top_n', top_n))
            if parsed_top_n < 0:
                raise ValueError
            top_n = parsed_top_n
        except (TypeError, ValueError):
            logger.warning("Invalid metrics top_n, using default %d: %s", top_n, metrics_cfg.get('top_n'))

        host = metrics_cfg.get('host', '127.0.0.1')
        if not isinstance(host, str) or not host:
            logger.warning("Invalid metrics host, Prometheus endpoint disabled: %s", host)
            return top_n, None

        try:
            port = int(metrics_cfg.get('port', 9101))
            if not 0 <= port <= 65535:
                raise ValueError
        except (TypeError, ValueError):
            logger.warning("Invalid metrics port, Prometheus endpoint disabled: %s", metrics_cfg.get('port'))
            return top_n, None

        return top_n, (host, port)

    def _start_metrics_endpoint(self, host: str, port: int):
        from .etm_metrics import start_metrics_server

        try:
            return start_metrics_server(host, port, registry=self._metrics.registry)
        except OSError as error:
            self.logger.warning(
                "Unable to start Prometheus endpoint on %s:%d: %s", host, port, error
            )
            return None

    def _register_runtime_metric_collectors(self, top_n: int) -> None:
        """Bind bounded scrape callbacks after all outbound runtime state exists."""
        from .etm_metrics import DestinationQueueSnapshot, WorkerSnapshot

        def destination_snapshot() -> list[DestinationQueueSnapshot]:
            return [
                DestinationQueueSnapshot(destination, depth, oldest_age)
                for destination, depth, oldest_age in self._outbound_queue.destination_snapshot(top_n)
            ]

        def worker_snapshot() -> WorkerSnapshot:
            worker = getattr(self, "_send_worker_thread", None)
            return WorkerSnapshot(
                healthy=bool(worker is not None and worker.is_alive()),
                in_flight=self._outbound_scheduler.in_flight_count(),
            )

        self._metrics.register_destination_queue_collector(destination_snapshot, top_n)
        self._metrics.register_worker_collector(worker_snapshot)
        self._metrics.register_cooldown_collector(self._cooldown_snapshot)
        self._metrics.register_auxiliary_count_collector(self._auxiliary_count_snapshot)
        self._metrics.register_membership_cache_collector(self._membership_cache_snapshot)
        self._metrics.register_rate_limit_occupancy_collector(self._rate_limit_occupancy_snapshot)

    def _get_bot_chat_state_lock(self):
        lock = getattr(self, "_bot_chat_state_lock", None)
        if lock is not None:
            return lock
        with self._bot_chat_state_lock_initialization_lock:
            lock = getattr(self, "_bot_chat_state_lock", None)
            if lock is None:
                lock = threading.Lock()
                self._bot_chat_state_lock = lock
            return lock

    def _cooldown_snapshot(self) -> dict[str, float]:
        now = time.monotonic()
        cooldowns = {"main": 0.0, "auxiliary": 0.0}
        with self._get_bot_chat_state_lock():
            cooldown_entries = tuple(self._bot_chat_disabled_until.items())
        for key, deadline in cooldown_entries:
            sender_kind = "main" if key[0] is None else "auxiliary"
            cooldowns[sender_kind] = max(cooldowns[sender_kind], max(0.0, deadline - now))
        return cooldowns

    def _auxiliary_count_snapshot(self) -> dict[str, int]:
        if not self.bot_pool:
            return {"enabled": 0, "disabled": 0}
        return self.bot_pool.auxiliary_count_snapshot()

    def _membership_cache_snapshot(self) -> dict[str, int]:
        if not self.bot_pool:
            return {"member": 0, "not_member": 0, "unknown_probe_pending": 0}
        return self.bot_pool.membership_cache_snapshot()

    def _rate_limit_occupancy_snapshot(self) -> dict[str, float]:
        occupancy = self._rate_limiter.occupancy_snapshot()
        if self.bot_pool:
            for scope, value in self.bot_pool.rate_limit_occupancy_snapshot().items():
                occupancy[scope] = max(occupancy[scope], value)
        return occupancy

    def _init_bot_pool(self, aux_configs: list, config: dict, channel: 'TelegramChannel'):
        """Initialize the auxiliary bot pool from config."""
        req_kwargs = {
            'read_timeout': 15.0,
            'connection_pool_size': self._default_connection_pool_size(config),
        }
        conf_req_kwargs = config.get('request_kwargs')
        if isinstance(conf_req_kwargs, collections.abc.Mapping):
            req_kwargs.update(conf_req_kwargs)
        request_kwargs = self._normalize_request_kwargs(req_kwargs)

        main_token = config['token']
        seen_tokens = {main_token}
        aux_bots: list = []

        for entry in aux_configs:
            if not isinstance(entry, dict) or not isinstance(entry.get('token'), str):
                self.logger.warning("Invalid auxiliary_bots entry (missing token string), skipping: %s", entry)
                continue
            token = entry['token']
            if token in seen_tokens:
                self.logger.warning("Duplicate bot token in auxiliary_bots, skipping")
                continue
            seen_tokens.add(token)

            aux_bot = AuxiliaryBot(
                token=token,
                request_kwargs=request_kwargs,
                base_url=channel.flag('api_base_url') or None,
                base_file_url=channel.flag('api_base_file_url') or None,
                local_mode=self._local_mode,
            )
            aux_bot.bind_runtime(self._runtime)
            if aux_bot.initialize():
                aux_bots.append(aux_bot)
                if token in channel.custom_emoji.config.auxiliary_tokens:
                    self._custom_emoji_auxiliary_ids |= {str(aux_bot.bot_id)}
            else:
                self.logger.error("Skipping auxiliary bot with invalid token")

        if aux_bots:
            self.bot_pool = BotPool(aux_bots, self)
            self.logger.info("Initialized bot pool with %d auxiliary bot(s)", len(aux_bots))

    def _create_queued_message_placeholder(self, chat_id: int, task_id: str):
        """Create a placeholder message object for queued execution."""
        placeholder = QueuedSendPlaceholder(
            chat_id=chat_id,
            message_id=int(time.time() * 1000),
            date=int(time.time()),
            text="[Message queued for delivery]",
            task_id=task_id,
        )
        self.logger.debug("Created queued message placeholder for chat %s", chat_id)
        return placeholder

    # Queue rows remain durable only until the scheduler commits their deletion.
    def _queue_operation(self, operation: str) -> Callable[..., object]:
        method = getattr(self._bot, operation, None)
        if not callable(method):
            raise QueueEnqueueError(f"Telegram bot has no queued operation {operation!r}.")
        return cast(Callable[..., object], method)

    def _enqueue_requests(
        self,
        requests: list[QueueRequest],
        *,
        db_log_context: Optional[QueuedDbLogContext] = None,
        history_keys: Collection[str] = (),
    ) -> tuple[str, Future]:
        with self._outbound_scheduler._lock:
            if self._outbound_scheduler.stopping:
                failure = self._outbound_scheduler.failure
                if failure is not None:
                    raise QueuePersistenceError(str(failure)) from None
                raise SchedulerStoppedError("Outbound scheduler stopped.") from None
            durable_requests = requests
            if db_log_context is not None:
                encoded_context = self._encode_queued_log_context(db_log_context)
                durable_requests = [
                    QueueRequest(
                        request.operation,
                        request.args,
                        request.kwargs,
                        encoded_context,
                        request.cleanup_files,
                        request.predecessor_id,
                    )
                    for request in requests
                ]
            aggregation = self.live_aggregation
            durable_requests = aggregation.bind_independent_requests(durable_requests)
            row_id, waiter = self._outbound_queue.enqueue_many(
                durable_requests, self._queue_operation, history_keys=history_keys,
                logical_split=aggregation.source_split(),
            )
            aggregation.note_independent_enqueued(row_id, low=requests[0].kwargs.get("_send_mode") == "low")
            if db_log_context is not None:
                with self._queued_db_log_context_lock:
                    self._queued_completion_callbacks[row_id] = db_log_context.on_complete
            self._outbound_scheduler.wake_event.set()
            return str(row_id), waiter

    def _enqueue_send_task(
        self,
        function: Callable,
        args: tuple,
        kwargs: dict,
        cleanup_files: Optional[list] = None,
        *,
        db_log_context: Optional[QueuedDbLogContext] = None,
    ) -> str:
        operation = function.__name__
        telegram_args = args[1:] if args and args[0] is self else args
        queued_kwargs = dict(kwargs)
        try:
            row_id, _ = self._enqueue_requests([
                QueueRequest(
                    operation=operation,
                    args=telegram_args,
                    kwargs=queued_kwargs,
                    cleanup_files=tuple(str(path) for path in cleanup_files or ()),
                )
            ], db_log_context=db_log_context)
        except BaseException:
            for path in cleanup_files or ():
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
            raise
        return row_id

    def _enqueue_eventual_send(
        self,
        slave_id: str,
        chat_id: int,
        function: Callable,
        args: tuple,
        kwargs: dict,
        *,
        send_mode: str = "eventual",
        cleanup_files: Optional[list] = None,
        db_log_context: Optional[QueuedDbLogContext] = None,
    ) -> SendReceipt:
        queued_kwargs = dict(kwargs)
        queued_kwargs["_slave_id"] = slave_id
        queued_kwargs["_send_mode"] = send_mode
        row_id = self._enqueue_send_task(
            function,
            args,
            queued_kwargs,
            cleanup_files=cleanup_files,
            db_log_context=db_log_context,
        )
        return self._make_send_receipt(
            self._create_queued_message_placeholder(chat_id, row_id), queued=True, task_id=row_id
        )

    def _enqueue_blocking_send_and_wait(
        self,
        slave_id: Optional[str],
        chat_id: int,
        function: Callable,
        args: tuple,
        kwargs: dict,
        *,
        cleanup_files: Optional[list] = None,
        db_log_context: Optional[QueuedDbLogContext] = None,
    ) -> SendReceipt:
        queued_kwargs = dict(kwargs)
        if slave_id:
            queued_kwargs["_slave_id"] = slave_id
        queued_kwargs.setdefault("_send_mode", "blocking")
        timeout = self.file_transfer_timeout(self.BLOCKING_SEND_TIMEOUT, media_size((args, kwargs)))
        try:
            row_id, queue_waiter = self._enqueue_requests([
                QueueRequest(
                    function.__name__,
                    args[1:] if args and args[0] is self else args,
                    queued_kwargs,
                    cleanup_files=tuple(str(path) for path in cleanup_files or ()),
                )
            ], db_log_context=db_log_context)
        except BaseException:
            for path in cleanup_files or ():
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
            raise
        try:
            result = queue_waiter.result(timeout=timeout)
        except FutureTimeoutError as error:
            if queued_kwargs["_send_mode"] == "low":
                self._withdraw_row(int(row_id))  # The caller repeats it.
            raise RuntimeError(
                f"Blocking send to chat {chat_id} timed out after {timeout:g}s"
            ) from error
        return self._make_send_receipt(
            result,
            sender_bot_id=getattr(queue_waiter, "sender_bot_id", None),
            task_id=row_id,
            durable_db_logged=db_log_context is not None,
        )

    def enqueue_history_operation(
        self,
        *,
        source_key: str,
        target_chat_id: int,
        operation: str,
        args: tuple,
        kwargs: Mapping[str, object],
        history_entry_ids: Collection[int],
        history_keys: Collection[str] = (),
    ) -> Future:
        del target_chat_id
        request_kwargs = dict(kwargs)
        source_sender = request_kwargs.pop('_required_sender_bot_id', None)
        metadata = request_kwargs.get(HISTORY_REPLAY_KEY)
        if metadata is not None and not isinstance(metadata, dict):
            raise QueueEnqueueError("History replay metadata must be a mapping.")
        replay = dict(metadata or {})
        if source_sender is not None:
            replay.setdefault('source_sender_bot_id', source_sender)
        replay.update(source_key=source_key, entry_ids=list(history_entry_ids))
        request_kwargs[HISTORY_REPLAY_KEY] = replay
        request_kwargs["_slave_id"] = HISTORY_SOURCE_PREFIX + source_key
        request_kwargs["_send_mode"] = "eventual"
        _row_id, waiter = self._enqueue_requests(
            [QueueRequest(operation, args, request_kwargs)], history_keys=history_keys
        )
        return waiter

    def history_ownership_page(self, after: str = "", limit: int = 100) -> list[str]:
        return self._outbound_queue.history_ownership_page(after, limit)

    def owned_history_entries(self, keys: Collection[str]) -> set[str]:
        return self._outbound_queue.owned_history_entries(keys)

    def forget_history_entries(self, keys: Collection[str]) -> None:
        self._outbound_queue.forget_history_entries(keys)

    def _enqueue_blocking_api_operation(
        self,
        *,
        target_chat_id: int,
        operation: str,
        args: tuple,
        kwargs: Mapping[str, object],
        required_sender_bot_id: Optional[str],
    ) -> object:
        del target_chat_id
        request_kwargs = dict(kwargs)
        request_kwargs["_send_mode"] = "blocking"
        if required_sender_bot_id is not None:
            request_kwargs["_required_sender_bot_id"] = required_sender_bot_id
        timeout = self.file_transfer_timeout(self.BLOCKING_SEND_TIMEOUT, media_size((args, kwargs)))
        _row_id, waiter = self._enqueue_requests([QueueRequest(operation, args, request_kwargs)])
        return waiter.result(timeout=timeout)

    def _enqueue_main_chat_mutation(
        self, operation: str, args: tuple, kwargs: Mapping[str, object]
    ) -> object:
        telegram_kwargs = self._strip_private_queue_metadata(kwargs)
        target_chat_id = OutboundQueue._destination(
            self._queue_operation(operation), args, telegram_kwargs
        )
        return self._enqueue_blocking_api_operation(
            target_chat_id=target_chat_id,
            operation=operation,
            args=args,
            kwargs=telegram_kwargs,
            required_sender_bot_id="__main__",
        )

    def _is_main_sender_id(self, sender_id: Optional[str]) -> bool:
        me = getattr(self, 'me', None)
        return sender_id == '__main__' or (
            sender_id is not None and me is not None and sender_id == str(me.id)
        )

    def queued_aggregation_deadline(self, row):
        deadline = self.live_aggregation.deadline(row)
        if deadline is None and row.operation == "send_sticker":
            try:
                sticker = self._outbound_queue.decode_payload_raw(
                    self._outbound_queue.load_queued(row.id).payload)[1].get("sticker")
            except QueueError:
                return None  # sending the row reports it
            if (isinstance(sticker, str) and sticker.startswith(PENDING_PREFIX)
                    and self.channel.qq_stickers.is_making(sticker)):
                return row.created_at + MAKING_SECONDS
        return deadline

    def materialize_queued_aggregation(self, row, selection):
        return self.live_aggregation.materialize(row, selection)

    def select_sender(self, row, now: float) -> SenderSelectionResult:
        chat_id = row.telegram_chat_id
        operation = getattr(row, "operation", None)
        gif = operation == "send_animation" or row.id in self._outbound_queue.gif_rows
        spare = self.LOW_ROW_SPARE_SENDS if row.priority < 0 and not row.overdue else 0
        required = row.required_sender_bot_id
        if row.slave_id and row.slave_id.startswith(HISTORY_SOURCE_PREFIX):
            # Older replays stored the acquisition bot here, not a send constraint.
            required = None
        if self._is_main_sender_id(required):
            return self._select_available_sender(SenderSelection(self._bot, None), chat_id, now, gif, spare)
        if required is not None:
            auxiliary = self.bot_pool.get_bot_by_id(required) if self.bot_pool else None
            if auxiliary is not None and not auxiliary.disabled:
                membership = auxiliary.check_membership_tri(chat_id)
                if membership is None:
                    return SenderSelectionResult(retry_at=now + self.MEMBERSHIP_RECHECK_SECONDS)
                if membership is True:
                    return self._select_available_sender(
                        SenderSelection(auxiliary.bot, str(auxiliary.bot_id)), chat_id, now, gif, spare
                    )
            if operation not in REPLY_SENDER_OPERATIONS:
                return SenderSelectionResult(terminal_error_class="required_sender_unavailable")

        # The bot that sends the source's other messages comes first for these, and later for a low row.
        preferred_rank, main_rank, other_rank = (1, 2, 0) if row.priority < 0 else (0, 1, 2)
        candidates: list[tuple[int, str, SenderSelection, float]] = []
        main_selection = SenderSelection(self._bot, None)
        main_result = self._select_available_sender(main_selection, chat_id, now, gif, spare)
        if main_result.selection is not None:
            candidates.append((main_rank, "", main_selection, now))
        elif main_result.retry_at is not None:
            candidates.append((main_rank, "", main_selection, main_result.retry_at))

        membership_retry_at: Optional[float] = None
        if self.bot_pool:
            for auxiliary, membership in self.bot_pool.candidate_bots(chat_id):
                if membership is None:
                    retry_at = now + self.MEMBERSHIP_RECHECK_SECONDS
                    membership_retry_at = (
                        retry_at
                        if membership_retry_at is None
                        else min(membership_retry_at, retry_at)
                    )
                elif membership:
                    selection = SenderSelection(auxiliary.bot, str(auxiliary.bot_id))
                    candidate_result = self._select_available_sender(selection, chat_id, now, gif, spare)
                    if candidate_result.selection is not None:
                        deadline = now
                    elif candidate_result.retry_at is not None:
                        deadline = candidate_result.retry_at
                    else:
                        continue
                    preferred = self.bot_pool.preferred_sender(row.slave_id) if row.slave_id else None
                    affinity_rank = preferred_rank if preferred is auxiliary else other_rank
                    candidates.append((affinity_rank, str(auxiliary.bot_id), selection, deadline))
        selectable = [candidate for candidate in candidates if candidate[3] <= now]
        if selectable:
            with self._get_bot_chat_state_lock():
                last = {bot_id for bot_id, until in self._gif_last_choice_until.items() if until > now}
            if last and (row.priority < 0 or not (gif or self._is_new_message_with_gif(row))):
                last.clear()
            _rank, _bot_id, selection, _deadline = min(
                selectable, key=lambda candidate: (candidate[2].sender_bot_id in last, *candidate[:2]))
            return SenderSelectionResult(selection=selection)
        if membership_retry_at is not None:
            return SenderSelectionResult(retry_at=membership_retry_at)
        retry_deadlines = [candidate[3] for candidate in candidates]
        if retry_deadlines:
            return SenderSelectionResult(retry_at=min(retry_deadlines))
        return SenderSelectionResult(retry_at=now + self.MEMBERSHIP_RECHECK_SECONDS)

    def _is_new_message_with_gif(self, row) -> bool:
        """Whether the row is a combined message with GIFs that does not join a message its bot sent before."""
        from .queued_log import decode_aggregation
        payload = None if row.log_context is None else self._outbound_queue.aggregation_context(row.id)
        context = decode_aggregation(payload) if payload else None
        return (context is not None and context["kind"] == ContextKind.LOGICAL and not context.get("base")
                and any("media" in member and member["media"][0] == TGMsgType.Animation for member in context["members"]))

    @staticmethod
    def _retry_after_key(sender_bot_id: Optional[str], chat_id: int, gif: bool) -> tuple:
        """A flood wait on GIFs cools down the bot's GIFs in every chat; any other one cools down the bot in this chat."""
        return (sender_bot_id, "gif" if gif else chat_id)

    def _record_flood_wait(self, row, selection: SenderSelection, chat_id: int, retry_at: float) -> None:
        """Keep the wait, and which row has GIFs: the row heads that a sender is chosen for do not show them."""
        gif = OutboundQueue.carries_gif(row.operation, row.payload)
        if gif:
            self._outbound_queue.gif_rows.add(row.id)
        key = self._retry_after_key(selection.sender_bot_id, chat_id, gif)
        with self._get_bot_chat_state_lock():
            # GIFs of all chats share one wait, which a shorter one from another chat must not end.
            self._bot_chat_disabled_until[key] = max(self._bot_chat_disabled_until.get(key, 0.0), retry_at)
            now = time.monotonic()
            if gif and retry_at <= now + self.GIF_FAILED_WAIT_SECONDS:
                self._gif_last_choice_until[selection.sender_bot_id] = now + self.GIF_LAST_CHOICE_SECONDS

    def _select_available_sender(
        self, selection: SenderSelection, chat_id: int, now: float, gif: bool, spare: int
    ) -> SenderSelectionResult:
        with self._get_bot_chat_state_lock():
            cooldown_until = max(
                self._bot_chat_disabled_until.get(key, 0.0)
                for key in {(selection.sender_bot_id, chat_id),
                            self._retry_after_key(selection.sender_bot_id, chat_id, gif)}
            )
        limiter_delay = self._sender_limiter_delay(selection, chat_id, spare)
        retry_at = max(cooldown_until, now + limiter_delay)
        if retry_at > now:
            return SenderSelectionResult(retry_at=retry_at)
        return SenderSelectionResult(selection=selection)

    def _sender_limiter_delay(self, selection: SenderSelection, chat_id: int, spare: int) -> float:
        if selection.sender_bot_id is None:
            peek_delay = getattr(self._rate_limiter, "peek_delay", None)
            return 0.0 if peek_delay is None else float(peek_delay(chat_id, spare))
        auxiliary = self.bot_pool.get_bot_by_id(selection.sender_bot_id) if self.bot_pool else None
        return 0.0 if auxiliary is None else float(auxiliary.peek_delay(chat_id, spare))

    def acquire_sender_limits(self, selection: SenderSelection, telegram_chat_id: int) -> bool:
        if selection.sender_bot_id is None:
            return self._rate_limiter.try_acquire(telegram_chat_id)
        auxiliary = self.bot_pool.get_bot_by_id(selection.sender_bot_id) if self.bot_pool else None
        return auxiliary is not None and auxiliary.try_acquire_limits(telegram_chat_id)

    @staticmethod
    def _rewind_queued_files(args: tuple, kwargs: Mapping[str, object]) -> None:
        seen: set[int] = set()

        def rewind(value: object) -> None:
            if id(value) in seen:
                return
            seen.add(id(value))
            if isinstance(value, InputFile):
                rewind(value.input_file_content)
                return
            if isinstance(value, InputMedia):
                rewind(value.media)
                for field in ("thumbnail", "cover", "photo"):
                    attachment = getattr(value, field, None)
                    if attachment is not None:
                        rewind(attachment)
                return
            if isinstance(value, Mapping):
                for item in value.values():
                    rewind(item)
                return
            if isinstance(value, (tuple, list)):
                for item in value:
                    rewind(item)
                return
            seek = getattr(value, "seek", None)
            if callable(seek):
                seek(0)

        rewind(args)
        rewind(kwargs)

    @staticmethod
    def _queued_content_argument(
        args: tuple,
        kwargs: Mapping[str, object],
        content_key: str,
        content_index: int,
    ) -> tuple[Optional[str], bool]:
        if len(args) > content_index:
            content = args[content_index]
            return (content, True) if isinstance(content, str) else (None, True)
        content = kwargs.get(content_key)
        return (content, False) if isinstance(content, str) else (None, False)

    @staticmethod
    def _without_custom_emoji(
        operation: str, args: tuple, kwargs: dict,
    ) -> tuple[tuple, dict, bool]:
        """Return the call with its custom emoji tags (header and body) replaced by plain emoji, and whether it had any.

        The tags are only ever written for HTML sends, so other sends are left as they are.
        """
        if str(kwargs.get("parse_mode", "")).lower() != "html":
            return args, kwargs, False
        content_spec = _QUEUED_CONTENT_SPECS.get(operation)
        if content_spec is None:
            return args, kwargs, False
        content_key, content_index, _limit = content_spec
        content, positional = TelegramBotManager._queued_content_argument(args, kwargs, content_key, content_index)
        if content is None or "<tg-emoji" not in content:
            return args, kwargs, False
        plain = strip_custom_emoji_tag(content)
        if plain == content:
            return args, kwargs, False
        if positional:
            plain_args = list(args)
            plain_args[content_index] = plain
            return tuple(plain_args), kwargs, True
        return args, {**kwargs, content_key: plain}, True

    def _sender_can_send_custom_emoji(self, selection: SenderSelection) -> bool:
        """The main bot always may; an auxiliary bot only when its entry opts in."""
        if selection.sender_bot_id is None:
            return True
        return selection.sender_bot_id in self._custom_emoji_auxiliary_ids

    @staticmethod
    def _queued_full_content(
        operation: str, args: tuple, kwargs: Mapping[str, object],
    ) -> Optional[tuple[str, int, str, bool]]:
        content_spec = _QUEUED_CONTENT_SPECS.get(operation)
        if content_spec is None:
            return None
        content_key, content_index, content_limit = content_spec
        content, positional = TelegramBotManager._queued_content_argument(args, kwargs, content_key, content_index)
        if content is None or len(content) < content_limit:
            return None
        return content_key, content_index, content, positional

    def _queued_completion_result(
        self, row, args: tuple, kwargs: dict, result: object, selection: SenderSelection,
    ) -> object:
        uncut = kwargs.get("_live_aggregate") or RICH_MEDIA_KEY in kwargs
        content = None if uncut else self._queued_full_content(row.operation, args, kwargs)
        if content is None:
            return result
        content_key, _index, full_content, _positional = content
        parse_mode = str(kwargs.get("parse_mode", "")).lower()
        attachment_content = full_content
        if parse_mode == "html":
            attachment_content = (
                "<html><head><meta charset='utf-8'></head>"
                "<body><pre style='white-space:pre-wrap'>" + full_content + "</pre></body></html>"
            )
        chat_id = self._queued_chat_id_argument(row.operation, args, kwargs)
        message_id = getattr(result, "message_id", None)
        if chat_id is None or isinstance(message_id, bool) or not isinstance(message_id, int) or message_id <= 0:
            raise InvalidTelegramResponseError("Telegram returned no usable message ID for the full-content attachment.")
        try:
            receipt = self.encode_queued_completion_receipt(result, selection)
        except QueuePersistenceError as error:
            raise InvalidTelegramResponseError("Unable to preserve the primary Telegram response.") from error
        extension = ".md" if parse_mode == "markdown" else ".html" if parse_mode == "html" else ".txt"
        label = "Message" if content_key == "text" else "Caption"
        return QueuedDeliveryResult(result, QueueRequest("send_document", (), {
            "chat_id": chat_id,
            "document": attachment_content.encode("utf-8"),
            "filename": f"{chat_id}_{message_id}{extension}",
            "reply_to_message_id": message_id,
            "caption": f"{label} is truncated due to its length. Full message is sent as attachment.",
            "_slave_id": row.slave_id,
            SUPPLEMENTAL_KEY: True,
            **({"message_thread_id": kwargs["message_thread_id"]} if "message_thread_id" in kwargs else {}),
        }), receipt)

    @staticmethod
    def _rich_file_ids(blocks: list[dict]) -> list[str]:
        """The file ids in the blocks of a message with files in its text, in reading order."""
        found: list[str] = []
        kinds = {"photo", "animation", "video", "document", "voice_note"}
        for block in blocks:
            file = block.get(block["type"]) if block["type"] in kinds else None
            if file is not None:
                found.append((file[-1] if isinstance(file, list) else file)["file_id"])
            else:
                found += TelegramBotManager._rich_file_ids(block.get("blocks", []))
        return found

    @staticmethod
    def _call_rich_message(
        sender: SyncBotProtocol, operation: str, media: list, captioned: bool, lead: str | None, args: tuple,
        kwargs: dict,
    ) -> TelegramMessage:
        """Send or edit a text with files in it, which python-telegram-bot has no method for. ``lead`` starts the text.

        With ``captioned``, one file goes out as a normal photo, GIF, video or file, with the text as its caption if it
        fits; a voice never does. Without a ``lead``, Telegram refuses the message, for its button if for nothing else.
        """
        TelegramBotManager._rewind_queued_files((media,), {})
        request = inspect.signature(getattr(telegram.Bot, operation)).bind(None, *args, **kwargs).arguments
        request.update(request.pop("api_kwargs", {}))  # The thumbnails of videos.
        timeouts = {key: request.pop(key) for key in ("read_timeout", "write_timeout") if key in request}
        reply_to = request.pop("reply_to_message_id", None)
        without_reply = request.pop("allow_sending_without_reply", None)
        if reply_to is not None:
            request["reply_parameters"] = ReplyParameters(reply_to, allow_sending_without_reply=without_reply)
        if lead is None:
            request["reply_markup"] = InlineKeyboardMarkup([[InlineKeyboardButton("-", callback_data="-" * 65)]])
            captioned, lead = False, ""
        text = str(request.pop("text"))
        entries: list[dict] = []
        for index, item in enumerate(media):
            tag = ""
            if item is not None:
                tag, source = RICH_MEDIA_TAGS[type(item)].format(index), item.media
                if isinstance(source, InputFile):
                    request[f"file{index}"] = source
                    source = source.attach_uri or f"attach://file{index}"
                entry = {"type": item.type, "media": source, **video_shape(item)}
                if getattr(item, "thumbnail", None):
                    entry["thumbnail"] = item.thumbnail
                if item.type == "document":
                    # Otherwise Telegram takes a song, video or GIF for one and then refuses it as a document.
                    entry["disable_content_type_detection"] = True
                entries.append({"id": str(index), "media": entry})
            text = text.replace(RICH_MEDIA_SLOT, tag, 1) if RICH_MEDIA_SLOT in text else text + tag
        request.pop("self", None)
        parse_mode = request.pop("parse_mode", None)
        caption = lead + _RICH_FILE.sub("", text)
        if (captioned and len(entries) == 1 and entries[0]["media"]["type"] != "voice_note"
                and utf16_length(html.unescape(re.sub(r"<[^>]*>", "", caption))) <= _CAPTION_LIMIT):
            file = {**entries[0]["media"], "caption": caption, "parse_mode": parse_mode}
            if operation == "send_message":
                kind, source = file.pop("type"), file.pop("media")
                method, request = f"send{kind.capitalize()}", {**request, **file, kind: source}
            else:
                method, request["media"] = "editMessageMedia", file
            answer = cast(dict, sender.do_api_request(method, api_kwargs=request, **timeouts))
            attachment = TelegramMessage.de_json(answer, None).effective_attachment
            file_id = getattr(attachment[-1] if isinstance(attachment, (list, tuple)) else attachment, "file_id")
            answer[RICH_MEDIA_KEY] = [item and file_id for item in media]
            return TelegramMessage.de_json(answer, None)
        # A picture is a block of its own, so the line breaks around it are not needed; several in a row share one.
        text = re.sub(rf"\n?((?:{_RICH_FILE.pattern})+)\n?", r"\1", text)
        text = re.sub(r"(?:<(?:img|video) [^>]*>(?:</video>)?){2,}", r"<tg-collage>\g<0></tg-collage>", text)
        text = lead + text.replace("\n", "<br/>")
        answer = cast(dict, sender.do_api_request(
            "sendRichMessage" if operation == "send_message" else "editMessageText",
            api_kwargs={**request, "rich_message": {"html": text, "media": entries}}, **timeouts))
        file_ids = TelegramBotManager._rich_file_ids(answer["rich_message"]["blocks"])
        if len(file_ids) != len(entries):
            raise InvalidTelegramResponseError(
                f"Telegram's answer has {len(file_ids)} of the {len(entries)} files in the message.")
        remaining = iter(file_ids)
        answer[RICH_MEDIA_KEY] = [item and next(remaining) for item in media]
        return TelegramMessage.de_json(answer, None)

    @staticmethod
    def _refused_rich_media(call: Callable[[list, None], object], media: list) -> dict[int, str]:
        """The files Telegram refuses, with its reason; its refusal of the whole message does not name them.

        Telegram looks at the files and at how the text shows them before it looks at the buttons. So a message with a
        button that has too much data is never posted, and is refused for another reason if one of the files is refused.
        """
        def refusal(part: list[int]) -> str:
            try:
                call([item if index in part else None for index, item in enumerate(media)], None)
            except telegram.error.BadRequest as error:
                return error.message
            except telegram.error.NetworkError as error:
                raise NothingPostedError(error.message) from error
            raise InvalidTelegramResponseError("Telegram accepted a button with too much data.")

        def search(part: list[int]) -> dict[int, str]:
            reason = refusal(part)
            if reason.lower() in accepted:
                return {}
            if len(part) == 1:
                return {part[0]: reason}
            middle = len(part) // 2
            return {**search(part[:middle]), **search(part[middle:])}

        # Its usual answer counts too: another one, such as missing rights in the chat, can end before the search does.
        accepted = {refusal([]).lower(), "button_data_invalid"}
        return search([index for index, item in enumerate(media) if item is not None])

    def _refusal_may_pass(self, row, reason: str) -> bool:
        """Whether the queue tries the row again, as Telegram may take the refused picture then."""
        return (row.priority <= 0 and reason.lower() == "image_process_failed"
                and self._outbound_queue.refused_picture_retries.get(row.id, 0) < len(self.REFUSED_PICTURE_WAITS))

    def _deliver_rich_message(
        self, row, sender: SyncBotProtocol, media: list, captioned: bool, left_out: dict[int, str], *args, **kwargs,
    ) -> TelegramMessage:
        """Send or edit a text with files in it, without the files in ``left_out`` and those Telegram refuses.

        A refused GIF or video is sent as a document first, as Telegram takes some only so inside a text.
        A refused call posts and changes nothing, so another one cannot double the message. It is not repeated when
        the row is tried again: after a flood wait the search for the refused files goes on where it was. No file is
        left out for a refusal that may pass: the row is tried again later then, and Telegram is asked anew.
        """
        refusals = self._outbound_queue.rich_media_refusals.setdefault(row.id, {})
        media = list(media)
        for index, reason in left_out.items():
            is_video = isinstance(media[index], (InputMediaAnimation, InputMediaVideo))
            media[index] = InputMediaDocument(media[index].media) if is_video else None
            if (index, is_video) not in refusals:  # Logged once, not at every try.
                refusals[index, is_video] = reason
                self.logger.warning("Queued row %s (%s): file %d of %d %s: error=%s", row.id, row.operation, index + 1,
                                    len(media), "goes out as a document" if is_video else "discarded", reason[:200])
        text, _ = self._queued_content_argument(args, kwargs, *_QUEUED_CONTENT_SPECS[row.operation][:2])

        def call(files: list, lead: str | None = "", again: bool = False) -> TelegramMessage:
            # Another bot does not know this one's file ids, and a text Telegram cannot parse is sent once more as plain.
            asked = (id(sender), text, lead, *(item and item.type for item in files))
            if asked in refusals and not again:
                raise telegram.error.BadRequest(refusals[asked])
            try:
                return self._call_rich_message(sender, row.operation, files, captioned, lead, args, kwargs)
            except telegram.error.BadRequest as error:
                refusals[asked] = error.message
                raise

        for again in (False, True):
            try:
                return call(media, again=again)
            except telegram.error.BadRequest as error:
                if "message is not modified" in error.message.lower():
                    if not self._outbound_queue.earlier_try_unconfirmed(row.id):
                        raise
                    # An earlier try was applied and its answer lost. An invisible change brings the file ids again.
                    return call(media, "\u2060")
                if again or self._refusal_may_pass(row, error.message):
                    raise
            refused = self._refused_rich_media(call, media)
            for reason in refused.values():
                if self._refusal_may_pass(row, reason):
                    raise telegram.error.BadRequest(reason)
            if refused:
                break
        return self._deliver_rich_message(row, sender, media, captioned, refused, *args, **kwargs)

    @staticmethod
    def _add_video_details(operation: str, args: tuple, kwargs: dict, media: list | None) -> None:
        """Add what the source did not give and Telegram does not find out about a large video.

        The arguments are copies made for one call.
        """
        def missing(file: object, given: Mapping[str, object]) -> dict[str, Any]:
            content = file.input_file_content if isinstance(file, InputFile) else file
            path = OutboundQueue._local_media_path(getattr(getattr(content, "raw", None), "name", content))
            if path is None or media_size(path) <= TELEGRAM_READS_VIDEO:
                return {}
            return {key: value for key, value in video_details(path).items() if not given.get(key)}

        if operation == "send_video":
            kwargs.update(missing(args[1] if len(args) > 1 else kwargs.get("video"), kwargs))
        thumbnails = {}
        for index, item in enumerate((*args, *kwargs.values()) if media is None else media):
            if isinstance(item, InputMediaVideo):
                details = missing(item.media, item.to_dict())
                if "thumbnail" in details:
                    # A field of its own, as python-telegram-bot uploads no thumbnail for a video given by its path.
                    thumbnails[f"thumbnail{index}"] = InputFile(details["thumbnail"])
                    details["thumbnail"] = f"attach://thumbnail{index}"
                for key, value in details.items():
                    object.__setattr__(item, "_duration" if key == "duration" else key, value)
        if thumbnails:
            kwargs["api_kwargs"] = {**kwargs.get("api_kwargs", {}), **thumbnails}

    def execute_queued_call(self, row, args: tuple, kwargs: dict, selection: SenderSelection) -> object:
        from .queued_log import decode_aggregation
        aggregation_context = decode_aggregation(row.log_context) if row.log_context else None
        if aggregation_context and aggregation_context["kind"] in {ContextKind.LOGICAL, ContextKind.MEMBER_UPDATE}:
            raise QueuePersistenceError("Aggregation must be materialized before Telegram execution.")
        sticker = kwargs.get("sticker")
        if isinstance(sticker, str) and sticker.startswith(PENDING_PREFIX):
            try:
                kwargs = {**kwargs, "sticker": self.channel.qq_stickers.sticker_file(
                    sticker, lambda: self._read_queued_picture(kwargs[STICKER_PICTURE_KEY]))}
            except Exception as error:  # noqa: BLE001 - whatever the reason, the picture can be sent
                return self._send_sticker_picture(
                    row, kwargs[STICKER_PICTURE_KEY], self._queued_chat_id_argument(row.operation, args, kwargs),
                    selection, f"its sticker was not made ({error})")
        sender = cast(SyncBotProtocol, selection.sender)
        method = getattr(sender, row.operation)
        telegram_kwargs = cast(dict, OutboundQueue.streaming_uploads(self._strip_private_queue_metadata(kwargs)))
        telegram_args = cast(tuple, OutboundQueue.streaming_uploads(args))
        media = cast(list | None, OutboundQueue.streaming_uploads(kwargs.get(RICH_MEDIA_KEY)))
        self._add_video_details(row.operation, telegram_args, telegram_kwargs, media)
        if media is not None:
            gone = {index: "temporary file is gone" for index, item in enumerate(media) if item is None}
            method = partial(self._deliver_rich_message, row, sender, media, "parse_mode" in kwargs, gone)
        uncut = kwargs.get("_live_aggregate") or media is not None
        telegram_kwargs = self._upload_timeout_kwargs((telegram_args, media), telegram_kwargs)
        migration_retried = False
        replay = kwargs.get(HISTORY_REPLAY_KEY)
        if row.operation == "copy_message" and isinstance(replay, dict) and replay.get("attempted_fallback"):
            self._outbound_queue.record_history_fallback(row.id, None)

        def invoke_method() -> object:
            if aggregation_context:
                purpose = "routing_hint" if aggregation_context.get("routing_hint") else aggregation_context["kind"]
                sender_kind = "auxiliary" if selection.sender_bot_id is not None else "main"
                self._outbound_queue.observe_metrics(
                    lambda metrics: metrics.record_aggregation_rpc(row.operation, purpose, sender_kind))
            return method(*telegram_args, **telegram_kwargs)

        def call_method() -> object:
            nonlocal migration_retried, telegram_args, telegram_kwargs
            try:
                return invoke_method()
            except telegram.error.ChatMigrated as error:
                if migration_retried:
                    raise
                migration_retried = True
                old_chat_id = self._queued_chat_id_argument(
                    row.operation, telegram_args, telegram_kwargs
                )
                try:
                    self.channel.chat_binding.chat_migration_by_id(old_chat_id, error.new_chat_id)
                except Exception as migration_error:
                    if getattr(row, "priority", 1) <= 0:
                        raise QueuedChatMigrationRetry(
                            str(migration_error), self.TRANSPORT_RETRY_SECONDS
                        ) from migration_error
                    raise
                telegram_args, telegram_kwargs = self._rewrite_queued_chat_id(
                    row.operation, telegram_args, telegram_kwargs, error.new_chat_id
                )
                self._rewind_queued_files(telegram_args, telegram_kwargs)
                if getattr(row, "priority", 1) <= 0:
                    raw_args, raw_kwargs = self._outbound_queue.decode_payload_raw(row.payload)
                    raw_args, raw_kwargs = self._rewrite_queued_chat_id(
                        row.operation, raw_args, raw_kwargs, error.new_chat_id
                    )
                    self._outbound_queue.retarget(
                        row.id, error.new_chat_id, raw_args, raw_kwargs
                    )
                    raise QueuedChatMigrationRetry(
                        f"Telegram chat migrated to {error.new_chat_id}."
                    ) from error
                try:
                    return invoke_method()
                except (telegram.error.RetryAfter, telegram.error.NetworkError) as retry_error:
                    setattr(retry_error, "_etm_telegram_chat_id", error.new_chat_id)
                    raise

        plain_args, plain_kwargs, has_custom_emoji = self._without_custom_emoji(
            row.operation, telegram_args, telegram_kwargs
        )
        if has_custom_emoji and (
            (not uncut and self._queued_full_content(row.operation, telegram_args, telegram_kwargs) is not None)
            or not self._sender_can_send_custom_emoji(selection)
        ):
            # Long content is cut and attached as a file, and the cut could split the tag.
            # A combined message and a message with files in its text are never cut.
            telegram_args, telegram_kwargs = plain_args, plain_kwargs
        full_args, full_kwargs = telegram_args, dict(telegram_kwargs)
        content = None if uncut else self._queued_full_content(row.operation, telegram_args, telegram_kwargs)
        if content is not None:
            content_key, content_index, full_content, is_positional = content
            truncated = full_content[:100] + "\n...\n" + full_content[-100:]
            if is_positional:
                mutable_args = list(telegram_args)
                mutable_args[content_index] = truncated
                telegram_args = tuple(mutable_args)
            else:
                telegram_kwargs[content_key] = truncated
        try:
            result = call_method()
        except telegram.error.BadRequest as error:
            if (kwargs.get("_live_aggregate") and row.operation in {"edit_message_text", "edit_message_caption"}
                    and "message is not modified" in str(error).lower()):
                from datetime import datetime, timezone
                from .queued_log import decode_aggregation
                context = decode_aggregation(row.log_context)
                key = context["key"]
                return TelegramMessage(message_id=telegram_kwargs["message_id"],
                                       date=datetime.now(timezone.utc),
                                       chat=telegram.Chat(key[1], "supergroup"),
                                       text=context["aggregate"]["confirmed_text"],
                                       message_thread_id=int(key[2]) if key[2] is not None else None)
            if (row.operation in EDIT_OPERATIONS and "message is not modified" in str(error).lower()
                    and self._outbound_queue.earlier_try_unconfirmed(row.id)):
                # Telegram applied the earlier try of this edit and only its answer was lost.
                if row.operation == "edit_message_caption":
                    # Its message log needs the media from Telegram's answer, so
                    # the row stays held for the operator.
                    raise InvalidTelegramResponseError(
                        "Telegram applied an earlier try of this caption edit; its answer was lost."
                    ) from error
                from datetime import datetime, timezone
                text, _ = self._queued_content_argument(telegram_args, telegram_kwargs, "text", 0)
                edit_chat_id = self._normalize_telegram_chat_id(
                    self._queued_chat_id_argument(row.operation, telegram_args, telegram_kwargs)
                )
                message_id = OutboundQueue.edited_message_id(row.operation, row.payload)
                if message_id is None:
                    raise InvalidTelegramResponseError(
                        "Telegram applied an earlier try of this edit; its message ID is unknown."
                    ) from error
                receipt = TelegramMessage(
                    message_id=message_id,
                    date=datetime.now(timezone.utc), chat=telegram.Chat(edit_chat_id, "supergroup"),
                    text=text, message_thread_id=row.thread_id)
                if content is None:
                    return receipt
                # A long edit still sends its full text as an attachment.
                full_args, full_kwargs = self._rewrite_queued_chat_id(
                    row.operation, full_args, full_kwargs, edit_chat_id
                )
                return self._queued_completion_result(row, full_args, full_kwargs, receipt, selection)
            replay = kwargs.get(HISTORY_REPLAY_KEY)
            # Only an explicit negative acknowledgment permits a second send.
            # A missing response or timeout must keep using delivery uncertainty.
            if (row.operation == 'copy_message' and isinstance(replay, dict)
                    and error.message.lower() in {
                'message to copy not found', "message can't be copied", 'message cannot be copied',
                'chat not found',
            }):
                fallback_operation = replay.get('fallback_operation')
                fallback_arguments = replay.get('fallback_kwargs')
                if fallback_operation in {
                    'send_photo', 'send_video', 'send_animation', 'send_document',
                    'send_audio', 'send_voice', 'send_sticker',
                } and isinstance(fallback_arguments, dict):
                    fallback_kwargs = dict(fallback_arguments)
                    for key in ('chat_id', 'message_thread_id', 'disable_notification'):
                        if key in telegram_kwargs:
                            fallback_kwargs[key] = telegram_kwargs[key]
                    argument = fallback_operation.removeprefix('send_')
                    file_id = fallback_kwargs[argument]
                    owner = replay.get('source_sender_bot_id', row.required_sender_bot_id)
                    with ExitStack() as acquisition:
                        try:
                            if 'source_sender_bot_id' not in replay and owner is None:
                                raise RequiredSenderUnavailableError('Saved media has no acquisition bot.')
                            upload = acquisition.enter_context(self._history_media_upload(file_id, owner))
                        except Exception as acquisition_error:
                            raise HistoryMediaAcquisitionError("Unable to acquire saved media.") from acquisition_error
                        self._outbound_queue.record_history_fallback(row.id, fallback_operation)
                        fallback_kwargs[argument] = upload
                        return self.execute_queued_call(
                            replace(row, operation=fallback_operation), (), fallback_kwargs, selection
                        )
            if STICKER_PICTURE_KEY in kwargs:
                return self._send_sticker_picture(
                    row, kwargs[STICKER_PICTURE_KEY],
                    self._queued_chat_id_argument(row.operation, telegram_args, telegram_kwargs),
                    selection, f"Telegram refused the sticker ({error})")
            if not error.message.lower().startswith("can't parse entities") or "parse_mode" not in telegram_kwargs:
                raise
            telegram_args, telegram_kwargs, _ = self._without_custom_emoji(
                row.operation, telegram_args, telegram_kwargs
            )
            telegram_kwargs = {key: value for key, value in telegram_kwargs.items() if key != "parse_mode"}
            self._rewind_queued_files(telegram_args, telegram_kwargs)
            result = call_method()
        if content is None:
            return result
        chat_id = self._queued_chat_id_argument(row.operation, telegram_args, telegram_kwargs)
        full_args, full_kwargs = self._rewrite_queued_chat_id(
            row.operation, full_args, full_kwargs, self._normalize_telegram_chat_id(chat_id)
        )
        return self._queued_completion_result(row, full_args, full_kwargs, result, selection)

    def _send_sticker_picture(self, row, picture: tuple, chat_id: object, selection: SenderSelection,
                              reason: str) -> object:
        """Send the picture that is queued with a sticker in place of the sticker."""
        self.logger.warning("Queue row %s (%s): %s; sending its picture instead.", row.id, row.slave_id, reason)
        operation, args, kwargs = picture
        # The chat may have migrated since the picture was queued.
        args, kwargs = self._rewrite_queued_chat_id(
            operation, args, kwargs, self._normalize_telegram_chat_id(chat_id))
        return self.execute_queued_call(replace(row, operation=operation), args, kwargs, selection)

    @staticmethod
    def _read_queued_picture(picture: tuple) -> bytes:
        media = picture[1][1]
        if isinstance(media, str):  # a file the local Bot API server reads
            path = OutboundQueue._local_media_path(media)
            assert path is not None
            return path.read_bytes()
        file = getattr(media, "input_file_content", media)
        try:
            return file.read()
        finally:
            file.seek(0)  # the picture may still be sent

    def _queued_message(self, row) -> ETMMsg:
        """The slave message that a row delivers on its own."""
        from .queued_log import decode_aggregation
        assert row.log_context is not None
        context = decode_aggregation(row.log_context)
        return self._decode_queued_log_context(context["legacy_context"] if context else row.log_context)[0]

    def low_send_in_flight(self, identity: tuple[str, str]) -> tuple[QueuedCall, str | None, ETMMsg] | None:
        """The low row that is sending the slave message ``(chat, message ID)`` now, its bot and the message."""
        with self._outbound_scheduler._lock:
            for row_id, source in self._outbound_queue.single_sources(low_only=True).items():
                submitted = self._outbound_scheduler.in_flight.get(row_id)
                if submitted and source == identity:
                    return submitted.row, submitted.selection.sender_bot_id, self._queued_message(submitted.row)
        return None

    def withdraw_queued_message(self, identity: tuple[str, str], *, low_only: bool = False) -> Optional['ETMMsg']:
        """Delete the queued send of the slave message ``(chat, message ID)``, unless it is sent already.

        Returns this message if its send was deleted.
        """
        withdrawn = None
        queue, scheduler = self._outbound_queue, self._outbound_scheduler
        with scheduler._lock:
            for row_id, source in queue.single_sources(low_only=low_only).items():
                if source != identity or row_id in scheduler.in_flight:
                    continue
                try:
                    row = queue.load_queued(row_id)
                    row = replace(row, predecessor_id=queue.cancel_logical_aggregation(row_id))
                except QueuePersistenceError:
                    continue  # Telegram has it; only its log is missing.
                queue.cleanup_payload_media(row.payload)
                self.reopen_aggregation(row)
                self.finish_discarded_delivery(row)
                withdrawn = self._queued_message(row)
            scheduler.wake_event.set()
        return withdrawn

    def _withdraw_row(self, row_id: int) -> None:
        """Delete a queued row, unless it is being sent or was sent already."""
        queue, scheduler = self._outbound_queue, self._outbound_scheduler
        with scheduler._lock:
            if row_id in scheduler.in_flight:
                return
            try:
                row = queue.load_queued(row_id)
                queue.cancel_logical_aggregation(row_id)
            except QueuePersistenceError:
                return
            queue.cleanup_payload_media(row.payload)

    @staticmethod
    def _encode_queued_log_context(context: QueuedDbLogContext) -> bytes:
        from .queued_log import encode

        try:
            # A recall after a restart needs the name for the header and the member cache.
            return encode(context.etm_msg, context.old_msg_id, names_author=True)
        except Exception as error:
            raise QueueEnqueueError("Unable to serialize queued database log context.") from error

    @staticmethod
    def _decode_queued_log_context(payload: object) -> tuple['ETMMsg', Optional['OldMsgID']]:
        from .queued_log import decode

        if not isinstance(payload, bytes) or not payload or payload[0] not in (1, 2):
            raise QueuePersistenceError("Queued database log context has an unknown version.")
        try:
            return decode(payload)
        except Exception as error:
            raise QueuePersistenceError("Queued database log context cannot be decoded.") from error

    @staticmethod
    def encode_queued_completion_receipt(
        result: object, selection: SenderSelection, *, file_bot_id: Optional[str] = None,
    ) -> bytes:
        try:
            value = ((result, selection.sender_bot_id) if file_bot_id is None else
                     (result, selection.sender_bot_id, file_bot_id))
            return b"\x01" + pickle.dumps(value, protocol=5)
        except Exception as error:
            raise QueuePersistenceError("Unable to serialize queued Telegram completion receipt.") from error

    @staticmethod
    def _decode_queued_completion_receipt(payload: object) -> tuple[TelegramMessage, Optional[str], Optional[str]]:
        if not isinstance(payload, bytes) or not payload or payload[0] != 1:
            raise QueuePersistenceError("Queued Telegram completion receipt has an unknown version.")
        try:
            value = pickle.loads(payload[1:])
        except Exception as error:
            raise QueuePersistenceError("Queued Telegram completion receipt cannot be decoded.") from error
        if not isinstance(value, tuple) or len(value) not in (2, 3) or not isinstance(value[1], (str, type(None))):
            raise QueuePersistenceError("Queued Telegram completion receipt has an invalid shape.")
        if len(value) == 3 and not isinstance(value[2], str):
            raise QueuePersistenceError("Queued Telegram completion receipt has an invalid file owner.")
        return cast(TelegramMessage, value[0]), value[1], value[2] if len(value) == 3 else None

    def _pop_queued_completion_callback(self, row_id: object) -> Optional[Callable[[], None]]:
        if not isinstance(row_id, int):
            return None
        with self._queued_db_log_context_lock:
            return self._queued_completion_callbacks.pop(row_id, None)

    def reconcile_queued_delivery(self, row) -> bool:
        """Write a persisted Telegram completion to MsgLog."""
        if row.completion_receipt is None:
            return False
        if row.log_context is None:
            return True
        try:
            from .queued_log import decode_aggregation
            context = decode_aggregation(row.log_context)
            if context is not None and context["kind"] != ContextKind.BOUNDARY:
                real_tg_msg, sender_bot_id, file_bot_id = self._decode_queued_completion_receipt(row.completion_receipt)
                return self.live_aggregation.reconcile(row, real_tg_msg, sender_bot_id, file_bot_id)
            legacy_context = context["legacy_context"] if context else row.log_context
            if legacy_context is None:
                return True
            etm_msg, old_msg_id = self._decode_queued_log_context(legacy_context)
            real_tg_msg, sender_bot_id, file_bot_id = self._decode_queued_completion_receipt(
                row.completion_receipt
            )
            etm_msg.type_telegram = get_msg_type(real_tg_msg)
            etm_msg.put_telegram_file(real_tg_msg)
            etm_msg.sender_bot_id = sender_bot_id
            etm_msg.file_bot_id = file_bot_id
            self.channel.db.add_or_update_message_log(
                etm_msg,
                real_tg_msg,
                old_msg_id,
                sender_bot_id=sender_bot_id,
            )
        except IllegalAggregationTransitionError:
            # The scheduler reports it once per row and keeps retrying.
            raise
        except Exception as error:
            self.logger.warning(
                "MsgLog reconciliation failed for durable queue row %s: %s", row.id, error
            )
            return False
        self._run_database_update_callback(self._pop_queued_completion_callback(row.id))
        return True

    def confirm_queued_delivery(
        self, row_id: int, message: TelegramMessage, *, file_bot_id: Optional[str] = None,
    ) -> bool:
        """Resolve a held send using an admin-selected, actual Telegram reply message.

        Never sends the original payload. Receipt persistence precedes MsgLog,
        so a failed database write can be retried without another Telegram send.
        file_bot_id identifies the observer of a nested reply; direct send
        responses omit it and inherit the recorded author.
        """
        with self._outbound_scheduler._lock:
            if row_id in self._outbound_scheduler.in_flight:
                raise ValueError("This send attempt is still running; it cannot be confirmed concurrently.")
            queue = self._outbound_queue
            with queue._lock:
                metadata = queue.connection.execute(
                    "SELECT telegram_chat_id, delivery_state, delivery_hold, attempt_sender_bot_id, "
                    "log_context IS NOT NULL FROM outbound_queue WHERE id=?", (row_id,),
                ).fetchone()
            if metadata is None:
                raise ValueError("Queue row does not exist; no data was changed.")
            chat_id, state, hold, sender_id, has_log = metadata
            if next_state(classify(state, hold), Event.OPERATOR_CONFIRM) is None:
                raise ValueError("Only a held, unconfirmed send can be confirmed.")
            expected_sender = sender_id or str(self.me.id if self.me is not None else "")
            if hold == OPERATOR_HOLD and message.from_user is not None:
                # Old versions did not record the attempt's bot. An explicit offline
                # operator hold can be resolved only with a currently configured bot.
                actual_sender = str(message.from_user.id)
                if actual_sender == str(self.me.id if self.me is not None else ""):
                    sender_id, expected_sender = None, actual_sender
                elif self.bot_pool and self.bot_pool.get_bot_by_id(actual_sender) is not None:
                    sender_id, expected_sender = actual_sender, actual_sender
            if (message.chat_id != chat_id or message.from_user is None
                    or not message.from_user.is_bot or str(message.from_user.id) != expected_sender
                    or message.forward_origin is not None):
                raise ValueError("Reply to the original message from the recorded bot in the original chat, not a forward.")
            selection = SenderSelection(sender=None, sender_bot_id=sender_id)
            row = queue.load_queued(row_id)
            args, kwargs = queue.decode_payload_raw(row.payload)
            replay = kwargs.get(HISTORY_REPLAY_KEY)
            if row.operation == "copy_message" and isinstance(replay, dict) and replay.get("attempted_fallback"):
                fallback_kwargs = dict(replay["fallback_kwargs"])
                for key in ("chat_id", "message_thread_id", "disable_notification"):
                    if key in kwargs:
                        fallback_kwargs[key] = kwargs[key]
                row = replace(row, operation=replay["attempted_fallback"])
                args, kwargs = (), fallback_kwargs
            if row.operation == "send_document" and message.document is None:
                raise ValueError("This queue row requires the original document message.")
            completion = self._queued_completion_result(row, args, kwargs, message, selection)
            receipt = self.encode_queued_completion_receipt(message, selection, file_bot_id=file_bot_id)
            try:
                if isinstance(completion, QueuedDeliveryResult):
                    queue.record_telegram_completion(
                        row_id, receipt, supplement=completion.supplement,
                        operation_resolver=self._queue_operation, operator_confirmed=True,
                    )
                else:
                    queue.record_telegram_completion(row_id, receipt, operator_confirmed=True)
            except IllegalAggregationTransitionError:
                raise ValueError(
                    "This batch was never sent to Telegram as one message, so no reply can confirm it. "
                    "It stays held and no data was changed."
                ) from None
            if has_log:
                completed = row_id in self._outbound_scheduler.reconcile_sent_pending(row_id)
            else:
                # An explicit success receipt resolves control messages without MsgLog context.
                completed_row = next(queue.iter_sent_pending(row_id=row_id))
                queue.delete(row_id)
                queue.record_removal(completed_row, "submitted")
                completed = True
            self._outbound_scheduler.wake_event.set()
            return completed

    def record_queued_success(
        self, row, result: object, selection: SenderSelection
    ) -> QueuedCompletionDecision:
        if selection.sender_bot_id is not None and self.bot_pool and row.slave_id and row.priority >= 0:
            self.bot_pool.record_successful_auxiliary_send(row.slave_id, selection.sender_bot_id)
        if isinstance(result, TelegramMessage) and result.chat.is_forum:
            self.channel.chat_binding.warn_forum_limit(result.chat.id, result.message_id)
        return QueuedCompletionDecision(QueuedCompletionKind.SUCCESS)

    def record_queued_failure(
        self, row, error: BaseException, selection: SenderSelection
    ) -> QueuedCompletionDecision:
        if row.priority <= 0 and isinstance(error, QueuedChatMigrationRetry):
            return QueuedCompletionDecision(
                QueuedCompletionKind.RETRY_EVENTUAL,
                time.monotonic() + error.retry_delay,
                "migration",
            )

        if isinstance(error, telegram.error.BadRequest) and self._refusal_may_pass(row, error.message):
            retries = self._outbound_queue.refused_picture_retries
            delay = self.REFUSED_PICTURE_WAITS[retries.get(row.id, 0)]
            retries[row.id] = retries.get(row.id, 0) + 1
            self._outbound_queue.rich_media_refusals.pop(row.id, None)
            self.logger.warning("Queued row %s (%s): Telegram refused a picture (%s); trying it again in %.0f s.",
                                row.id, row.operation, error.message, delay)
            return QueuedCompletionDecision(
                QueuedCompletionKind.RETRY_EVENTUAL, time.monotonic() + delay, REFUSED_PICTURE_RETRY)

        if isinstance(error, HistoryMediaAcquisitionError):
            cause = error.__cause__
            if isinstance(cause, (telegram.error.BadRequest, telegram.error.Forbidden, telegram.error.InvalidToken,
                                  RequiredSenderUnavailableError)):
                return QueuedCompletionDecision(QueuedCompletionKind.TERMINAL_FAILURE)
            retry_at = (time.monotonic() + self._retry_after_seconds(cause)
                        if isinstance(cause, telegram.error.RetryAfter) else None)
            return QueuedCompletionDecision(
                QueuedCompletionKind.RETRY_EVENTUAL, retry_at, "acquisition"
            )

        operation = getattr(row, "operation", None)
        ambiguous_network = (
            isinstance(error, telegram.error.NetworkError)
            and not isinstance(error, telegram.error.BadRequest)
            and not transport_definitely_not_sent(error)
        )
        from .queued_log import decode_aggregation
        context = decode_aggregation(row.log_context) if operation in EDIT_OPERATIONS and row.log_context else None
        # An edit that appends new messages to a combined message is their only
        # copy: it is held like a send. So is an edit with files in its text, after its second try.
        if operation in EDIT_OPERATIONS and ambiguous_network and not (context and context.get("members")) and not (
                self._outbound_queue.carries_rich_media(row.payload)
                and self._outbound_queue.earlier_try_unconfirmed(row.id)):
            # Repeating an edit over the same text is harmless; holding it would
            # leave an old edit that can never be replayed safely over newer text.
            return QueuedCompletionDecision(
                QueuedCompletionKind.RETRY_EVENTUAL,
                time.monotonic() + self.TRANSPORT_RETRY_SECONDS,
                UNCONFIRMED_EDIT_RETRY,
            )
        # A send whose answer was lost most often never reached the chat: it is
        # sent once more, and its sender rests in that chat so another sender can
        # take it (a hang stays with its sender). Only a second loss holds it.
        if (operation in MESSAGE_CREATING_OPERATIONS and ambiguous_network and row.priority <= 0
                and not self._outbound_queue.earlier_try_unconfirmed(row.id)):
            if row.priority < 0:
                # Nothing may wait for a low row: only the row itself rests, its sender goes on in the chat.
                return QueuedCompletionDecision(
                    QueuedCompletionKind.RETRY_EVENTUAL,
                    time.monotonic() + self.UNCONFIRMED_SEND_COOLDOWN_SECONDS,
                    UNCONFIRMED_SEND_RETRY,
                )
            key = (selection.sender_bot_id, getattr(error, "_etm_telegram_chat_id", row.telegram_chat_id))
            with self._get_bot_chat_state_lock():
                self._bot_chat_disabled_until[key] = max(
                    self._bot_chat_disabled_until.get(key, 0.0),
                    time.monotonic() + self.UNCONFIRMED_SEND_COOLDOWN_SECONDS,
                )
            return QueuedCompletionDecision(
                QueuedCompletionKind.RETRY_EVENTUAL,
                time.monotonic() + self.TRANSPORT_RETRY_SECONDS,
                UNCONFIRMED_SEND_RETRY,
            )
        # No response is not a negative acknowledgment. Retain the log and media;
        # a send that already had its one more try is not sent again by the bot.
        if isinstance(error, InvalidTelegramResponseError) or operation in RETAINED_OPERATIONS and (
            ambiguous_network or not isinstance(error, telegram.error.TelegramError)
            or (type(error) is telegram.error.TelegramError and isinstance(error.__cause__, ValueError))
        ):
            self.logger.error(
                "Telegram delivery unconfirmed for queue row %s (%s, sender=%s, error=%s/%s, telegram=%r). "
                "Row, media and MsgLog context retained; automatic resend disabled. "
                "Confirm an existing Telegram message before resolving this row.",
                row.id, operation, selection.sender_bot_id or "main",
                type(error).__name__, type(error.__cause__).__name__ if error.__cause__ else "none",
                telegram_error_text(error),
            )
            return QueuedCompletionDecision(QueuedCompletionKind.DELIVERY_UNCERTAIN)

        telegram_chat_id = getattr(error, "_etm_telegram_chat_id", row.telegram_chat_id)
        key = (selection.sender_bot_id, telegram_chat_id)
        if selection.sender_bot_id is not None and row.slave_id:
            with self._get_bot_chat_state_lock():
                affinities = getattr(self, "_membership_failure_affinities", None)
                if affinities is None:
                    affinities = self._membership_failure_affinities = {}
                affinities.setdefault(key, set()).add(row.slave_id)

        if row.priority <= 0 and isinstance(error, telegram.error.RetryAfter):
            retry_after = self._retry_after_seconds(error)
            retry_at = time.monotonic() + retry_after
            self._record_flood_wait(row, selection, telegram_chat_id, retry_at)
            self._report_retry_after(row, operation, error, retry_after)
            return QueuedCompletionDecision(QueuedCompletionKind.RETRY_EVENTUAL, retry_at)

        if (
            row.priority <= 0
            and isinstance(error, telegram.error.NetworkError)
            and not isinstance(error, telegram.error.BadRequest)
        ):
            return QueuedCompletionDecision(
                QueuedCompletionKind.RETRY_EVENTUAL,
                time.monotonic() + self.TRANSPORT_RETRY_SECONDS,
            )

        cooldown_seconds = self._rate_limit_retry_after_seconds(cast(Exception, error))
        cause_name = type(error.__cause__).__name__ if error.__cause__ else "none"
        if cooldown_seconds is not None:
            self._record_flood_wait(row, selection, telegram_chat_id, time.monotonic() + cooldown_seconds)
            # Dropping a retained row and cooling the whole sender/chat down must
            # never be silent: this is the only place those decisions are made.
            self.logger.warning(
                "Queued row %s (%s) discarded after a rate-limit verdict: error=%s/%s (%s), "
                "cooldown=%.0fs. The row was not retried.",
                getattr(row, "id", None), operation, type(error).__name__, cause_name,
                str(error)[:200], cooldown_seconds,
            )
        else:
            self.logger.warning(
                "Queued row %s (%s) discarded: error=%s/%s (%s).",
                getattr(row, "id", None), operation, type(error).__name__, cause_name,
                str(error)[:200],
            )
        self.live_aggregation.removal_failed(row, selection.sender_bot_id)
        self._run_database_update_callback(
            self._pop_queued_completion_callback(getattr(row, "id", None))
        )
        return QueuedCompletionDecision(QueuedCompletionKind.TERMINAL_FAILURE)

    def reopen_aggregation(self, row) -> None:
        self.live_aggregation.reopen(row)

    def finish_discarded_delivery(self, row) -> None:
        """Finish the source delivery of a row that was discarded or held instead of sent."""
        self._run_database_update_callback(self._pop_queued_completion_callback(row.id))

    def record_queued_retry_after(
        self, row, error: telegram.error.RetryAfter, selection: SenderSelection
    ) -> None:
        """Record a sender/chat cooldown without completing the queued database update."""
        self._record_flood_wait(row, selection, row.telegram_chat_id,
                                time.monotonic() + self._retry_after_seconds(error))

    def remove_confirmed_non_member_affinity_for_sender_chat(
        self, sender_bot_id: str, telegram_chat_id: int
    ) -> None:
        with self._get_bot_chat_state_lock():
            affinities = getattr(self, "_membership_failure_affinities", {})
            slave_ids = affinities.pop((sender_bot_id, telegram_chat_id), set())
        if self.bot_pool:
            for slave_id in slave_ids:
                self.bot_pool.remove_failed_membership_affinity(slave_id, sender_bot_id)

    def _queued_send_worker(self):
        self.logger.debug("Outbound queue worker started")
        try:
            while not self._send_worker_stop.is_set() and not self._outbound_scheduler.stopping:
                # Clear before examining work: enqueues/completions during the
                # sweep must stay signalled, not be lost after wait returns.
                self._outbound_scheduler.wake_event.clear()
                self._outbound_scheduler.harvest_completed()
                self._outbound_scheduler.dispatch_once()
                deadline = self._outbound_scheduler.next_deadline
                # Bounded when idle, so a database session that died meanwhile is found by the next pass.
                timeout = self._outbound_scheduler.STALL_RESCAN_SECONDS if deadline is None else max(0.01, deadline - time.monotonic())
                self._outbound_scheduler.wake_event.wait(timeout=timeout)
        except Exception as error:
            self._outbound_scheduler._stop_for_persistence_error(error)
            raise
        finally:
            if self._outbound_scheduler.failure is not None:
                self.logger.error("Outbound recovery stopped; durable rows retained: %s", self._outbound_scheduler.failure)
            try:
                self._outbound_scheduler.stop_and_drain(self.SHUTDOWN_DRAIN_TIMEOUT)
            except Exception as error:  # noqa: BLE001 - any failure of the drain must still close the queue and stop the bot
                self._outbound_scheduler._stop_for_persistence_error(error)
            self._finalize_outbound_resources()
            self.logger.debug("Outbound queue worker stopped")
            if self._outbound_scheduler.failure is not None and not self._stopping.is_set():
                # Without its queue the bot can only drop what arrives; a normal stop lets
                # the service manager start it again with the queue reopened.
                self.logger.critical("Outbound queue stopped for good; stopping the bot so it can be started again.")
                os.kill(os.getpid(), signal.SIGTERM)

    RETRY_AFTER_LOG_INTERVAL = 60.0

    def _report_retry_after(self, row, operation, error: BaseException, retry_after: float) -> None:
        """A silent retry hides why a lane looks idle, so name the verdict once a minute."""
        cause = type(error.__cause__).__name__ if error.__cause__ else "none"
        key = (str(operation), type(error).__name__, cause)
        now = time.monotonic()
        with self._get_bot_chat_state_lock():
            reported = self._retry_after_report_at
            previous = reported.get(key)
            if previous is not None and now - previous < self.RETRY_AFTER_LOG_INTERVAL:
                return
            reported[key] = now
        self.logger.warning(
            "Telegram asked queue row %s (%s) to wait %.0fs before the next attempt "
            "(error=%s/%s, chat=%s). The row stays queued; this is why a lane can look idle.",
            getattr(row, "id", None), operation, retry_after, type(error).__name__, cause,
            getattr(row, "telegram_chat_id", None),
        )

    @staticmethod
    def _retry_after_seconds(error: telegram.error.RetryAfter) -> float:
        retry_after_value = error.retry_after
        if isinstance(retry_after_value, timedelta):
            return retry_after_value.total_seconds()
        return float(retry_after_value)

    @classmethod
    def _rate_limit_retry_after_seconds(cls, error: Exception) -> Optional[float]:
        if isinstance(error, telegram.error.RetryAfter):
            return cls._retry_after_seconds(error)
        response = getattr(getattr(error, "__cause__", None), "response", None)
        if getattr(response, "status_code", None) == 429:
            return cls.TELEGRAM_RATE_LIMIT_FALLBACK_SECONDS
        for error_text in (getattr(error, "message", None), str(error)):
            if not error_text:
                continue
            retry_after_match = re.search(
                r"(?:retry after|retry_after|retry in)\s+(\d+(?:\.\d+)?)",
                error_text,
                re.IGNORECASE,
            )
            if retry_after_match:
                return float(retry_after_match.group(1))
            if re.search(r"Too Many Requests|\b429\b|Flood", error_text, re.IGNORECASE):
                return cls.TELEGRAM_RATE_LIMIT_FALLBACK_SECONDS
        return None

    def _run_database_update_callback(self, on_complete: Optional[Callable[[], None]]):
        if on_complete is None:
            return
        try:
            on_complete()
        except Exception as e:
            self.logger.warning("Database update completion callback failed: %s", e)

    def _write_database_update(
        self,
        etm_msg,
        old_msg_id,
        real_tg_msg: TelegramMessage,
        *,
        sender_bot_id: Optional[str] = None,
        on_complete: Optional[Callable[[], None]] = None,
    ):
        """Write a sent Telegram message to the database once."""
        try:
            etm_msg.type_telegram = get_msg_type(real_tg_msg)
            etm_msg.put_telegram_file(real_tg_msg)
            etm_msg.sender_bot_id = sender_bot_id
            etm_msg.file_bot_id = None
            self.channel.db.add_or_update_message_log(
                etm_msg,
                real_tg_msg,
                old_msg_id,
                sender_bot_id=sender_bot_id,
            )
        except Exception as e:
            self.logger.warning(
                "DB write failed for tg_msg %s, dropping mapping: %s",
                getattr(real_tg_msg, 'message_id', '?'),
                e,
            )
        finally:
            self._run_database_update_callback(on_complete)

    def write_db_mapping(
        self,
        etm_msg,
        real_tg_msg: TelegramMessage,
        old_msg_id=None,
        *,
        sender_bot_id: Optional[str] = None,
        on_complete: Optional[Callable[[], None]] = None,
    ):
        """Write database mapping after a blocking send has succeeded."""
        self._write_database_update(
            etm_msg,
            old_msg_id,
            real_tg_msg,
            sender_bot_id=sender_bot_id,
            on_complete=on_complete,
        )

    def stop_queued_worker(self):
        """Set the queue stop boundary, then wait for its bounded drain."""
        self.logger.debug("Stopping outbound queue worker...")
        if hasattr(self, '_outbound_scheduler'):
            self._outbound_scheduler.stop_and_drain(self.SHUTDOWN_DRAIN_TIMEOUT)
        if hasattr(self, '_send_worker_stop'):
            self._send_worker_stop.set()
        if hasattr(self, '_outbound_scheduler'):
            self._outbound_scheduler.wake_event.set()

        worker_thread = getattr(self, '_send_worker_thread', None)
        if worker_thread is not None and worker_thread.is_alive():
            self.logger.debug("Waiting for durable outbound worker to stop...")
            worker_thread.join(
                timeout=self.SHUTDOWN_DRAIN_TIMEOUT + self.SHUTDOWN_JOIN_GRACE
            )

            if worker_thread.is_alive():
                self.logger.warning("Durable outbound worker did not stop within timeout")
                return
        self._finalize_outbound_resources()
        self.logger.debug("Durable outbound worker stopped")

    def _finalize_outbound_resources(self) -> None:
        """Close caller-owned scheduler resources after the worker has exited."""
        with self._outbound_finalization_lock:
            if self._outbound_resources_finalized:
                return
            self._outbound_resources_finalized = True
            try:
                self._send_executor.shutdown(wait=False)
            finally:
                self._outbound_queue.close()

    def send_main_notification(self, chat_id: int, text: str) -> None:
        """Enqueue a fire-and-forget notification from the main bot."""
        self._enqueue_requests([QueueRequest("send_message", (chat_id, text), {
            "_send_mode": "eventual", "_required_sender_bot_id": "__main__",
        })])

    @Decorators.retry_on_chat_migration
    def send_message(self, *args, prefix: str = '', suffix: str = '', **kwargs):
        """
        Send text message.

        Takes exactly same parameters as telegram.bot.send_message,
        plus the following.

        Args:
            prefix (str, optional): Prefix of the message. Default: ""
            suffix (str, optional): Suffix of the message. Default: ""

        Returns:
            telegram.Message
        """
        return self._route_affixed_queued_operation(
            "send_message", args, kwargs, eventual_capable=True,
            content_key="text", content_index=1, prefix=prefix, suffix=suffix,
        )

    @Decorators.retry_on_chat_migration
    def edit_message_text(self, *args, prefix='', suffix='', **kwargs):
        """
        Edit text message.
        Takes exactly same parameters as telegram.bot.edit_message_text,
        plus the following.

        Args:
            prefix (str, optional): Prefix of the message. Default: ""
            suffix (str, optional): Suffix of the message. Default: ""

        Returns:
            telegram.Message
        """
        return self._route_affixed_queued_operation(
            "edit_message_text", args, kwargs, eventual_capable=False,
            content_key="text", content_index=0, prefix=prefix, suffix=suffix,
        )

    @Decorators.retry_on_chat_migration
    def send_audio(self, *args, **kwargs):
        """
        Send an audio file.

        Takes exactly same parameters as telegram.bot.send_audio,
        plus the following.

        Fallback to document when failed to send.

        Args:
            prefix (str, optional): Prefix of the caption. Default: ""
            suffix (str, optional): Suffix of the caption. Default: ""

        Returns:
            telegram.Message
        """
        return self._route_affixed_queued_operation(
            "send_audio", args, kwargs, eventual_capable=True, content_key="caption", content_index=2
        )

    @Decorators.retry_on_chat_migration
    def send_voice(self, *args, **kwargs):
        """
        Send an voice message.

        Takes exactly same parameters as telegram.bot.send_voice,
        plus the following.

        Fallback to document when failed to send.

        Args:
            prefix (str, optional): Prefix of the caption. Default: ""
            suffix (str, optional): Suffix of the caption. Default: ""

        Returns:
            telegram.Message
        """
        return self._route_affixed_queued_operation(
            "send_voice", args, kwargs, eventual_capable=True, content_key="caption", content_index=2
        )

    @Decorators.retry_on_chat_migration
    def send_video(self, *args, **kwargs):
        """
        Send an voice message.

        Takes exactly same parameters as telegram.bot.send_voice,
        plus the following.

        Fallback to document when failed to send.

        Args:
            prefix (str, optional): Prefix of the caption. Default: ""
            suffix (str, optional): Suffix of the caption. Default: ""

        Returns:
            telegram.Message
        """
        return self._route_affixed_queued_operation(
            "send_video", args, kwargs, eventual_capable=True, content_key="caption", content_index=2
        )

    @Decorators.retry_on_chat_migration
    def send_document(self, *args, **kwargs):
        """
        Send a document.

        Takes exactly same parameters as telegram.bot.send_document,
        plus the following.

        Args:
            prefix (str, optional): Prefix of the caption. Default: ""
            suffix (str, optional): Suffix of the caption. Default: ""

        Returns:
            telegram.Message
        """
        return self._route_affixed_queued_operation(
            "send_document", args, kwargs, eventual_capable=True, content_key="caption", content_index=2
        )

    @Decorators.retry_on_chat_migration
    def send_animation(self, *args, **kwargs):
        """
        Send a document.

        Takes exactly same parameters as telegram.bot.send_document,
        plus the following.

        Args:
            prefix (str, optional): Prefix of the caption. Default: ""
            suffix (str, optional): Suffix of the caption. Default: ""

        Returns:
            telegram.Message
        """
        return self._route_affixed_queued_operation(
            "send_animation", args, kwargs, eventual_capable=True, content_key="caption", content_index=2
        )

    @Decorators.retry_on_chat_migration
    def send_photo(self, *args, **kwargs):
        """
        Send a document.

        Takes exactly same parameters as telegram.bot.send_document,
        plus the following.

        Args:
            prefix (str, optional): Prefix of the caption. Default: ""
            suffix (str, optional): Suffix of the caption. Default: ""

        Returns:
            telegram.Message
        """
        return self._route_affixed_queued_operation(
            "send_photo", args, kwargs, eventual_capable=True, content_key="caption", content_index=2
        )

    @Decorators.retry_on_chat_migration
    def send_media_group(self, *args, **kwargs):
        return self._route_queued_operation("send_media_group", args, kwargs, eventual_capable=True)

    @Decorators.retry_on_chat_migration
    def send_chat_action(self, *args, **kwargs):
        queued_kwargs = dict(kwargs)
        message_thread_id = queued_kwargs.pop('message_thread_id', None)
        if message_thread_id is not None:
            api_kwargs = dict(cast(Mapping[str, object], queued_kwargs.get('api_kwargs', {})))
            api_kwargs['message_thread_id'] = message_thread_id
            queued_kwargs['api_kwargs'] = api_kwargs

        chat_id = self._normalize_telegram_chat_id(
            self._queued_chat_id_argument("send_chat_action", args, queued_kwargs)
        )
        key = (None, chat_id)
        now = time.monotonic()
        with self._get_bot_chat_state_lock():
            if self._bot_chat_disabled_until.get(key, 0.0) > now:
                return False
        outbound_queue = getattr(self, "_outbound_queue", None)
        if outbound_queue is not None and outbound_queue.has_queued_calls():
            return False
        if not self._rate_limiter.try_acquire(chat_id):
            return False
        try:
            return self._call_direct_operation("send_chat_action", args, queued_kwargs)
        except telegram.error.RetryAfter as error:
            retry_at = time.monotonic() + self._retry_after_seconds(error)
            with self._get_bot_chat_state_lock():
                self._bot_chat_disabled_until[key] = max(
                    self._bot_chat_disabled_until.get(key, 0.0), retry_at
                )
            return False

    @Decorators.retry_on_chat_migration
    def edit_message_reply_markup(self, *args, **kwargs):
        if (args and args[0] is None) or (not args and kwargs.get("chat_id") is None):
            return self._call_direct_operation("edit_message_reply_markup", args, kwargs)
        if kwargs.get("_sender_bot_id"):
            # Only the bot that sent a message can edit it.
            return self._route_queued_operation("edit_message_reply_markup", args, kwargs, eventual_capable=False)
        return self._enqueue_main_chat_mutation("edit_message_reply_markup", args, kwargs)

    @Decorators.retry_on_chat_migration
    def send_location(self, *args, **kwargs):
        return self._enqueue_main_chat_mutation("send_location", args, kwargs)

    @Decorators.retry_on_chat_migration
    def send_venue(self, *args, **kwargs):
        return self._enqueue_main_chat_mutation("send_venue", args, kwargs)

    @Decorators.retry_on_chat_migration
    def send_sticker(self, *args, **kwargs):
        return self._route_queued_operation("send_sticker", args, kwargs, eventual_capable=True)

    @Decorators.retry_on_chat_migration
    def forward_message(self, *args, **kwargs):
        return self._route_queued_operation("forward_message", args, kwargs, eventual_capable=True)

    @Decorators.retry_on_chat_migration
    def copy_message(self, *args, **kwargs):
        return self._route_queued_operation("copy_message", args, kwargs, eventual_capable=True)

    def get_me(self, *args, **kwargs):
        return self._call_direct_operation("get_me", args, kwargs)

    def session_expired(self, update: Update, context: CallbackContext):
        assert isinstance(update, Update)
        assert update.effective_message
        assert update.effective_chat
        if update.callback_query:
            self.answer_callback_query(update.callback_query.id)
        self.edit_message_text(text=self._("Session expired. Please try again. (SE01)"),
                               chat_id=update.effective_chat.id,
                               message_id=update.effective_message.message_id)

    @Decorators.retry_on_chat_migration
    def edit_message_caption(self, *args, **kwargs):
        return self._route_affixed_queued_operation(
            "edit_message_caption", args, kwargs, eventual_capable=False, content_key="caption", content_index=3
        )

    @Decorators.retry_on_chat_migration
    def edit_message_media(self, *args, **kwargs):
        return self._route_queued_operation("edit_message_media", args, kwargs, eventual_capable=False)

    def reply_error(self, update, errmsg):
        """
        A wrap that quote-reply a message with error details.

        Returns:
            telegram.Message: Message sent
        """
        return self.send_message(update.effective_chat.id, errmsg,
                                 reply_to_message_id=update.effective_message.message_id)

    def get_file(self, file_id: str, *, sender_bot_id: Optional[str] = None,
                 file_size: Optional[int] = None) -> File:
        """Resolve a saved file ID with its owner, independently of send routing."""
        bot: telegram.Bot | SyncBotProtocol
        if sender_bot_id is None or self._is_main_sender_id(str(sender_bot_id)):
            bot = self._bot
        else:
            auxiliary = self.bot_pool.get_bot_by_id(sender_bot_id) if self.bot_pool else None
            if auxiliary is None or auxiliary.disabled:
                raise RequiredSenderUnavailableError('Saved media acquisition bot is unavailable.')
            # Membership in the destination is irrelevant to getFile. Never fall
            # back to the main bot with somebody else's opaque file ID.
            bot = auxiliary.bot
        if self._transfer_min_mbps is not None and file_size:
            base = self._request_kwargs.get('read_timeout')
            if base is None or isinstance(base, (int, float)):
                return cast(File, bot.get_file(
                    file_id, read_timeout=self.file_transfer_timeout(base, file_size)))
        return cast(File, bot.get_file(file_id))

    @contextmanager
    def _history_media_upload(self, file_id: str, owner: Optional[str]) -> Iterator[object]:
        """Fetch with the owner; give bytes/path to the ordinary selected sender."""
        file_meta = self.get_file(file_id, sender_bot_id=owner)
        path = file_meta.file_path
        if not path:
            raise ValueError('Telegram returned no path for saved media.')
        if not urlparse(path).scheme:
            local = Path(path)
            if getattr(self, '_local_mode', False):
                yield local.resolve().as_uri()
            else:
                with local.open('rb') as stream:
                    yield telegram.InputFile(stream, filename=local.name, read_file_handle=False)
            return
        # Keep owner-token URLs out of the outbound payload and other bots'
        # requests. Stream to disk instead of buffering the complete attachment.
        with tempfile.TemporaryFile() as stream:
            try:
                with httpx.stream(
                    'GET', path, timeout=httpx.Timeout(120, read=self.file_transfer_timeout(
                        120, file_meta.file_size)), follow_redirects=True,
                ) as response:
                    response.raise_for_status()
                    for chunk in response.iter_bytes(chunk_size=1024 * 1024):
                        stream.write(chunk)
            except httpx.HTTPError:
                raise ValueError('Unable to download saved Telegram media.') from None
            stream.seek(0)
            yield telegram.InputFile(
                stream, filename=Path(urlparse(path).path).name, read_file_handle=False,
            )

    def delete_message(self, chat_id, message_id, _sender_bot_id=None):
        required_sender = str(_sender_bot_id) if _sender_bot_id else "__main__"
        return self._enqueue_blocking_api_operation(
            target_chat_id=int(chat_id),
            operation="delete_message",
            args=(chat_id, message_id),
            kwargs={},
            required_sender_bot_id=required_sender,
        )

    @Decorators.retry_on_chat_migration
    def answer_callback_query(self, *args, prefix="", suffix="", text=None,
                              message_id=None, **kwargs):
        kwargs.pop('chat_id', None)
        if text is None:
            return self._bot.answer_callback_query(
                *args, **kwargs
            )
        prefix = (prefix and (prefix + "\n")) or prefix
        suffix = (suffix and ("\n" + suffix)) or suffix

        if len(prefix + text + suffix) >= MAX_CALLBACK_QUERY_ANSWER_LENGTH:
            full_message = prefix + text + suffix
            keep_size = MAX_CALLBACK_QUERY_ANSWER_LENGTH // 3
            truncated = full_message[:keep_size] + "..." + full_message[-keep_size:]
            return self._bot.answer_callback_query(*args, text=truncated, **kwargs)
        self.logger.debug(f"answer_callback_query({args}, {kwargs})")
        return self._bot.answer_callback_query(
            *args, text=prefix + text + suffix, **kwargs
        )

    @Decorators.retry_on_chat_migration
    def get_chat_info(self, *args, **kwargs):
        return self._bot.get_chat(*args, **kwargs)

    def create_forum_topic(self, *args, **kwargs) -> ForumTopic:
        return cast(ForumTopic, self._enqueue_main_chat_mutation("create_forum_topic", args, kwargs))

    def edit_forum_topic(self, *args, **kwargs):
        return self._enqueue_main_chat_mutation("edit_forum_topic", args, kwargs)

    def reopen_forum_topic(self, *args, **kwargs) -> bool:
        return cast(bool, self._enqueue_main_chat_mutation("reopen_forum_topic", args, kwargs))

    def set_chat_title(self, *args, **kwargs):
        return self._enqueue_main_chat_mutation("set_chat_title", args, kwargs)

    def set_chat_photo(self, *args, **kwargs):
        return self._enqueue_main_chat_mutation("set_chat_photo", args, kwargs)

    def pin_chat_message(self, *args, **kwargs):
        return self._enqueue_main_chat_mutation("pin_chat_message", args, kwargs)

    def set_chat_description(self, *args, **kwargs):
        return self._enqueue_main_chat_mutation("set_chat_description", args, kwargs)

    def polling(self, drop_pending_updates: bool = False, timeout: int | timedelta = 10):
        """
        Poll message from Telegram Bot API.
        This method is blocking and is expected to run inside EFB's master poll thread.

        Args:
            drop_pending_updates: Whether to clean any pending updates on
                Telegram servers before actually starting to poll.
                Default is False.
            timeout: Long-poll timeout for ``getUpdates``.
        """
        if self.webhook:
            start_webhook = self.channel.config['webhook']['start_webhook']
            self.application.run_webhook(
                **start_webhook,
                drop_pending_updates=drop_pending_updates,
                close_loop=True,
                stop_signals=None,
            )
        else:
            try:
                asyncio.run(
                    TelegramBotManager._run_application_lifecycle(
                        self,
                        drop_pending_updates=drop_pending_updates,
                        timeout=timeout,
                    )
                )
            except BaseException:
                self.logger.exception("Polling thread crashed")
                raise
            finally:
                self._manual_polling_stop_event = None
                shutdown_done = getattr(self, "_shutdown_complete_event", None)
                if shutdown_done is not None and not shutdown_done.is_set():
                    shutdown_done.set()

    def stop_updates(self) -> None:
        """Take no more updates from Telegram, and let the handlers finish those already taken, for 30 s at most."""
        updater = self.application.updater
        if updater is None or not updater.running:
            return
        queue = self.application.update_queue

        async def finish_updates() -> None:
            await updater.stop()
            try:
                await asyncio.wait_for(queue.join(), timeout=30)
            except asyncio.TimeoutError:
                left = []
                while not queue.empty():
                    left.append(message_id_to_str(update=cast(Update, queue.get_nowait())))
                    queue.task_done()
                self.logger.warning("A command held up the stop; these messages from Telegram were not handled: %s",
                                    ", ".join(left))

        try:
            self._runtime.call(finish_updates(), timeout=60)
        except Exception as exc:
            self.logger.warning("Updates from Telegram did not stop cleanly: %r", exc)

    def graceful_stop(self):
        """Gracefully stop the bot"""
        graceful_stop_lock = getattr(self, '_graceful_stop_lock', None)
        if graceful_stop_lock is None:
            graceful_stop_lock = self._graceful_stop_lock = threading.Lock()

        with graceful_stop_lock:
            if getattr(self, '_graceful_stop_complete', False):
                return
            TelegramBotManager._graceful_stop(self)
            self._graceful_stop_complete = True

    def _graceful_stop(self) -> None:
        if not hasattr(self, '_stopping') or not hasattr(self._stopping, 'set'):
            self._stopping = threading.Event()
        self._stopping.set()
        self.logger.info("Starting graceful shutdown...")

        # Stop the queued send worker first
        self.stop_queued_worker()

        TelegramBotManager._stop_metrics_server(self)

        # Shut down auxiliary bot pool
        if self.bot_pool:
            self.bot_pool.shutdown()

        # Then stop the PTB application loop
        self.logger.debug("Stopping Telegram application...")
        if hasattr(self, 'application'):
            manual_evt = getattr(self, "_manual_polling_stop_event", None)
            if manual_evt is not None:
                def _signal_manual_stop() -> None:
                    manual_evt.set()

                stop_requested = False
                if hasattr(self, '_runtime'):
                    stop_requested = self._runtime.call_soon(_signal_manual_stop)

                if not stop_requested:
                    manual_evt_loop = getattr(manual_evt, "_loop", None)
                    if manual_evt_loop is not None and manual_evt_loop.is_running():
                        manual_evt_loop.call_soon_threadsafe(_signal_manual_stop)
                        stop_requested = True

                if not stop_requested:
                    self.logger.warning(
                        "Could not schedule polling stop on runtime loop; "
                        "falling back to direct stop signalling."
                    )
                    try:
                        self.application.stop_running()
                    except RuntimeError as exc:
                        self.logger.debug("Telegram application loop not ready for stop_running(): %s", exc)
                    try:
                        manual_evt.set()
                    except Exception:
                        self.logger.debug("Failed to set manual polling stop event directly.", exc_info=True)
            else:
                application_stopped = False
                if hasattr(self, '_runtime') and self._runtime._ready.is_set():
                    try:
                        self._runtime.call(self._shutdown_ptb_application(), timeout=30)
                        application_stopped = True
                    except Exception as exc:
                        self.logger.warning("PTB shutdown coroutine did not complete cleanly: %s", exc)

                if not application_stopped:
                    stop_requested = False
                    if hasattr(self, '_runtime'):
                        stop_requested = self._runtime.call_soon(self.application.stop_running)
                    if not stop_requested:
                        try:
                            self.application.stop_running()
                        except RuntimeError as exc:
                            self.logger.debug("Telegram application loop not ready for stop_running(): %s", exc)

            if hasattr(self, "_shutdown_complete_event"):
                if not self._shutdown_complete_event.wait(timeout=30):
                    self.logger.warning(
                        "Telegram post_shutdown hook did not fire within 30s; "
                        "the next polling instance may see a Conflict from Telegram."
                    )
        if hasattr(self, '_runtime'):
            if getattr(self._runtime, '_owns_loop_thread', False):
                self._runtime.shutdown()
            else:
                self._runtime.clear_loop()
        self.logger.info("Graceful shutdown completed")

    def _stop_metrics_server(self) -> None:
        """Stop the serving metrics thread without joining an unstarted thread."""
        metrics_httpd = getattr(self, '_metrics_httpd', None)
        if metrics_httpd is None:
            return
        self._metrics_httpd = None
        thread = getattr(metrics_httpd, 'thread', None)
        try:
            if thread is not None and thread.is_alive():
                metrics_httpd.shutdown()
        finally:
            metrics_httpd.server_close()
        if thread is not None and thread.is_alive() and thread.ident != threading.get_ident():
            thread.join(timeout=self.SHUTDOWN_JOIN_GRACE)

    def __del__(self):
        """Ensure cleanup on object destruction"""
        try:
            if hasattr(self, '_send_worker_stop') and hasattr(self, '_send_worker_thread'):
                if not self._send_worker_stop.is_set():
                    self._send_worker_stop.set()
                if self._send_worker_thread.is_alive():
                    self._send_worker_thread.join(timeout=1)
        except Exception:
            # Don't raise exceptions in __del__
            pass
