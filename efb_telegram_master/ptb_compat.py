import asyncio
from collections.abc import AsyncIterator, Callable, Collection, Mapping
from contextvars import ContextVar
from typing import Any, Protocol, TypeAlias, cast

import httpx
from telegram import Chat, Message, MessageOriginChannel
from telegram.ext import filters
from telegram.request import HTTPXRequest

FilterUserId: TypeAlias = int | Collection[int] | None


class MessageIdentifier(Protocol):
    message_id: int


class SupportsSendMessage(Protocol):
    def send_message(self, chat_id: int, text: str, **kwargs: object) -> MessageIdentifier:
        ...


# Takes note of how far the uploads made in this context are: False when one starts, True before its last piece leaves.
UPLOAD_NOTE: ContextVar[Callable[[bool], None] | None] = ContextVar("upload_note", default=None)


class _NotedUpload(httpx.AsyncByteStream):
    """The body of an upload. The server does nothing with a request before it has its last piece."""

    def __init__(self, body: httpx.AsyncByteStream, note: Callable[[bool], None]) -> None:
        self._body = body
        self._note = note

    async def __aiter__(self) -> AsyncIterator[bytes]:
        # In a thread, because the note waits for the database, and other requests share this loop.
        await asyncio.to_thread(self._note, False)
        last = b""
        async for chunk in self._body:
            if last:
                yield last
            last = chunk
        await asyncio.to_thread(self._note, True)
        yield last


async def _note_upload(request: httpx.Request) -> None:
    note = UPLOAD_NOTE.get()
    if note is not None and request.headers.get("Content-Type", "").startswith("multipart/"):
        request.stream = _NotedUpload(cast(httpx.AsyncByteStream, request.stream), note)


def build_request(options: Mapping[str, Any], connection_pool_size: int | None = None) -> HTTPXRequest:
    """The HTTP client of a bot; a timeout that is not configured is no timeout."""
    return HTTPXRequest(
        connection_pool_size=connection_pool_size or options.get("connection_pool_size", 1),
        http_version=options.get("http_version") or "1.1",
        httpx_kwargs={**(options.get("httpx_kwargs") or {}), "event_hooks": {"request": [_note_upload]}},
        **{name: options.get(name) for name in (
            "read_timeout", "write_timeout", "connect_timeout", "pool_timeout", "media_write_timeout",
            "socket_options", "proxy")},
    )


class _UpdateFilters:
    message = filters.UpdateType.MESSAGE
    channel_post = filters.UpdateType.CHANNEL_POST
    edited_message = filters.UpdateType.EDITED_MESSAGE
    edited_channel_post = filters.UpdateType.EDITED_CHANNEL_POST


class _StatusUpdateFilters:
    migrate = filters.StatusUpdate.MIGRATE
    new_chat_members = filters.StatusUpdate.NEW_CHAT_MEMBERS
    left_chat_member = filters.StatusUpdate.LEFT_CHAT_MEMBER
    pinned_message = filters.StatusUpdate.PINNED_MESSAGE


class _FiltersCompat:
    all = filters.ALL
    text = filters.TEXT
    photo = filters.PHOTO
    sticker = filters.Sticker.ALL
    document = filters.Document.ALL
    venue = filters.VENUE
    location = filters.LOCATION
    audio = filters.AUDIO
    voice = filters.VOICE
    video = filters.VIDEO
    animation = filters.ANIMATION
    contact = filters.CONTACT
    video_note = filters.VIDEO_NOTE
    dice = filters.Dice.ALL
    passport_data = filters.PASSPORT_DATA
    invoice = filters.INVOICE
    game = filters.GAME
    successful_payment = filters.SUCCESSFUL_PAYMENT
    poll = filters.POLL
    update = _UpdateFilters()
    status_update = _StatusUpdateFilters()

    @staticmethod
    def regex(pattern: str) -> filters.Regex:
        return filters.Regex(pattern)

    @staticmethod
    def user(*, user_id: FilterUserId) -> filters.User:
        return filters.User(user_id=user_id)


Filters = _FiltersCompat()


def get_forwarded_chat(message: Message) -> Chat | None:
    """Return the forwarded chat across PTB 13 and PTB 20+ message models."""
    chat = getattr(message, "forward_from_chat", None)
    if chat is not None:
        return chat

    forward_origin = getattr(message, "forward_origin", None)
    if isinstance(forward_origin, MessageOriginChannel):
        return forward_origin.chat
    return None


def sync_reply_text(
    bot_manager: SupportsSendMessage,
    message: Message,
    text: str,
    *,
    quote: bool = False,
    **kwargs: object,
) -> MessageIdentifier:
    thread_id = getattr(message, "message_thread_id", None)
    if thread_id is not None:
        kwargs.setdefault("message_thread_id", thread_id)
    if quote:
        kwargs.setdefault("reply_to_message_id", message.message_id)
    return bot_manager.send_message(message.chat.id, text=text, **kwargs)


def sync_reply_html(
    bot_manager: SupportsSendMessage,
    message: Message,
    text: str,
    *,
    quote: bool = False,
    **kwargs: object,
) -> MessageIdentifier:
    kwargs.setdefault("parse_mode", "HTML")
    return sync_reply_text(bot_manager, message, text, quote=quote, **kwargs)
