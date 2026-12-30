"""Log-only message snapshots. Recovery must never fetch or reopen media."""

import io
import pickle
from types import SimpleNamespace
from typing import NotRequired, TypedDict, cast, overload, override

from ehforwarderbot.channel import Channel
from ehforwarderbot.chat import Chat, ChatMember, GroupChat
from ehforwarderbot.message import Message, Substitutions

from .aggregation_states import AggregationContext
from .custom_emoji import BODY_EMOJI_VENDOR_KEY, body_custom_emoji
from .message import ETMMsg
from .utils import OldMsgID


MESSAGE_PART_VENDOR_KEY = "blueset.telegram.message_part"
"""Set by a slave that splits one message into several: ``{"id": ..., "number": 1 to total, "total": ...}``.

Part 1 has the message's own uid, part n this uid with ``_<n-1>`` added."""
REPLY_TO_VENDOR_KEY = "blueset.telegram.reply_to"
"""Set by a slave on a reply that it quotes by hand: the uid of the answered message, in the same chat.

It is kept in the message log. The slave sets no ``target``: with one, Telegram would show the reply a second time."""
QUOTE_VENDOR_KEY = "blueset.telegram.quote"
"""Set by such a slave on the first message of a reply: the quote of the answered message, which is not in its text.

The quote goes in front of the text where a Telegram reply alone would not show what is answered."""


class MessagePart(TypedDict):
    """The value of :data:`MESSAGE_PART_VENDOR_KEY`."""

    id: object
    number: int
    total: int
    rich: NotRequired[bool]


class LogMessage(ETMMsg):
    """Only used for durable MsgLog input, never as a media delivery object."""

    @override
    def __setstate__(self, state: dict[str, object]) -> None:
        # Message.__setstate__ accesses self.path, which calls ETMMsg._load_file.
        # For historical contexts that can download/transcode an entire quoted
        # attachment merely to write a log. Restore state without those effects.
        self.__dict__.update(state)
        destination = state.get("deliver_to")
        if isinstance(destination, str):
            # A log needs the channel's ID only; the channel itself may be gone.
            self.deliver_to = cast(Channel, SimpleNamespace(channel_id=destination))
        self._ETMMsg__initialized = True


class LogUnpickler(pickle.Unpickler):
    """Read trusted old queue contexts without EFB's media restoration hooks."""

    @override
    def find_class(self, module: str, name: str) -> object:
        if (module, name) in {
            ("efb_telegram_master.message", "ETMMsg"),
            ("ehforwarderbot.message", "Message"),
        }:
            return LogMessage
        return super().find_class(module, name)


@overload
def _identity(chat: ChatMember) -> ChatMember: ...


@overload
def _identity(chat: Chat) -> GroupChat: ...


def _identity(chat: Chat | ChatMember) -> ChatMember | GroupChat:
    """Preserve the exact ID tuple, not group members or vendor-side caches."""
    if isinstance(chat, ChatMember):
        group = GroupChat(module_id=chat.module_id, uid=chat.chat.uid, with_self=False)
        return ChatMember(group, uid=chat.uid)
    return GroupChat(module_id=chat.module_id, uid=chat.uid, with_self=False)


def message_part(message: Message) -> MessagePart | None:
    return (getattr(message, "vendor_specific", None) or {}).get(MESSAGE_PART_VENDOR_KEY)


def quote_of(message: Message) -> str:
    return (getattr(message, "vendor_specific", None) or {}).get(QUOTE_VENDOR_KEY) or ""


def put_quote_in_front(message: Message, quote: str) -> None:
    """Start the text with the quote of the answered message, and move what points into the text along."""
    text = message.text or ""
    if not quote or text.startswith(quote):
        return
    length = len(quote)
    emoji = body_custom_emoji(message)
    mentions = list(message.substitutions.items()) if message.substitutions else []
    message.substitutions = None
    message.text = quote + text
    message.vendor_specific = {**(message.vendor_specific or {}), QUOTE_VENDOR_KEY: quote}
    if emoji:
        message.vendor_specific[BODY_EMOJI_VENDOR_KEY] = [
            (start + length, end + length, emoji_id) for (start, end), emoji_id in emoji.items()]
    if mentions:
        message.substitutions = Substitutions(
            {(start + length, end + length): chat for (start, end), chat in mentions})


def reply_to(message: Message) -> str | None:
    return (getattr(message, "vendor_specific", None) or {}).get(REPLY_TO_VENDOR_KEY)


def snapshot(message: ETMMsg) -> LogMessage:
    # These are precisely the message inputs consumed by add_or_update_message_log
    # and pickle_misc_msg, plus the body's custom emoji that a combined message shows,
    # which part of a message this is, and which message it answers.
    # In particular, do not copy __dict__, file/path, other vendor data, or the
    # recursively quoted message graph.
    result = LogMessage(
        uid=message.uid, text=message.text,
        chat=_identity(message.chat), author=_identity(message.author),
        type=message.type, type_telegram=message.type_telegram,
        mime=message.mime, is_system=message.is_system,
        attributes=message.attributes, commands=message.commands,
        deliver_to=message.deliver_to,
    )
    result.file_id = message.file_id
    result.file_unique_id = message.file_unique_id
    result.sender_bot_id = message.sender_bot_id
    result.file_bot_id = message.file_bot_id
    result._ETMMsg__initialized = True
    if message.target:
        result.target = LogMessage(uid=message.target.uid, chat=_identity(message.target.chat))
    if message.substitutions:
        result.substitutions = Substitutions({key: _identity(chat) for key, chat in message.substitutions.items()})
    if message.reactions:
        result.reactions = {key: tuple(_identity(chat) for chat in chats) for key, chats in message.reactions.items()}
    emoji = body_custom_emoji(message)
    if emoji:
        result.vendor_specific = {BODY_EMOJI_VENDOR_KEY: [(start, end, emoji_id) for (start, end), emoji_id in emoji.items()]}
    part = message_part(message)
    if part:
        result.vendor_specific = {**(result.vendor_specific or {}), MESSAGE_PART_VENDOR_KEY: part}
    answered = reply_to(message)
    if answered:
        result.vendor_specific = {**(result.vendor_specific or {}), REPLY_TO_VENDOR_KEY: answered}
    if quote_of(message):
        result.vendor_specific = {**(result.vendor_specific or {}), QUOTE_VENDOR_KEY: quote_of(message)}
    return result


def encode(message: ETMMsg, old_message_id: OldMsgID | None, *, names_author: bool = False) -> bytes:
    saved = snapshot(message)
    if names_author:
        saved.author.name, saved.author.alias = message.author.name, message.author.alias
    return b"\x02" + pickle.dumps((saved, old_message_id), protocol=5)


def decode(payload: bytes) -> tuple[ETMMsg, OldMsgID | None]:
    if payload[:1] != b"\x02":
        raise ValueError("Queued database log context has an unknown version.")
    # BytesIO avoids slicing a potentially large historical context just to
    # discard its one-byte version prefix. No writer mutates this buffer.
    with io.BytesIO(payload) as stream:
        stream.seek(1)
        value = LogUnpickler(stream).load()
    if not isinstance(value, tuple) or len(value) != 2 or not isinstance(value[0], ETMMsg):
        raise ValueError("Queued database log context has an invalid shape.")
    return value


AGGREGATION_VERSION = b"\x03"


def encode_aggregation(context: AggregationContext) -> bytes:
    """Persist a logical batch or frozen aggregate request explicitly."""
    return AGGREGATION_VERSION + pickle.dumps(context, protocol=5)


def decode_aggregation(payload: bytes | None) -> AggregationContext | None:
    if not payload or payload[:1] != AGGREGATION_VERSION:
        return None
    with io.BytesIO(payload) as stream:
        stream.seek(1)
        value = LogUnpickler(stream).load()
    if not isinstance(value, dict) or value.get("format_version") != 1:
        raise ValueError("Unsupported queued aggregation context.")
    return cast(AggregationContext, value)  # written by encode_aggregation
