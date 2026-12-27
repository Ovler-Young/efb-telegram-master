# coding=utf-8

import copy
import datetime
import hashlib
import html
import itertools
import logging
import os
import re
import threading
import tempfile
import time
import traceback
import urllib.parse
from collections import defaultdict
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO, Callable, Tuple, Optional, TYPE_CHECKING, List, IO, Union, cast

import humanize
import telegram  # lgtm [py/import-and-import-from]
import telegram.constants
import telegram.error
from PIL import Image
from telegram import InputFile, InputMediaPhoto, InputMediaDocument, InputMediaVideo, InputMediaAnimation, \
    InlineKeyboardMarkup, InlineKeyboardButton, InputMedia
from telegram._utils.types import ReplyMarkup
from telegram.constants import ChatAction
from telegram.error import TelegramError

from ehforwarderbot import Message, Status, coordinator
from ehforwarderbot.chat import ChatMember, ChatNotificationState, SelfChatMember, GroupChat, PrivateChat, SystemChat, Chat
from ehforwarderbot.constants import MsgType
from ehforwarderbot.message import LinkAttribute, LocationAttribute, MessageCommand, Reactions, \
    StatusAttribute
from ehforwarderbot.status import ChatUpdates, MemberUpdates, MessageRemoval, MessageReactionsUpdate
from ehforwarderbot.types import MessageID
from . import qq_sticker, shop_sticker, utils
from .aggregate import (
    MemberEvent, SourceMember, apply_member_event, make_source_member, member_identity, member_message, shown_media,
)
from .aggregation_states import ContextKind
from .bot_manager import QueuedDbLogContext, SendReceipt
from .chat_destination_cache import ChatDestinationCache
from .chat_object_cache import ChatObjectCacheManager
from .commands import ETMCommandMsgStorage
from .constants import Emoji
from .custom_emoji import AuthorEmojiHeader, DatedHeader, UserEmoji, body_custom_emoji, custom_emoji_tag, \
    strip_custom_emoji_tag
from .locale_mixin import LocaleMixin
from .message import ETMMsg
from .msg_type import TGMsgType, get_msg_type
from .outbound import RequiredSenderUnavailableError, SenderSelection
from .ptb_compat import sync_reply_text
from .queued_log import MESSAGE_PART_VENDOR_KEY, REPLY_TO_VENDOR_KEY, message_part, reply_to
from .transfer_timeout import media_size
from .utils import TelegramChatID, TelegramTopicID, TelegramMessageID, OldMsgID, link_text, removal_edit

if TYPE_CHECKING:
    from . import TelegramChannel
    from .bot_manager import TelegramBotManager
    from .db import DatabaseManager


@dataclass
class _CollectedParts:
    """The parts of one source message that came so far, each with its header and its source member."""
    key: Tuple[str, int, Optional[str]]
    timer: threading.Timer
    parts: List[Tuple[Message, str, SourceMember]]
    silent: bool = True
    digest: Optional[bytes] = None


class PictureFillError(Exception):
    """A missing picture is not in its message yet, or it is not known; the same edit can be sent again."""


class SlaveMessageProcessor(LocaleMixin):
    """Process messages as Message objects from slave channels."""

    PARTS_WAIT_SECONDS = 60
    """The parts that came are sent this long after the first one if the last one does not come."""
    REACTION_DB_WAIT_TIMEOUT = 2.0
    REACTION_DB_WAIT_INTERVAL = 0.05
    REMOTE_IMAGE_URL_VENDOR_KEY = "blueset.telegram.image_url"
    SOURCE_TIME_VENDOR_KEY = "blueset.telegram.source_time"
    SENT_TIME_VENDOR_KEY = "blueset.telegram.sent_time"
    PICTURE_FILL_VENDOR_KEY = "qqimg_fill"
    """Set by the QQ image middleware on a picture that was missing when its message was sent."""
    LOW_FILE_BYTES = 100_000_000
    """Files and videos from this size on are sent beside the other messages."""
    FORUM_CHAT_CACHE_TTL = 3600
    NOT_OWN_MEDIA_ERRORS = ("Message to edit not found", "Message media can't be edited")
    """Telegram's answers to a bot that edits the media of another bot's message: the second one is
    given when the bot has seen the message, for example in a reply to it."""
    _NO_DB_CALLBACK = object()
    _database_log_target: ContextVar[Optional[OldMsgID]] = ContextVar("etm_database_log_target", default=None)

    def __init__(self, channel: 'TelegramChannel'):
        self.channel: 'TelegramChannel' = channel
        self.bot: 'TelegramBotManager' = self.channel.bot_manager
        self.logger: logging.Logger = logging.getLogger(__name__)
        self.flag: utils.ExperimentalFlagsManager = self.channel.flag
        self.db: 'DatabaseManager' = channel.db
        self.chat_dest_cache: ChatDestinationCache = channel.chat_dest_cache
        self.chat_manager: ChatObjectCacheManager = channel.chat_manager
        self._pending_slave_messages: set[Tuple[str, str]] = set()
        self._pending_slave_messages_lock = threading.Lock()
        self._known_forum_chat_ids: dict[int, float] = {}
        self._known_forum_chat_ids_lock = threading.Lock()
        self._collected_parts: dict[tuple[str, object], _CollectedParts] = {}
        self._collected_parts_lock = threading.RLock()
        # Remote chats whose missing Telegram chat is logged already: one line for each until restart.
        self._missing_chat_logged: set[str] = set()
        # Messages the last run left in the queue are still pending.
        for row_id, key in self.bot._outbound_queue.single_sources().items():
            self._pending_slave_messages.add(key)
            self.bot._queued_completion_callbacks[row_id] = partial(self._release_pending_slave_message, key)

    @classmethod
    def _source_time(cls, msg: Message) -> datetime.datetime | None:
        """When a message delivered late was first sent, if the slave gives it (in Unix seconds)."""
        seconds = (msg.vendor_specific or {}).get(cls.SOURCE_TIME_VENDOR_KEY)
        return datetime.datetime.fromtimestamp(seconds) if seconds else None

    @classmethod
    def _run_time(cls, msg: Message) -> int | None:
        """When the picture was sent, if the slave gives it: the sender's pictures shortly after it join its message."""
        if msg.edit or msg.commands or msg.type not in (MsgType.Image, MsgType.Animation) or qq_sticker.is_marked(msg):
            return None
        return (msg.vendor_specific or {}).get(cls.SENT_TIME_VENDOR_KEY)

    def _repeat_image(self, aggregation, key, msg: Message, msg_template: str, digest: bytes,
                      silent: bool) -> bool:
        """Join the picture as "(+1)" to the same picture just sent in this chat, if there is one."""
        source = ETMMsg.from_efbmsg(msg, self.chat_manager)
        source.type, source.text, source.mime = MsgType.Text, "(+1)", None
        member = make_source_member(
            source, source_time=self._source_time(msg), display_prefix=msg_template.removesuffix(":"))
        sent_time = self._run_time(msg)
        if sent_time is not None:
            member["sent_time"] = sent_time
        return aggregation.repeat(key, digest, member, silent=silent)

    def _join_run(self, aggregation, key, msg: Message, msg_template: str, digest: bytes | None, silent: bool) -> bool:
        """Add the picture to the message with the pictures its sender posted just before, if there is one.

        The user's own private picture with the ID of an older one is saved as the newer of the two, also on its own.
        """
        sent_time = self._run_time(msg)
        if sent_time is None or not msg.file:
            return False
        if not aggregation.in_run(key, str(utils.chat_id_to_str(chat=msg.author)), sent_time):
            older = isinstance(msg.author, SelfChatMember) and self.db.resolve_source_member(
                key[0], str(msg.uid), str(key[1]), key[2])
            if not older or not older[1]:
                return False
        member = self._new_part(key, msg, msg_template)
        joined = aggregation.join_run(key, [member], silent=silent, digest=digest) or (
            member["source_revision"] > 1 and aggregation.send_parts(key, [member], silent=silent, digest=digest) > 0)
        if not joined:  # The run ended meanwhile.
            aggregation.drop_file(member, {})
        return joined

    def _claim_pending_slave_message(self, key: Tuple[str, str]) -> bool:
        with self._pending_slave_messages_lock:
            if key in self._pending_slave_messages:
                return False
            self._pending_slave_messages.add(key)
            return True

    def _release_pending_slave_message(self, key: Optional[Tuple[str, str]]):
        if key is None:
            return
        with self._pending_slave_messages_lock:
            self._pending_slave_messages.discard(key)

    @staticmethod
    def _dedupe_key(msg: Message, slave_origin_uid: str) -> Optional[Tuple[str, str]]:
        if msg.edit or msg.uid is None or msg.type == MsgType.Status:
            return None
        return slave_origin_uid, str(msg.uid)

    def _already_delivered(self, msg: Message, key: tuple[str, str]) -> bool:
        """Whether the log has this message, delivered to Telegram before.

        Its ID alone does not tell: the articles of one WeChat push share an ID, QQ reuses the IDs
        of private messages, and messages sent from Telegram are logged as well.
        A message with buttons is always new: the requests to join a QQ group share an ID, and two
        of them can have the same text.
        Outside private chats, a shop sticker is known by its ID: it can come as a picture first and as its name later.
        """
        def content(msg_type: str, text: str | None, attributes) -> tuple:
            return msg_type, text or "", getattr(attributes, "url", None)

        own_part = ((message_part(msg) or self._run_time(msg) is not None)
                    and isinstance(msg.chat, PrivateChat) and isinstance(msg.author, SelfChatMember))
        any_content = shop_sticker.VENDOR_KEY in (msg.vendor_specific or {}) and not isinstance(msg.chat, PrivateChat)
        digest = self._file_digest(msg) if own_part else None

        def in_container(row) -> bool:
            return not own_part or any(
                member_identity(child) == key and member_message(child).text == msg.text and child.get("digest") == digest
                for child in row.aggregate["children"])

        def source_type(row) -> str:
            # A text sent as a video sticker is logged as an animation. A picture sent as one never has a text.
            return MsgType.Text.name if row.media_type == TGMsgType.VideoSticker.value and row.text else row.msg_type

        return not msg.commands and any(
            in_container(row) if row.aggregate else (row.sent_to == msg.deliver_to.channel_id and (
                any_content or content(source_type(row), row.text, row._misc().get("attributes"))
                == content(msg.type.name, msg.text, msg.attributes)))
            for row in self.db.get_source_message_logs(*key))

    @contextmanager
    def _timed_phase(self, xid: Optional[MessageID], phase_name: str):
        started = time.monotonic()
        try:
            yield
        finally:
            self.logger.debug(
                "[%s] %s finished in %.3fs.",
                xid,
                phase_name,
                time.monotonic() - started,
            )

    def _known_forum_chat(self, tg_dest: TelegramChatID) -> bool:
        with self._known_forum_chat_ids_lock:
            chat_id = int(tg_dest)
            cached_at = self._known_forum_chat_ids.get(chat_id)
            if cached_at is None:
                return False
            if time.monotonic() - cached_at <= self.FORUM_CHAT_CACHE_TTL:
                return True
            del self._known_forum_chat_ids[chat_id]
            return False

    def _mark_known_forum_chat(self, tg_dest: TelegramChatID):
        with self._known_forum_chat_ids_lock:
            self._known_forum_chat_ids[int(tg_dest)] = time.monotonic()

    def _get_master_chat_is_forum(self, xid: Optional[MessageID], tg_dest: TelegramChatID) -> bool:
        if self._known_forum_chat(tg_dest):
            self.logger.debug("[%s] get_chat_info skipped for Telegram chat %s (known forum chat).",
                              xid, tg_dest)
            return True

        with self._timed_phase(xid, f"get_chat_info for Telegram chat {tg_dest}"):
            master_chat_info = self.bot.get_chat_info(tg_dest)
        is_forum = bool(master_chat_info.is_forum)
        self.logger.debug("[%s] get_chat_info for Telegram chat %s returned is_forum=%s.",
                          xid, tg_dest, is_forum)
        if is_forum:
            self._mark_known_forum_chat(tg_dest)
        return is_forum

    @staticmethod
    def _get_edit_kwargs(msg: Message):
        """Forward sender bot metadata so edit wrappers reserve the matching quota."""
        _sender_bot_id = (msg.vendor_specific or {}).get('_sender_bot_id')
        if _sender_bot_id:
            return {'_sender_bot_id': _sender_bot_id}
        return {}

    def _is_picture_fill(self, msg: Message) -> bool:
        return bool(msg.edit_media and (msg.vendor_specific or {}).get(self.PICTURE_FILL_VENDOR_KEY))

    def _edit_fill(self, chat_id: int, message_id: int, get_media: Callable[..., InputMedia], caption: str,
                   reply_markup: ReplyMarkup | None, sender: str | None):
        """Put a missing picture and an HTML caption into a message with one edit.

        Messages that wait for the chat go first. The edit can be repeated: if the message has the picture
        already, that counts as success.

        Raises:
            PictureFillError: Telegram did not take the edit in time, or its answer was lost.
        """
        if not self.bot._sender_can_send_custom_emoji(SenderSelection(None, sender)):
            caption = strip_custom_emoji_tag(caption)
        media = get_media(caption=caption, parse_mode="HTML")
        try:
            return self.bot.edit_message_media(chat_id=chat_id, message_id=message_id, media=media,
                                               reply_markup=reply_markup, _sender_bot_id=sender, _send_mode="low")
        except (RequiredSenderUnavailableError, telegram.error.Forbidden):
            raise
        except telegram.error.BadRequest as e:
            if "message is not modified" not in e.message.lower():
                raise
            # An earlier try did it. This answer does not tell the ID of the file.
            file = SimpleNamespace(file_id=None, file_unique_id=None, file_size=None, mime_type=None)
            shown: dict[str, Any] = {media.type: [file] if media.type == "photo" else file}
            return SendReceipt(telegram.Message(message_id, datetime.datetime.now(datetime.timezone.utc),
                                                telegram.Chat(chat_id, "supergroup"), **shown), sender)
        except Exception as e:
            raise PictureFillError(f"The picture is not in message {chat_id}.{message_id} yet: {e!r}") from e

    def _edit_media(self, msg: Message, old_msg_id: OldMsgID, get_media: Callable[..., InputMedia],
                    reply_markup: ReplyMarkup | None, edit_kwargs: dict, caption: str = ""):
        """Replace the media of a sent message, with the caption if this fills in a missing picture.

        A log row without a sender stands for the main bot, but some old rows lack the auxiliary bot
        that sent the message. If the main bot cannot reach a message edited in place, the auxiliary
        bots are tried; the one that can stays in ``edit_kwargs``.
        """
        def edit():
            if self._is_picture_fill(msg):
                return self._edit_fill(*old_msg_id, get_media, caption, reply_markup, edit_kwargs.get('_sender_bot_id'))
            return self.bot.edit_message_media(chat_id=old_msg_id[0], message_id=old_msg_id[1], media=get_media(),
                                               reply_markup=reply_markup, **edit_kwargs)

        try:
            return edit()
        except telegram.error.BadRequest as e:
            if (edit_kwargs or not (msg.vendor_specific or {}).get('_edit_in_place')
                    or e.message not in self.NOT_OWN_MEDIA_ERRORS):
                raise
            for auxiliary in self.bot.bot_pool.bots if self.bot.bot_pool else ():
                edit_kwargs['_sender_bot_id'] = str(auxiliary.bot_id)
                try:
                    return edit()
                except RequiredSenderUnavailableError:
                    continue
                except telegram.error.BadRequest as refusal:
                    if refusal.message not in self.NOT_OWN_MEDIA_ERRORS:
                        raise
            raise

    def is_silent(self, msg: Message) -> Optional[bool]:
        """Determine if a message shall be sent silently.
        Returns None if the message shall not be sent at all.
        """
        xid = msg.uid
        if isinstance(msg.author, SelfChatMember):
            # Message is send by admin not through EFB
            your_slave_msg = self.flag('your_message_on_slave')
            if your_slave_msg == 'silent':
                return True
            elif your_slave_msg == 'mute':
                self.logger.debug("[%s] Message is muted as it is from the admin.", xid)
                return None
        elif msg.chat.notification == ChatNotificationState.NONE or \
                (msg.chat.notification == ChatNotificationState.MENTIONS and
                 (not msg.substitutions or not msg.substitutions.is_mentioned)):
            # Shall not be notified in slave channel
            muted_on_slave = self.flag('message_muted_on_slave')
            if muted_on_slave == 'silent':
                return True
            elif muted_on_slave == 'mute':
                self.logger.debug("[%s] Message is muted due to slave channel settings.", xid)
                return None
        return self._source_time(msg) is not None  # A message delivered late makes no sound.

    def send_message(self, msg: Message) -> Message:
        """
        Process a message from slave channel and deliver it to the user.

        Args:
            msg (Message): The message.
        """
        dedupe_key: Optional[Tuple[str, str]] = None
        pending_claimed = False
        tg_dest = None
        thread_id = None
        xid = msg.uid
        part = None if msg.edit else message_part(msg)
        try:
            self.logger.debug("[%s] Slave message delivered to ETM.\n%s", xid, msg)

            slave_origin_uid = utils.chat_id_to_str(chat=msg.chat)
            dedupe_key = self._dedupe_key(msg, slave_origin_uid)
            if dedupe_key is not None:
                if not self._claim_pending_slave_message(dedupe_key):
                    self.logger.info("[%s] Duplicate slave message is already pending delivery; skipping.",
                                     xid)
                    return msg
                pending_claimed = True

            with self._timed_phase(xid, "Destination resolution"):
                msg_template, (tg_dest, thread_id) = self.get_slave_msg_dest(msg)

            silent = self.is_silent(msg)
            if silent is None:
                self.logger.debug("[%s] Message is not delivered per silent settings.", xid)
                self._release_pending_slave_message(dedupe_key)
                return msg

            if tg_dest is None:
                self.logger.debug("[%s] Sender of the message is muted.", xid)
                self._release_pending_slave_message(dedupe_key)
                return msg

            msg = self._with_smaller_picture(msg)  # Here, as what follows can hold a lock that other messages need.
            aggregation = self.bot.live_aggregation
            key = (slave_origin_uid, int(tg_dest), str(thread_id) if thread_id is not None else None)
            if (not msg.edit
                    and aggregation.queue.cancelled_source((slave_origin_uid, str(msg.uid)))):
                self._release_pending_slave_message(dedupe_key)
                return msg
            if msg.edit and (self._edit_collected_part(msg, msg_template, (slave_origin_uid, str(msg.uid)))
                             or self._fill_text_message(key, msg, msg_template)
                             or self._aggregate_source_edit(aggregation, key, msg, msg_template, silent)):
                if msg.file:
                    msg.file.close()
                return msg
            shop = (msg.vendor_specific or {}).get(shop_sticker.VENDOR_KEY)
            # The name of a shop sticker stands for the saved one, unless it has the address of a missing picture.
            saved = (self.db.get_qq_sticker(shop["sticker"]) if shop and msg.type == MsgType.Text and not msg.edit
                     and "qq_image_url" not in msg.vendor_specific else None)
            # A part may be of a forward; the pictures there do not ask for a pack either.
            if shop and msg.type == MsgType.Text and not saved and not msg.edit and not part:
                self.channel.shop_sticker_packs.request(shop["series"])
            sticker: str | InputFile | None = saved.file_id if saved else None
            aggregated = (self.flag("text_aggregation") and not msg.edit and not msg.commands and not part
                          and not sticker and self.flag.allows_text_aggregation(
                              msg.chat, slave_origin_uid,
                              self.db.get_text_aggregation_override(msg.chat.module_id, msg.chat.uid)))
            digest = None
            if (aggregated and msg.type in (MsgType.Image, MsgType.Animation) and msg.file and not msg.text
                    and not msg.target):
                digest = self._file_digest(msg)
            if aggregated and msg.type == MsgType.Text:
                source = ETMMsg.from_efbmsg(msg, self.chat_manager)
                key = (slave_origin_uid, int(tg_dest), str(thread_id) if thread_id is not None else None)
                if aggregation.append(key, make_source_member(
                        source, source_time=self._source_time(msg),
                        display_prefix=msg_template.removesuffix(":")), silent=silent):
                    self._release_pending_slave_message(dedupe_key)
                    return msg
            elif digest and self._repeat_image(aggregation, key, msg, msg_template, digest, silent):
                assert msg.file is not None
                msg.file.close()
                self._release_pending_slave_message(dedupe_key)
                return msg

            if dedupe_key is not None and (aggregation.is_queued(dedupe_key)
                                           or self._already_delivered(msg, dedupe_key)):
                self.logger.info("[%s] Slave message was delivered before; skipping.", xid)
                self._release_pending_slave_message(dedupe_key)
                return msg

            # When editing message
            old_msg_id: Optional[OldMsgID] = None
            _edit_sender_bot_id: Optional[str] = None
            if msg.edit:
                resolved = self.db.resolve_source_member(slave_origin_uid, str(msg.uid), str(tg_dest), key[2])
                old_msg = resolved[0] if resolved else None
                if old_msg is None and msg.edit_media and msg.type in (MsgType.Image, MsgType.Animation):
                    # The chat now goes to another chat or topic: change the media where it was sent.
                    old_msg = next((row for row in self.db.get_source_message_logs(slave_origin_uid, str(msg.uid))
                                    if not row.aggregate), None)
                    if old_msg:
                        msg.vendor_specific = msg.vendor_specific or {}
                        msg.vendor_specific['_edit_in_place'] = True
                if old_msg:
                    _edit_sender_bot_id = old_msg.sender_bot_id

                    if old_msg.master_msg_id_alt:
                        old_msg_id = utils.message_id_str_to_id(utils.TgChatMsgIDStr(old_msg.master_msg_id_alt))
                    else:
                        old_msg_id = utils.message_id_str_to_id(utils.TgChatMsgIDStr(old_msg.master_msg_id))
                else:
                    source_id = slave_origin_uid, str(msg.uid)
                    if source_id in self.bot._outbound_queue.single_sources(low_only=True).values() and not (
                            msg.file and self.bot.withdraw_queued_message(source_id, low_only=True)):
                        self.logger.warning("[%s] This message is still being sent, so an edit of it is lost.", xid)
                        if msg.file:
                            msg.file.close()
                        return msg
                    self.logger.info('[%s] Was supposed to edit this message, '
                                     'but it does not exist in database. Sending new message instead.',
                                     msg.uid)

            if _edit_sender_bot_id:
                msg.vendor_specific = msg.vendor_specific or {}
                msg.vendor_specific['_sender_bot_id'] = _edit_sender_bot_id

            if qq_sticker.is_marked(msg):
                assert msg.file is not None
                if shop:
                    self.channel.shop_sticker_packs.request(shop["series"])
                with self._timed_phase(xid, "QQ sticker lookup"):
                    sticker = self.channel.qq_stickers.sticker(
                        msg.file, f"chat {slave_origin_uid}, message {msg.uid}", shop and shop["sticker"])
            if sticker:
                msg.vendor_specific[qq_sticker.STICKER_KEY] = {"sticker": sticker}

            if part:
                whole = slave_origin_uid, part["id"]
                if not sticker and not msg.commands and (msg.type == MsgType.Text or (
                        msg.type in (MsgType.Image, MsgType.Animation, MsgType.Video) and msg.file and not msg.text)):
                    self._collect_part(whole, key, msg, msg_template, silent)
                    return msg
                # It cannot be in a message with others, so it follows those before it.
                self._send_parts(whole)
            elif not sticker and self._join_run(aggregation, key, msg, msg_template, digest, silent):
                assert msg.file is not None
                msg.file.close()
                self._release_pending_slave_message(dedupe_key)
                return msg

            with self._timed_phase(xid, "Dispatch"):
                key = (slave_origin_uid, int(tg_dest), str(thread_id) if thread_id is not None else None)
                sent_time = None if part else self._run_time(msg)
                if (not msg.edit and (self.flag("text_aggregation") or key in aggregation.streams
                                      or sent_time is not None)):
                    with aggregation.independent(key):
                        aggregation.close_source_routes(key)
                        if msg.type in (MsgType.Image, MsgType.Animation) and not msg.commands:
                            member = make_source_member(
                                ETMMsg.from_efbmsg(msg, self.chat_manager), source_time=self._source_time(msg),
                                display_prefix=msg_template.removesuffix(":"))
                            if sent_time is not None:
                                member["sent_time"], member["digest"] = sent_time, digest or self._file_digest(msg)
                            aggregation.follow_image(key, member, digest, lead=not sticker and (
                                msg.type == MsgType.Image or sent_time is not None))
                        self.dispatch_message(msg, msg_template, old_msg_id, tg_dest, thread_id, silent,
                                              dedupe_key=dedupe_key)
                else:
                    self.dispatch_message(msg, msg_template, old_msg_id, tg_dest, thread_id, silent,
                                          dedupe_key=dedupe_key)
        except PictureFillError:
            raise  # The middleware keeps the picture and sends it again.
        except Exception as e:
            if pending_claimed:
                self._release_pending_slave_message(dedupe_key)
            if isinstance(e, telegram.error.BadRequest) and e.message:
                if "Topic" in e.message:
                    try:
                        self.bot.reopen_forum_topic(
                            chat_id=tg_dest,
                            message_thread_id=thread_id
                        )
                    except telegram.error.BadRequest as reopen_err:
                        self.logger.error('Failed to reopen topic, Reason: %s', reopen_err)
                        self.db.remove_topic_assoc(
                            topic_chat_id=tg_dest,
                            message_thread_id=thread_id,
                        )
                elif e.message != "Chat not found" or slave_origin_uid not in self._missing_chat_logged:
                    if e.message == "Chat not found":
                        self._missing_chat_logged.add(slave_origin_uid)
                    # No tg_dest yet: looking up the linked chat, or else the topic group, failed.
                    tg_chat = tg_dest or (self.db.get_chat_assoc(slave_uid=slave_origin_uid)
                                          or [self.channel.topic_group])[0]
                    self.logger.error("[%s] Message from %s was not delivered to Telegram chat %s: %s",
                                      xid, slave_origin_uid, tg_chat, e.message)
            else:
                self.logger.error("Error occurred while processing message from slave channel.\nMessage: %s\n%s\n%s",
                              repr(msg), repr(e), traceback.format_exc())
        finally:
            if part and part["number"] == part["total"]:
                self._send_parts((utils.chat_id_to_str(chat=msg.chat), part["id"]))
        return msg

    def _collect_part(self, whole: tuple[str, object], key: tuple[str, int, str | None], msg: Message,
                      msg_template: str, silent: bool):
        """Keep a part until the last one of its source message comes, to send them as one Telegram message."""
        member = self._new_part(key, msg, msg_template)
        if msg.file:
            msg.file.close()
        with self._collected_parts_lock:
            collected = self._collected_parts.get(whole)
            if collected is None:
                timer = threading.Timer(self.PARTS_WAIT_SECONDS, self._send_parts, (whole,))
                timer.daemon = True
                collected = self._collected_parts[whole] = _CollectedParts(key, timer, [])
                timer.start()
            collected.parts.append((msg, msg_template, member))
            collected.silent = collected.silent and silent
            collected.digest = member.get("digest")

    def _new_part(self, key: tuple[str, int, str | None], msg: Message, msg_template: str) -> SourceMember:
        # QQ reuses the IDs of the user's own private messages.
        resolved = self.db.resolve_source_member(key[0], str(msg.uid), str(key[1]), key[2])
        revision = resolved[1]["source_revision"] + 1 if resolved and resolved[1] else 1
        member = self._part_member(msg, msg_template, source_time=self._source_time(msg), source_revision=revision)
        sent_time = (msg.vendor_specific or {}).get(self.SENT_TIME_VENDOR_KEY)
        if sent_time is not None:
            member["sent_time"] = sent_time
        return member

    def _part_member(self, msg: Message, msg_template: str, **saved) -> SourceMember:
        """The source member for a part, with its file stored for the queue."""
        source = ETMMsg.from_efbmsg(msg, self.chat_manager)
        media = None
        if msg.type != MsgType.Text:
            assert msg.file is not None
            too_large = self.check_file_size(msg.file)
            if too_large:
                source.type, source.text = MsgType.Text, too_large
            else:
                media = self._store_part_file(msg)
        member = make_source_member(source, display_prefix=msg_template.removesuffix(":"), **saved)
        if media:
            member["media"], member["digest"] = media, self._file_digest(msg)
        return member

    @staticmethod
    def _file_digest(msg: Message) -> bytes | None:
        if not msg.file:
            return None
        digest = hashlib.sha256()
        msg.file.seek(0)
        for block in iter(partial(msg.file.read, 1 << 20), b""):
            digest.update(block)
        msg.file.seek(0)
        return digest.digest()

    @staticmethod
    def _is_moving(msg: Message) -> bool:
        """Whether a picture goes out as an animation; Telegram makes a file of an animation with one frame."""
        assert msg.file is not None
        msg.file.seek(0)
        try:
            return msg.type == MsgType.Animation and getattr(Image.open(msg.file), "is_animated", False)
        except OSError:  # Not a picture, so most likely a video without sound.
            return True

    def _store_part_file(self, msg: Message) -> tuple[TGMsgType, object]:
        """Store the file of a part, and say as what Telegram takes it inside a text."""
        assert msg.file is not None
        kind, name = TGMsgType.Video, msg.filename or Path(msg.path or "file").name
        if msg.type != MsgType.Video:
            animated = self._is_moving(msg)
            size = msg.file.seek(0, 2)
            if animated:
                kind = (TGMsgType.Animation if self.MIN_INNER_ANIMATION_SIZE <= size <= self.MAX_INNER_ANIMATION_SIZE
                        else TGMsgType.Document)
            elif self.flag("send_image_as_file") or self._too_large_for_photo(msg):
                kind = TGMsgType.Document
            else:
                kind = TGMsgType.Photo
        if kind == TGMsgType.Document and name.lower().endswith((".webp", ".tgs")):
            name += ".png"  # Telegram takes such a file for a sticker.
        msg.file.seek(0)
        return kind, self.bot._outbound_queue._store_media_stream(msg.file, name)

    def _edited_part(self, previous: SourceMember, msg: Message, msg_template: str) -> SourceMember:
        """The new version of a part; an edit does not say which part it changes, or which message that answers."""
        before = member_message(previous)
        msg.vendor_specific = {**(msg.vendor_specific or {}),
                               MESSAGE_PART_VENDOR_KEY: message_part(before), REPLY_TO_VENDOR_KEY: reply_to(before)}
        return apply_member_event(previous, MemberEvent.NEW_REVISION, self._part_member(
            msg, msg_template, source_revision=previous["source_revision"] + 1,
            received_time=previous["received_time"], source_time=previous["source_time"])).member

    def _edit_collected_part(self, msg: Message, msg_template: str, identity: tuple[str, str]) -> bool:
        """Change a part whose message is still waiting for its last part."""
        with self._collected_parts_lock:
            for collected in self._collected_parts.values():
                for index, (_, _, member) in enumerate(collected.parts):
                    if member_identity(member) == identity:
                        collected.parts[index] = msg, msg_template, self._edited_part(member, msg, msg_template)
                        return True
        return False

    def _send_parts(self, whole: tuple[str, object]):
        """Queue the parts of a source message that came so far, in as few Telegram messages as they need."""
        with self._collected_parts_lock:
            collected = self._collected_parts.pop(whole, None)
        if collected is None:
            return
        collected.timer.cancel()
        aggregation, key, parts = self.bot.live_aggregation, collected.key, collected.parts
        while parts:
            size = len(parts)
            try:
                members = [member for _, _, member in parts]
                if not aggregation.join_run(key, members, silent=collected.silent, digest=collected.digest):
                    size = aggregation.send_parts(key, members, silent=collected.silent, digest=collected.digest)
                if not size:
                    size = 1
                    msg, msg_template, member = parts[0]
                    with aggregation.independent(key):
                        aggregation.close_source_routes(key)
                        self.dispatch_message(msg, msg_template, None, TelegramChatID(key[1]),
                                              TelegramTopicID(int(key[2])) if key[2] is not None else None,
                                              collected.silent, dedupe_key=member_identity(member))
                    del parts[0]
                    continue
            except Exception:
                self.logger.exception("[%s] %d parts of the message were not queued.", parts[0][0].uid, size)
            for _, _, member in parts[:size]:
                self._release_pending_slave_message(member_identity(member))
            del parts[:size]

    def send_all_parts(self):
        """Queue the parts of every message whose last part did not come yet."""
        for whole in list(self._collected_parts):
            self._send_parts(whole)

    def _fill_text_message(self, key: tuple[str, int, str | None], msg: Message, msg_template: str) -> bool:
        """Turn a text message into the picture it reported missing, with its whole text as the caption.

        Returns whether ``msg`` is such a picture. If the message shows a picture already, or Telegram
        refuses the edit, the message stays as it is and nothing is sent.
        """
        from .aggregate import render_members
        if not (msg.edit_media and msg.type in (MsgType.Image, MsgType.Animation)
                and (msg.vendor_specific or {}).get(self.PICTURE_FILL_VENDOR_KEY)):
            return False
        identity = key[0], str(msg.uid)
        resolved = self.db.resolve_source_member(*identity, str(key[1]), key[2])
        log = resolved[0] if resolved else next(iter(self.db.get_source_message_logs(*identity)), None)
        if log is None:
            return False
        aggregate = log.aggregate
        if aggregate:
            member = next(child for child in aggregate["children"] if member_identity(child) == identity)
            source = member_message(member)
            if (source.type != MsgType.Text or message_part(source)
                    or log.msg_type != MsgType.Text.name and not aggregate.get("caption")):
                return False
        elif log.msg_type != MsgType.Text.name and not log.filled:
            return False

        assert msg.file is not None and msg.path is not None
        try:
            if log.msg_type != MsgType.Text.name:
                self.logger.warning("[%s] Message %s shows a picture already; nothing is changed.",
                                    msg.uid, log.master_msg_id)
                return True
            reply_markup = None
            if aggregate:
                live = self.bot.live_aggregation
                # A message in the oldest layout, which had no formatting, matches neither time format.
                caption = html.escape(aggregate["confirmed_text"])
                for hour12 in (False, True):
                    rendered = render_members(aggregate["children"], admin_id=live.admin_id,
                                              display_timezone=live.display_timezone, confirmed=aggregate,
                                              author_emoji=self.channel.custom_emoji.lookup, hour12=hour12)
                    if rendered.text == aggregate["confirmed_text"]:
                        # The renderer leaves the time beside an old removal marker without its monospace.
                        caption = re.sub(r"(\d\d:\d\d:\d\d)(?=\n\[message removed])", r"<code>\1</code>", rendered.html)
                        break
            else:
                if isinstance(msg_template, AuthorEmojiHeader):
                    # The texts to fill were posted before headers showed the author's emoji.
                    msg_template = msg_template.replace(f"{msg_template.emoji.fallback} ", "", 1)
                source = log.build_etm_msg(self.chat_manager, recur=False)
                caption = self.bot._affix_queued_content(
                    self.html_substitutions(source, wechat_quote=self.flag("wechat_quote_reply")),
                    msg_template, self.build_reactions_footer(source.reactions), "HTML")
                if source.commands:
                    reply_markup = InlineKeyboardMarkup([[InlineKeyboardButton(command.name, callback_data=str(index))]
                                                         for index, command in enumerate(source.commands)])
            chat_id, message_id = utils.message_id_str_to_id(
                utils.TgChatMsgIDStr(log.master_msg_id_alt or log.master_msg_id))
            media_type = (InputMediaAnimation if self._is_moving(msg)
                          else InputMediaDocument if self._too_large_for_photo(msg) else InputMediaPhoto)
            pool = self.bot.bot_pool
            # The saved sender may be missing or wrong, and only the bot that sent a message can edit it.
            senders = list(dict.fromkeys([log.sender_bot_id, None, *(str(bot.bot_id) for bot in (pool.bots if pool else ()))]))
            for sender in senders:
                msg.file.seek(0)
                get_media = partial(media_type, self.process_file_obj(msg.file, msg.path, msg.filename),
                                    filename=msg.filename)
                try:
                    sent = self._edit_fill(chat_id, message_id, get_media, caption, reply_markup, sender)
                    break
                except (RequiredSenderUnavailableError, telegram.error.BadRequest) as e:
                    if sender == senders[-1] or (isinstance(e, telegram.error.BadRequest)
                                                 and e.message not in self.NOT_OWN_MEDIA_ERRORS):
                        raise
        except (RequiredSenderUnavailableError, TelegramError) as e:
            self.logger.warning("[%s] Text message %s was not turned into its picture and stays as it is: %s",
                                msg.uid, log.master_msg_id, e)
            return True
        finally:
            msg.file.close()
            self._cleanup_pending_local_api_files()
        picture = ETMMsg.from_efbmsg(msg, self.chat_manager)
        picture.type_telegram = get_msg_type(sent)
        picture.put_telegram_file(sent)
        self.db.fill_text_message(log.master_msg_id, picture, sent.sender_bot_id)
        return True

    def _aggregate_source_edit(self, aggregation, key, msg, msg_template, silent):
        with aggregation.scheduler._lock:
            log, previous, predecessor = aggregation.source_state(key, (key[0], str(msg.uid)))
            if previous is None:
                aggregation.keep_photo(key, (key[0], str(msg.uid)))
                return False
            before = member_message(previous)
            in_place = bool((message_part(before) or shown_media(previous, before)
                             or (msg.vendor_specific or {}).get(self.PICTURE_FILL_VENDOR_KEY))
                            and (msg.type == MsgType.Text or (msg.edit_media and msg.file and msg.type in (
                                MsgType.Image, MsgType.Animation, MsgType.Video))))
            if in_place:
                member = self._edited_part(previous, msg, msg_template)
            else:
                source = ETMMsg.from_efbmsg(msg, self.chat_manager)
                member = apply_member_event(previous, MemberEvent.NEW_REVISION, make_source_member(
                    source, source_revision=previous["source_revision"] + 1,
                    received_time=previous["received_time"], source_time=previous["source_time"],
                    display_prefix=msg_template.removesuffix(":"))).member
            qualifying = (msg.type == MsgType.Text or in_place) and not msg.commands
            from .queued_log import decode_aggregation
            payload = aggregation.queue.aggregation_context(predecessor) if predecessor else None
            pending = decode_aggregation(payload) if payload else None
            independent_pending = pending and pending["kind"] in {ContextKind.SOURCE, ContextKind.REDIRECT}
            if qualifying and aggregation.update_pending_member(key, member):
                return True
            if log and log.aggregate and not independent_pending:
                children = [member if member_identity(child) == member_identity(member) else child
                            for child in aggregation.prospective_members(log.master_msg_id, key)]
                if qualifying and aggregation.fits(children, updating=True, confirmed=log.aggregate):
                    aggregation.queue_container_update(log.master_msg_id, [member], key=key)
                    return True
            elif not log and not independent_pending and qualifying:
                pending_id = aggregation.pending_sources.get(member_identity(member))
                initial_payload = aggregation.queue.aggregation_context(pending_id) if pending_id else None
                initial = decode_aggregation(initial_payload) if initial_payload else None
                if initial and initial["kind"] == "aggregate":
                    children = [member if member_identity(child) == member_identity(member) else child
                                for child in initial["aggregate"]["children"]]
                    if aggregation.fits(children, confirmed=initial["aggregate"]):
                        aggregation.queue_deferred_update(key, member, predecessor)
                        return True
                elif pending and pending["kind"] == ContextKind.MEMBER_UPDATE:
                    # The message with the picture is tried again, and an earlier change waits for it.
                    aggregation.queue_deferred_update(key, member, predecessor)
                    return True
            aggregation.drop_file(member, previous)
            member.pop("media", None)
            old_id = None
            canonical_old_id = None
            if log and not log.aggregate:
                canonical_old_id = utils.message_id_str_to_id(utils.TgChatMsgIDStr(log.master_msg_id))
                if log.msg_type == msg.type.name:
                    old_id = utils.message_id_str_to_id(utils.TgChatMsgIDStr(log.master_msg_id_alt or log.master_msg_id))
                msg.vendor_specific = msg.vendor_specific or {}
                msg.vendor_specific['_sender_bot_id'] = log.sender_bot_id
            with aggregation.source_delivery(key, member,
                    old_container_id=log.master_msg_id if log and log.aggregate else None,
                    old_message_id=canonical_old_id, predecessor=predecessor):
                self.dispatch_message(msg, msg_template, old_id, key[1],
                                      int(key[2]) if key[2] is not None else None, silent)
            return True

    def dispatch_message(self, msg: Message, msg_template: str,
                         old_msg_id: Optional[OldMsgID],
                         tg_dest: TelegramChatID,
                         thread_id: Optional[TelegramTopicID],
                         silent: bool = False,
                         dedupe_key: Optional[Tuple[str, str]] = None,
                         database_old_msg_id: Optional[OldMsgID] = None,
                         target_msg_id_override: Optional[TelegramMessageID] = None):
        source_time = self._source_time(msg)
        if source_time:
            msg_template = DatedHeader(
                msg_template, utils.format_message_time(source_time, self.flag.timezone, date=True))
        # A new bot reply can still update an existing canonical database row.
        # Keep that ID distinct from the Telegram edit ID, across all media
        # helpers, without sharing mutable state between concurrent callbacks.
        token = self._database_log_target.set(database_old_msg_id)
        try:
            return self._dispatch_message(
                msg, msg_template, old_msg_id, tg_dest, thread_id, silent,
                dedupe_key, database_old_msg_id, target_msg_id_override,
            )
        finally:
            self._database_log_target.reset(token)

    def _dispatch_message(self, msg: Message, msg_template: str,
                          old_msg_id: Optional[OldMsgID],
                          tg_dest: TelegramChatID,
                          thread_id: Optional[TelegramTopicID],
                          silent: bool = False,
                          dedupe_key: Optional[Tuple[str, str]] = None,
                          database_old_msg_id: Optional[OldMsgID] = None,
                          target_msg_id_override: Optional[TelegramMessageID] = None):
        """Dispatch with header, destination and Telegram message ID and destinations."""

        xid = msg.uid

        # When targeting a message (reply to)
        target_msg_id = target_msg_id_override
        if target_msg_id is None and isinstance(msg.target, Message):
            self.logger.debug("[%s] Message is replying to %s.", msg.uid, msg.target)
            target_msg_id = self._resolve_reply_target(
                msg.uid, msg.target, str(utils.chat_id_to_str(chat=msg.target.chat)), str(msg.target.uid),
                tg_dest, thread_id)
        elif (self.flag("wechat_quote_reply") and target_msg_id is None and old_msg_id is None
                and not msg.edit and msg.type == MsgType.Text):
            target_msg_id = self._wechat_quote_target(msg, tg_dest, thread_id)

        # Generate basic reply markup
        commands: Optional[List[MessageCommand]] = None
        reply_markup: Optional[InlineKeyboardMarkup] = None

        if msg.commands:
            commands = msg.commands
            buttons = []
            for idx, i in enumerate(commands):
                buttons.append([InlineKeyboardButton(i.name, callback_data=str(idx))])
            reply_markup = InlineKeyboardMarkup(buttons)

        reactions = self.build_reactions_footer(msg.reactions)

        msg.text = msg.text or ""
        on_db_complete = None
        if dedupe_key is not None:
            on_db_complete = lambda: self._release_pending_slave_message(dedupe_key)

        sticker = (msg.vendor_specific or {}).get(qq_sticker.STICKER_KEY)
        if sticker:
            sticker["reply_markup"] = self.build_chat_info_inline_keyboard(msg, msg_template, reactions, reply_markup)

        # Type dispatching
        tg_msg: telegram.Message | None
        if msg.type == MsgType.Text:
            tg_msg = self.slave_message_text(msg, tg_dest, thread_id, msg_template, reactions, old_msg_id, target_msg_id,
                                             reply_markup, silent, on_db_complete=on_db_complete)
        elif msg.type == MsgType.Link:
            tg_msg = self.slave_message_link(msg, tg_dest, thread_id, msg_template, reactions, old_msg_id, target_msg_id,
                                             reply_markup, silent, on_db_complete=on_db_complete)
        elif msg.type == MsgType.Sticker:
            tg_msg = self.slave_message_sticker(msg, tg_dest, thread_id, msg_template, reactions, old_msg_id, target_msg_id,
                                                reply_markup, silent, on_db_complete=on_db_complete)
        elif msg.type == MsgType.Image:
            if self.flag("send_image_as_file"):
                tg_msg = self.slave_message_file(msg, tg_dest, thread_id, msg_template, reactions, old_msg_id, target_msg_id,
                                                 reply_markup, silent, on_db_complete=on_db_complete)
            else:
                tg_msg = self.slave_message_image(msg, tg_dest, thread_id, msg_template, reactions, old_msg_id, target_msg_id,
                                                  reply_markup, silent, on_db_complete=on_db_complete)
        elif msg.type == MsgType.Animation:
            tg_msg = self.slave_message_animation(msg, tg_dest, thread_id, msg_template, reactions, old_msg_id, target_msg_id,
                                                  reply_markup, silent, on_db_complete=on_db_complete)
        elif msg.type == MsgType.File:
            tg_msg = self.slave_message_file(msg, tg_dest, thread_id, msg_template, reactions, old_msg_id, target_msg_id,
                                             reply_markup, silent, on_db_complete=on_db_complete)
        elif msg.type == MsgType.Voice:
            tg_msg = self.slave_message_voice(msg, tg_dest, thread_id, msg_template, reactions, old_msg_id, target_msg_id,
                                              reply_markup, silent, on_db_complete=on_db_complete)
        elif msg.type == MsgType.Location:
            tg_msg = self.slave_message_location(msg, tg_dest, thread_id, msg_template, reactions, old_msg_id, target_msg_id,
                                                 reply_markup, silent, on_db_complete=on_db_complete)
        elif msg.type == MsgType.Video:
            tg_msg = self.slave_message_video(msg, tg_dest, thread_id, msg_template, reactions, old_msg_id, target_msg_id,
                                              reply_markup, silent, on_db_complete=on_db_complete)
        elif msg.type == MsgType.Status:
            # Status messages are not to be recorded in databases
            self._release_pending_slave_message(dedupe_key)
            return self.slave_message_status(msg, tg_dest, thread_id)
        elif msg.type == MsgType.Unsupported:
            tg_msg = self.slave_message_unsupported(msg, tg_dest, thread_id, msg_template, reactions, old_msg_id,
                                                    target_msg_id, reply_markup, silent, on_db_complete=on_db_complete)
        else:
            self.bot.send_chat_action(tg_dest, ChatAction.TYPING, message_thread_id=thread_id)
            tg_msg = self.bot.send_message(tg_dest, prefix=msg_template, suffix=reactions,
                                           disable_notification=silent,
                                           message_thread_id=thread_id,
                                           text=self._('Unknown type of message "{0}". (UT01)')
                                           .format(msg.type.name),
                                           **self._make_send_kwargs(msg, old_msg_id, on_complete=on_db_complete))

        if tg_msg and commands and self.bot.live_aggregation._source_delivery.get() is None:
            self.channel.commands.register_command(tg_msg, ETMCommandMsgStorage(
                commands, coordinator.get_module_by_id(msg.author.module_id), msg_template, msg.text
            ))

        if tg_msg is None:
            self.logger.warning("[%s] Message sending returned None, skipping database logging. "
                               "This may happen during shutdown or when Telegram API is unavailable.", xid)
            self._release_pending_slave_message(dedupe_key)
            return

        if hasattr(tg_msg, '_queued_execution_pending') and tg_msg._queued_execution_pending:
            self.logger.debug("[%s] Message execution is queued (task_id: %s), deferring database logging.",
                              xid, getattr(tg_msg, 'task_id', 'unknown'))

            if not hasattr(tg_msg, 'task_id'):
                self.logger.warning("[%s] Queued message missing task_id, cannot track database update", xid)
                self._release_pending_slave_message(dedupe_key)
        elif not getattr(tg_msg, 'durable_db_logged', False):
            # Normal (blocking) execution: send already succeeded, then
            # write the DB mapping once. DB failures are logged only.
            self.logger.debug("[%s] Message is sent to the user with telegram message id %s.%s.",
                              xid, tg_msg.chat.id, tg_msg.message_id)

            etm_msg = ETMMsg.from_efbmsg(msg, self.chat_manager)

            sender_bot_id = getattr(tg_msg, 'sender_bot_id', None)

            self.bot.write_db_mapping(
                etm_msg, tg_msg, database_old_msg_id or old_msg_id,
                sender_bot_id=sender_bot_id, on_complete=on_db_complete,
            )

    def get_slave_msg_dest(self, msg: Message) -> Tuple[str, Tuple[Optional[TelegramChatID], Optional[TelegramTopicID]]]:
        with self.channel.chat_binding._topic_mutex:
            return self._get_slave_msg_dest(msg)

    def _get_slave_msg_dest(self, msg: Message) -> Tuple[str, Tuple[Optional[TelegramChatID], Optional[TelegramTopicID]]]:
        """Get the Telegram destination of a message with its header.

        Returns:
            msg_template (str): header of the message.
            (Optional[TelegramChatID], Optional[TelegramTopicID]): Telegram destination chat ID and thread ID, None if muted.
        """
        xid = msg.uid
        chat = self.chat_manager.update_chat_obj(msg.chat)
        self.channel.chat_binding.sync_chat_title(chat)
        self.channel.chat_binding.sync_chat_photo(chat)
        msg.chat = chat
        msg.author = self.chat_manager.get_or_enrol_member(msg.chat, msg.author)

        chat_uid = utils.chat_id_to_str(chat=msg.chat)
        with self._timed_phase(xid, "Destination chat association lookup"):
            tg_chats = self.db.get_chat_assoc(slave_uid=chat_uid)
        tg_chat = None
        tg_dest: Optional[TelegramChatID] = None
        thread_id: Optional[TelegramTopicID] = None

        if tg_chats:
            tg_chat = tg_chats[0]
        self.logger.debug("[%s] The message should deliver to %s", xid, tg_chat)

        singly_linked = True
        if tg_chat:
            slaves = self.db.get_chat_assoc(master_uid=tg_chat)
            if slaves and len(slaves) > 1:
                singly_linked = False
                self.logger.debug("[%s] Sender is linked with other chats in a Telegram group.", xid)
        self.logger.debug("[%s] Message is in chat %s", xid, msg.chat)

        # Generate chat text template & Decide type target
        tg_dest = TelegramChatID(self.channel.config['admins'][0])

        if tg_chat:
            tg_dest = TelegramChatID(int(utils.chat_id_str_to_id(tg_chat)[1]))
        topic_group_to_use = utils.topic_forum_for(
            self.channel.topic_group, chat_uid, utils.chat_type_of(chat), self.db)
        if topic_group_to_use:
            if not isinstance(chat, SystemChat):
                if not tg_chat:
                    tg_dest = TelegramChatID(topic_group_to_use)
                if self._get_master_chat_is_forum(xid, tg_dest):
                    with self._timed_phase(xid, f"Topic thread lookup for Telegram chat {tg_dest}"):
                        existing_thread_id = self.db.get_topic_thread_id(
                            slave_uid=chat_uid,
                            topic_chat_id=tg_dest,
                        )
                    self.logger.debug(
                        "[%s] Topic thread lookup for Telegram chat %s returned existing_thread_id=%s.",
                        xid,
                        tg_dest,
                        existing_thread_id,
                    )
                    with self._timed_phase(xid, f"Topic creation/resolution for Telegram chat {tg_dest}"):
                        thread_id = self.channel.chat_binding.create_topic(
                            slave_uid=chat_uid,
                            telegram_chat_id=tg_dest,
                        )
                    self.logger.debug(
                        "[%s] Topic creation/resolution for Telegram chat %s returned thread_id=%s.",
                        xid,
                        tg_dest,
                        thread_id,
                    )
                    if thread_id is not None and existing_thread_id is None:
                        msg.vendor_specific = msg.vendor_specific or {}
                        msg.vendor_specific['_force_send_mode'] = 'blocking'

        if not tg_chat:
            singly_linked = False
        if thread_id:
            singly_linked = True

        msg_template = self.generate_message_template(msg, singly_linked)
        self.logger.debug("[%s] Message is sent to Telegram chat %s, with header \"%s\".",
                          xid, tg_dest, msg_template)

        if self.chat_dest_cache.get(str(tg_dest)) != chat_uid:
            self.chat_dest_cache.remove(str(tg_dest))

        return msg_template, (tg_dest, thread_id)


    def _resolve_reply_target(self, xid, target, origin_uid: str, source_id: str,
                              tg_dest: TelegramChatID,
                              thread_id: TelegramTopicID | None) -> TelegramMessageID | None:
        """Find the Telegram message in the destination that shows a source message, to reply to it."""
        resolved = self.db.resolve_source_member(origin_uid, source_id, str(tg_dest),
                                                 str(thread_id) if thread_id is not None else None)
        log = resolved[0] if resolved else None
        if not log:
            self.logger.debug("[%s] Target message %s is not found in database.", xid, target)
            return None
        self.logger.debug("[%s] Target message has database entry: %s.", xid, log)
        target_msg = utils.message_id_str_to_id(utils.TgChatMsgIDStr(log.master_msg_id))
        if not target_msg or target_msg[0] != int(tg_dest):
            self.logger.error('[%s] Trying to reply to a message not from this chat. '
                              'Message destination: %s. Target message: %s.',
                              xid, tg_dest, target_msg)
            return None
        return target_msg[1]

    QUOTE_LOOKUP_WINDOW = datetime.timedelta(hours=48)

    def _wechat_quote_target(self, msg: Message, tg_dest: TelegramChatID,
                             thread_id: TelegramTopicID | None) -> TelegramMessageID | None:
        """The Telegram message to reply to for a WeChat quote, if exactly one recent message matches it."""
        quote = utils.parse_wechat_quote(msg.text or "")
        if quote is None or not quote.body:
            return None
        candidates = self.db.find_quote_sources(
            utils.chat_id_to_str(chat=msg.chat), tg_dest, quote.body,
            datetime.datetime.now() - self.QUOTE_LOOKUP_WINDOW)
        if len(candidates) > 1 and quote.sender:
            members = {utils.chat_id_to_str(chat=member): member for member in getattr(msg.chat, "members", [])}
            candidates = [candidate for candidate in candidates
                          if quote.sender in self._quote_author_names(candidate, members)]
        if len(candidates) != 1:
            self.logger.debug("[%s] Quote matches %d messages, not replying.", msg.uid, len(candidates))
            return None
        origin_uid, source_id = candidates[0][:2]
        try:
            return self._resolve_reply_target(msg.uid, f"quoted {source_id}", origin_uid, source_id, tg_dest, thread_id)
        except ValueError:
            self.logger.debug("[%s] Quoted message %s has several effective outputs, not replying.", msg.uid, source_id)
            return None

    @staticmethod
    def _quote_author_names(candidate: tuple, members: dict) -> set:
        """Names the author of a quoted message can be shown under."""
        _origin_uid, _source_id, author_uid, author_name = candidate
        if author_name is not None:
            return {author_name}
        member = members.get(author_uid)
        if member is None:
            return set()
        return {name for name in (member.name, member.alias, member.long_name) if name}

    def html_substitutions(self, msg: Message, wechat_quote: bool = False) -> str:
        """Build a Telegram-flavored HTML string for message text substitutions.

        With ``wechat_quote``, a quote block at the start of the text is shown as a collapsible quote.
        """
        text = msg.text
        plain = self._html_span(msg, 0, None)
        if not wechat_quote or not text or len(plain) >= telegram.constants.MessageLimit.MAX_TEXT_LENGTH:
            return plain
        quote = utils.parse_wechat_quote(text)
        # A mention that starts in the quote and ends outside it cannot be nested in the quote tag.
        if quote is None or any(start < quote.end and (start < 1 or end > quote.content_end)
                                for start, end in (msg.substitutions or {})):
            return plain
        return (f"<blockquote expandable>{self._html_span(msg, 1, quote.content_end)}</blockquote>\n"
                + self._html_span(msg, quote.end, None))

    def _html_span(self, msg: Message, start: int, end: int | None) -> str:
        text = msg.text
        emoji = body_custom_emoji(msg)
        if msg.substitutions or emoji:
            substitutions: Mapping[tuple[int, int], Chat | ChatMember] = msg.substitutions or {}
            ranges = sorted(key for key in {*substitutions, *emoji}
                            if key[0] >= start and (end is None or key[1] <= end))
            t = ""
            prev = start
            for i in ranges:
                t += html.escape(text[prev:i[0]])
                sub_chat = substitutions.get(i)
                if sub_chat is None:
                    t += custom_emoji_tag(emoji[i], text[i[0]:i[1]])
                elif isinstance(sub_chat, SelfChatMember) or (isinstance(sub_chat, Chat) and sub_chat.has_self):
                    t += f'<a href="tg://user?id={self.channel.config["admins"][0]}">'
                    t += html.escape(text[i[0]:i[1]])
                    t += "</a>"
                else:
                    t += '<code>'
                    t += html.escape(text[i[0]:i[1]])
                    t += '</code>'
                prev = i[1]
            t += html.escape(text[prev:end])
            return t
        elif text:
            return html.escape(text[start:end])
        return text

    def _make_send_kwargs(self, msg: Message,
                          old_msg_id: Optional[OldMsgID] = None,
                          *,
                          mode: Optional[str] = None,
                          on_complete: object = _NO_DB_CALLBACK) -> dict:
        if mode is not None:
            send_mode = mode
        else:
            force_send_mode = (msg.vendor_specific or {}).get('_force_send_mode')
            if force_send_mode in {'blocking', 'eventual'}:
                send_mode = force_send_mode
            elif old_msg_id is not None or msg.commands:
                send_mode = 'blocking'
            elif (qq_sticker.is_marked(msg) or qq_sticker.STICKER_KEY in (msg.vendor_specific or {})
                    or (msg.type in (MsgType.File, MsgType.Video) and media_size(msg.file) >= self.LOW_FILE_BYTES)):
                send_mode = 'low'
            else:
                send_mode = 'eventual'
        kwargs: dict[str, object] = {
            '_send_mode': send_mode,
            '_slave_id': utils.chat_id_to_str(chat=msg.chat),
        }
        # A send with a fixed mode is a notice in place of the picture, not the picture.
        sticker = (msg.vendor_specific or {}).get(qq_sticker.STICKER_KEY) if mode is None else None
        if sticker is not None:
            kwargs[qq_sticker.STICKER_KEY] = sticker
        if on_complete is not self._NO_DB_CALLBACK:
            db_on_complete = cast(Optional[Callable[[], None]], on_complete)
            kwargs['_queued_db_log_context'] = QueuedDbLogContext(
                ETMMsg.from_efbmsg(msg, self.chat_manager),
                self._database_log_target.get() or old_msg_id,
                db_on_complete,
            )
        return kwargs

    @classmethod
    def _remote_image_url(cls, msg: Message) -> Optional[str]:
        url = (msg.vendor_specific or {}).get(cls.REMOTE_IMAGE_URL_VENDOR_KEY)
        if not isinstance(url, str):
            return None
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            return url
        return None

    @staticmethod
    def _remote_image_filename(msg: Message, remote_image_url: str) -> str:
        if msg.filename:
            return msg.filename
        parsed = urllib.parse.urlparse(remote_image_url)
        parsed_path = parsed.path
        if parsed.params:
            parsed_path = f"{parsed_path};{parsed.params}"
        return urllib.parse.unquote(os.path.basename(parsed_path)) or "image"

    def _remote_image_placeholder(self) -> IO[bytes]:
        placeholder = tempfile.NamedTemporaryFile(
            suffix=".png",
            dir=utils.ExperimentalFlagsManager.get_temp_dir(self.channel),
        )
        Image.new("RGB", (64, 64), (245, 245, 245)).save(placeholder, "PNG")
        placeholder.seek(0)
        return placeholder

    def _send_remote_image_placeholder(self, tg_dest: TelegramChatID,
                                       thread_id: Optional[TelegramTopicID],
                                       msg_template: str,
                                       reactions: str,
                                       text: str,
                                       target_msg_id: Optional[TelegramMessageID],
                                       reply_markup: Optional[ReplyMarkup],
                                       silent: bool,
                                       *,
                                       msg: Message,
                                       on_db_complete: Optional[Callable[[], None]] = None,
                                       as_document: bool = False) -> telegram.Message:
        placeholder = self._remote_image_placeholder()
        filename = "remote-image-placeholder.png"
        try:
            file = self.process_file_obj(placeholder, placeholder.name, filename)
            if as_document:
                return self.bot.send_document(tg_dest, file, prefix=msg_template, suffix=reactions,
                                              caption=text, parse_mode="HTML", filename=filename,
                                              reply_to_message_id=target_msg_id,
                                              message_thread_id=thread_id,
                                              reply_markup=reply_markup,
                                              disable_notification=silent,
                                              **self._make_send_kwargs(
                                                  msg, mode='blocking', on_complete=on_db_complete,
                                              ))
            return self.bot.send_photo(tg_dest, file, prefix=msg_template, suffix=reactions,
                                       caption=text, parse_mode="HTML",
                                       reply_to_message_id=target_msg_id,
                                       message_thread_id=thread_id,
                                       reply_markup=reply_markup,
                                       disable_notification=silent,
                                       **self._make_send_kwargs(
                                           msg, mode='blocking', on_complete=on_db_complete,
                                       ))
        finally:
            placeholder.close()
            self._cleanup_pending_local_api_files()

    def slave_message_text(self, msg: Message, tg_dest: TelegramChatID,
                           thread_id: Optional[TelegramTopicID], msg_template: str, reactions: str,
                           old_msg_id: Optional[OldMsgID] = None,
                           target_msg_id: Optional[TelegramMessageID] = None,
                           reply_markup: Optional[ReplyMarkup] = None,
                           silent: bool = False,
                           on_db_complete: Optional[Callable[[], None]] = None) -> telegram.Message:
        """
        Send message as text to Telegram.

        Args:
            msg (Message): Message
            tg_dest (TelegramChatID): Telegram Chat ID
            thread_id (Optional[TelegramTopicID]): Telegram Thread ID
            msg_template: Header of the message
            reactions: Footer of the message
            old_msg_id: Telegram message ID to edit
            target_msg_id: Telegram message ID to reply to
            reply_markup: Reply markup to be added to the message
            silent: Silent notification of the message when sending
        Returns:
            The telegram bot message object sent
        """
        self.logger.debug("[%s] Sending as a text message.", msg.uid)
        self.bot.send_chat_action(tg_dest, ChatAction.TYPING, message_thread_id=thread_id)

        text = self.html_substitutions(msg, wechat_quote=self.flag("wechat_quote_reply"))

        _sender_bot_id = (msg.vendor_specific or {}).get('_sender_bot_id')

        if not old_msg_id:
            reply_kwargs: dict[str, object] = {}
            if target_msg_id is not None:
                # A reply target deleted in Telegram must not lose the text.
                reply_kwargs['allow_sending_without_reply'] = True
            tg_msg = self.bot.send_message(tg_dest,
                                           text=text, prefix=msg_template, suffix=reactions,
                                           parse_mode='HTML',
                                           reply_to_message_id=target_msg_id,
                                           message_thread_id=thread_id,
                                           reply_markup=reply_markup,
                                           disable_notification=silent,
                                           **reply_kwargs,
                                           **self._make_send_kwargs(msg, old_msg_id, on_complete=on_db_complete))
        else:
            # Cannot change reply_to_message_id when editing a message
            edit_kwargs = dict(chat_id=old_msg_id[0],
                               message_id=old_msg_id[1],
                               text=text, prefix=msg_template, suffix=reactions,
                               parse_mode='HTML',
                               reply_markup=reply_markup)
            if _sender_bot_id:
                edit_kwargs['_sender_bot_id'] = _sender_bot_id
            tg_msg = self.bot.edit_message_text(**edit_kwargs)

        self.logger.debug("[%s] Processed and sent as text message", msg.uid)
        return tg_msg

    def slave_message_link(self, msg: Message, tg_dest: TelegramChatID,
                           thread_id: Optional[TelegramTopicID], msg_template: str, reactions: str,
                           old_msg_id: Optional[OldMsgID] = None,
                           target_msg_id: Optional[TelegramMessageID] = None,
                           reply_markup: Optional[ReplyMarkup] = None,
                           silent: bool = False,
                           on_db_complete: Optional[Callable[[], None]] = None) -> telegram.Message:
        self.bot.send_chat_action(tg_dest, ChatAction.TYPING, message_thread_id=thread_id)

        assert isinstance(msg.attributes, LinkAttribute)
        text = link_text(msg.attributes, self.html_substitutions(msg), as_html=True)
        if old_msg_id:
            _sender_bot_id = (msg.vendor_specific or {}).get('_sender_bot_id')
            edit_kwargs = dict(text=text, chat_id=old_msg_id[0], message_id=old_msg_id[1],
                               prefix=msg_template, suffix=reactions, parse_mode='HTML',
                               reply_markup=reply_markup)
            if _sender_bot_id:
                edit_kwargs['_sender_bot_id'] = _sender_bot_id
            return self.bot.edit_message_text(**edit_kwargs)
        else:
            return self.bot.send_message(chat_id=tg_dest,
                                         text=text,
                                         prefix=msg_template, suffix=reactions,
                                         parse_mode="HTML",
                                         reply_to_message_id=target_msg_id,
                                         message_thread_id=thread_id,
                                         reply_markup=reply_markup,
                                         disable_notification=silent,
                                         **self._make_send_kwargs(msg, old_msg_id, on_complete=on_db_complete))

    # Parameters to decide when to pictures as files
    IMG_MAX_SIZE = 1200
    """Threshold of dimension of the longer side to send as file, used along with IMG_SIZE_RATIO."""
    IMG_SIZE_RATIO = 3.5
    """Threshold of aspect ratio (longer side to shorter side) to send as file, used along with IMG_SIZE_RATIO."""
    IMG_SIZE_MAX_RATIO = 10
    """Threshold of aspect ratio (longer side to shorter side) to send as file, used alone."""
    IMG_MAX_SIDES = 10_000
    """Telegram refuses a photo whose width and height add up to more."""
    MIN_INNER_ANIMATION_SIZE = 10 * 1024
    """Telegram refuses a message that shows a smaller GIF inside its text as an animation, but not as a file."""
    MAX_INNER_ANIMATION_SIZE = 10 * 1024 * 1024
    """The same goes for a larger GIF, which Telegram does not turn into a video."""

    def _too_large_for_photo(self, msg: Message) -> bool:
        # Long and thin pictures cannot be read in the size that Telegram gives photos
        # Code adopted from wolfsilver's fork:
        # https://github.com/wolfsilver/efb-telegram-master/blob/99668b60f7ff7b6363dfc87751a18281d9a74a09/efb_telegram_master/slave_message.py#L142-L163
        #
        # Rules:
        # 1. If the picture is large and thin --
        #        longer side is greater than IMG_MAX_SIZE, and
        #        aspect ratio (longer to shorter side ratio) is greater than IMG_SIZE_RATIO,
        #    send as file.
        # 2. If the picture is too thin -- aspect ratio grater than IMG_SIZE_MAX_RATIO, send as file.
        # 3. If the file or its sides are larger than Telegram takes as a photo, send a smaller copy as a photo,
        #    or the picture as file if that copy cannot be made (see _with_smaller_picture).
        size = 1, 1  # Of a picture that has only a file object or cannot be properly identified.
        if msg.path is not None:
            try:
                size = Image.open(msg.path).size
            except Image.DecompressionBombError:
                return True
            except OSError:
                pass
        ratio = max(size) / min(size)
        return (ratio >= self.IMG_SIZE_MAX_RATIO or (max(size) > self.IMG_MAX_SIZE and ratio > self.IMG_SIZE_RATIO)
                or media_size(msg.file) > telegram.constants.FileSizeLimit.PHOTOSIZE_UPLOAD
                or sum(size) > self.IMG_MAX_SIDES)

    def _with_smaller_picture(self, msg: Message) -> Message:
        """The message with a smaller copy of its picture, if Telegram does not take the picture itself as a photo."""
        if (msg.type != MsgType.Image or not msg.file or self.flag("send_image_as_file") or qq_sticker.is_marked(msg)
                or not self._too_large_for_photo(msg)):
            return msg
        photo = utils.smaller_photo(msg.file)
        if photo is None:
            return msg
        smaller = ETMMsg.from_efbmsg(msg, self.chat_manager)
        smaller.file, smaller.path, smaller.filename = cast(BinaryIO, photo), photo.name, os.path.basename(photo.name)
        if self._too_large_for_photo(smaller):  # Long and thin, maybe only since its sides were rounded.
            photo.close()
            return msg
        msg.file.close()
        return smaller

    def slave_message_image(self, msg: Message, tg_dest: TelegramChatID,
                            thread_id: Optional[TelegramTopicID], msg_template: str, reactions: str,
                            old_msg_id: Optional[OldMsgID] = None,
                            target_msg_id: Optional[TelegramMessageID] = None,
                            reply_markup: Optional[ReplyMarkup] = None,
                            silent: bool = False,
                            on_db_complete: Optional[Callable[[], None]] = None) -> telegram.Message | None:
        remote_image_url = self._remote_image_url(msg)
        if not remote_image_url:
            assert msg.file or (old_msg_id and not msg.edit_media)  # An edit of the text alone needs no file.
        if not self._is_picture_fill(msg):
            self.bot.send_chat_action(tg_dest, ChatAction.UPLOAD_PHOTO, message_thread_id=thread_id)
        self.logger.debug("[%s] Message is of %s type; Path: %s; MIME: %s", msg.uid, msg.type, msg.path, msg.mime)
        if msg.path:
            self.logger.debug("[%s] Size of %s is %s.", msg.uid, msg.path, media_size(msg.path))

        if msg.text:
            text = self.html_substitutions(msg)
        elif msg_template:
            text = utils.media_prompt("picture", self.flag("default_media_prompt"), self._)
        else:
            text = ""

        if remote_image_url:
            if old_msg_id:
                try:
                    edit_kwargs = self._get_edit_kwargs(msg)
                    if msg.edit_media:
                        res = self._edit_media(msg, old_msg_id, lambda: InputMediaPhoto(remote_image_url),
                                               reply_markup, edit_kwargs)
                        if not text:
                            return res
                    return self.bot.edit_message_caption(chat_id=old_msg_id[0], message_id=old_msg_id[1],
                                                         reply_markup=reply_markup,
                                                         prefix=msg_template, suffix=reactions, caption=text,
                                                         parse_mode="HTML", **edit_kwargs)
                except telegram.error.BadRequest as e:
                    if (msg.vendor_specific or {}).get('_edit_in_place'):
                        self.logger.warning("[%s] Failed to edit remote image/caption in place (BadRequest: %s). "
                                            "Nothing is sent.", msg.uid, e)
                        return None
                    self.logger.warning("[%s] Failed to edit remote image/caption (BadRequest: %s). "
                                        "Sending new message instead.", msg.uid, e)
                    if old_msg_id[0] == tg_dest:
                        target_msg_id = target_msg_id or old_msg_id[1]

            try:
                return self.bot.send_photo(tg_dest, remote_image_url, prefix=msg_template, suffix=reactions,
                                           caption=text, parse_mode="HTML",
                                           reply_to_message_id=target_msg_id,
                                           message_thread_id=thread_id,
                                           reply_markup=reply_markup,
                                           disable_notification=silent,
                                           _fallback_to_document=False,
                                           **self._make_send_kwargs(
                                               msg, mode='blocking', on_complete=on_db_complete,
                                           ))
            except telegram.error.BadRequest as e:
                self.logger.warning('[%s] Failed to send remote image URL, sending editable placeholder. Reason: %s',
                                    msg.uid, e)
                return self._send_remote_image_placeholder(tg_dest, thread_id, msg_template, reactions, text,
                                                           target_msg_id, reply_markup, silent,
                                                           msg=msg, on_db_complete=on_db_complete)

        msg_file = msg.file
        try:
            send_as_file = self._too_large_for_photo(msg)
            file_too_large = self.check_file_size(msg_file)
            edit_media = msg.edit_media
            if file_too_large:
                if old_msg_id:
                    if msg.edit_media:
                        edit_media = False
                    if (msg.vendor_specific or {}).get('_edit_in_place'):
                        self.logger.warning("[%s] %s Nothing is sent to the old chat.", msg.uid, file_too_large)
                    else:
                        self.bot.send_message(chat_id=old_msg_id[0], reply_to_message_id=old_msg_id[1], text=file_too_large)
                else:
                    message = self.bot.send_message(chat_id=tg_dest, reply_to_message_id=target_msg_id,
                                                    message_thread_id=thread_id, text=text,
                                                    parse_mode="HTML", reply_markup=reply_markup, disable_notification=silent,
                                                    prefix=msg_template, suffix=reactions,
                                                    **self._make_send_kwargs(
                                                        msg, mode='blocking', on_complete=on_db_complete,
                                                    ))
                    sync_reply_text(self.bot, message, file_too_large, quote=True)
                    return message

            if old_msg_id:
                try:
                    edit_kwargs = self._get_edit_kwargs(msg)
                    if edit_media:
                        def get_media(**caption) -> InputMedia:
                            assert msg_file and msg.path
                            msg_file.seek(0)
                            file = self.process_file_obj(msg_file, msg.path, msg.filename)
                            return InputMediaDocument(file, **caption) if send_as_file else InputMediaPhoto(file, **caption)

                        res = self._edit_media(msg, old_msg_id, get_media, reply_markup, edit_kwargs,
                                               self.bot._affix_queued_content(text, msg_template, reactions, "HTML"))
                        if not text or self._is_picture_fill(msg):
                            return res
                    return self.bot.edit_message_caption(chat_id=old_msg_id[0], message_id=old_msg_id[1],
                                                         reply_markup=reply_markup,
                                                         prefix=msg_template, suffix=reactions, caption=text, parse_mode="HTML",
                                                         **edit_kwargs)
                except telegram.error.BadRequest as e:
                    if (msg.vendor_specific or {}).get('_edit_in_place'):
                        self.logger.warning("[%s] Failed to edit media/caption in place (BadRequest: %s). "
                                            "Nothing is sent.", msg.uid, e)
                        return None
                    if not msg_file or msg_file.closed:
                        raise
                    self.logger.warning("[%s] Failed to edit media/caption (BadRequest: %s). Sending new message instead.", msg.uid, e)
                    if old_msg_id[0] == tg_dest:
                        target_msg_id = target_msg_id or old_msg_id[1]
                    msg_file.seek(0)

            assert msg_file
            if send_as_file:
                assert msg.path
                file = self.process_file_obj(msg_file, msg.path, msg.filename)
                return self.bot.send_document(tg_dest, file, prefix=msg_template, suffix=reactions,
                                              caption=text, parse_mode="HTML", filename=msg.filename,
                                              reply_to_message_id=target_msg_id,
                                              message_thread_id=thread_id,
                                              reply_markup=reply_markup,
                                              disable_notification=silent,
                                              **self._make_send_kwargs(msg, old_msg_id, on_complete=on_db_complete))
            else:
                try:
                    assert msg.path
                    file = self.process_file_obj(msg_file, msg.path, msg.filename)
                    return self.bot.send_photo(tg_dest, file, prefix=msg_template, suffix=reactions,
                                               caption=text, parse_mode="HTML",
                                               reply_to_message_id=target_msg_id,
                                               message_thread_id=thread_id,
                                               reply_markup=reply_markup,
                                               disable_notification=silent,
                                               **self._make_send_kwargs(msg, old_msg_id, on_complete=on_db_complete))
                except telegram.error.BadRequest as e:
                    self.logger.error('[%s] Failed to send it as image, sending as document. Reason: %s',
                                      msg.uid, e)
                    assert msg.path
                    msg_file.seek(0)
                    file = self.process_file_obj(msg_file, msg.path, msg.filename)
                    return self.bot.send_document(tg_dest, file, prefix=msg_template, suffix=reactions,
                                                  caption=text, parse_mode="HTML", filename=msg.filename,
                                                  reply_to_message_id=target_msg_id,
                                                  message_thread_id=thread_id,
                                                  reply_markup=reply_markup,
                                                  disable_notification=silent,
                                                  **self._make_send_kwargs(msg, old_msg_id, on_complete=on_db_complete))
        finally:
            if msg_file:
                msg_file.close()
            self._cleanup_pending_local_api_files()

    def slave_message_animation(self, msg: Message, tg_dest: TelegramChatID,
                                thread_id: Optional[TelegramTopicID], msg_template: str, reactions: str,
                                old_msg_id: Optional[OldMsgID] = None,
                                target_msg_id: Optional[TelegramMessageID] = None,
                                reply_markup: Optional[ReplyMarkup] = None,
                                silent: Optional[bool] = None,
                                on_db_complete: Optional[Callable[[], None]] = None) -> telegram.Message | None:
        if not self._is_picture_fill(msg):
            self.bot.send_chat_action(tg_dest, ChatAction.UPLOAD_PHOTO, message_thread_id=thread_id)

        self.logger.debug("[%s] Message is an Animation; Path: %s; MIME: %s", msg.uid, msg.path, msg.mime)
        if msg.path:
            self.logger.debug("[%s] Size of %s is %s.", msg.uid, msg.path, media_size(msg.path))

        if msg.text:
            text = self.html_substitutions(msg)
        else:
            text = ""

        try:
            file_too_large = self.check_file_size(msg.file)
            edit_media = msg.edit_media
            if file_too_large:
                if old_msg_id:
                    if msg.edit_media:
                        edit_media = False
                    if (msg.vendor_specific or {}).get('_edit_in_place'):
                        self.logger.warning("[%s] %s Nothing is sent to the old chat.", msg.uid, file_too_large)
                    else:
                        self.bot.send_message(chat_id=old_msg_id[0], reply_to_message_id=old_msg_id[1], text=file_too_large)
                else:
                    message = self.bot.send_message(chat_id=tg_dest, reply_to_message_id=target_msg_id,
                                                    message_thread_id=thread_id, text=text,
                                                    parse_mode="HTML", reply_markup=reply_markup,
                                                    disable_notification=silent,
                                                    prefix=msg_template, suffix=reactions,
                                                    **self._make_send_kwargs(
                                                        msg, mode='blocking', on_complete=on_db_complete,
                                                    ))
                    sync_reply_text(self.bot, message, file_too_large, quote=True)
                    return message

            if old_msg_id:
                edit_kwargs = self._get_edit_kwargs(msg)
                try:
                    if edit_media:
                        def get_media(**caption) -> InputMedia:
                            assert msg.file and msg.path
                            msg.file.seek(0)
                            return InputMediaAnimation(self.process_file_obj(msg.file, msg.path, msg.filename), **caption)

                        res = self._edit_media(msg, old_msg_id, get_media, reply_markup, edit_kwargs,
                                               self.bot._affix_queued_content(text, msg_template, reactions, "HTML"))
                        if not (text or msg_template or reactions) or self._is_picture_fill(msg):
                            return res
                    return self.bot.edit_message_caption(chat_id=old_msg_id[0], message_id=old_msg_id[1],
                                                         prefix=msg_template, suffix=reactions,
                                                         reply_markup=reply_markup,
                                                         caption=text, parse_mode="HTML", **edit_kwargs)
                except telegram.error.BadRequest as e:
                    if not (msg.vendor_specific or {}).get('_edit_in_place'):
                        raise
                    self.logger.warning("[%s] Failed to edit animation/caption in place (BadRequest: %s). "
                                        "Nothing is sent.", msg.uid, e)
                    return None
            else:
                assert msg.file and msg.path
                file = self.process_file_obj(msg.file, msg.path, msg.filename)
                anim_file = file if isinstance(file, str) else InputFile(file, filename=msg.filename or "")
                return self.bot.send_animation(tg_dest, anim_file,
                                               prefix=msg_template, suffix=reactions,
                                               caption=text, parse_mode="HTML",
                                               reply_to_message_id=target_msg_id,
                                               message_thread_id=thread_id,
                                               reply_markup=reply_markup,
                                               disable_notification=silent,
                                               **self._make_send_kwargs(msg, old_msg_id, on_complete=on_db_complete))
        finally:
            if msg.file is not None:
                msg.file.close()
            self._cleanup_pending_local_api_files()

    def slave_message_sticker(self, msg: Message, tg_dest: TelegramChatID,
                              thread_id: Optional[TelegramTopicID], msg_template: str, reactions: str,
                              old_msg_id: Optional[OldMsgID] = None,
                              target_msg_id: Optional[TelegramMessageID] = None,
                              reply_markup: Optional[InlineKeyboardMarkup] = None,
                              silent: bool = False,
                              on_db_complete: Optional[Callable[[], None]] = None) -> telegram.Message:

        self.bot.send_chat_action(tg_dest, ChatAction.UPLOAD_PHOTO, message_thread_id=thread_id)

        sticker_reply_markup = self.build_chat_info_inline_keyboard(msg, msg_template, reactions, reply_markup)

        self.logger.debug("[%s] Message is of %s type; Path: %s; MIME: %s", msg.uid, msg.type, msg.path, msg.mime)
        if msg.path:
            self.logger.debug("[%s] Size of %s is %s.", msg.uid, msg.path, os.stat(msg.path).st_size)

        try:
            if msg.edit_media and old_msg_id is not None:
                if old_msg_id[0] == str(tg_dest):
                    target_msg_id = old_msg_id[1]
                old_msg_id = None

            if old_msg_id and not msg.edit_media:
                try:
                    _sender_bot_id = (msg.vendor_specific or {}).get('_sender_bot_id')
                    edit_kwargs = dict(chat_id=old_msg_id[0], message_id=old_msg_id[1],
                                       reply_markup=sticker_reply_markup)
                    if _sender_bot_id:
                        edit_kwargs['_sender_bot_id'] = _sender_bot_id
                    return self.bot.edit_message_reply_markup(**edit_kwargs)
                except TelegramError:
                    return self.bot.send_message(chat_id=old_msg_id[0], reply_to_message_id=old_msg_id[1],
                                                 prefix=msg_template, text=msg.text, suffix=reactions,
                                                 reply_markup=reply_markup,
                                                 disable_notification=silent)

            else:
                webp_img = None

                file_too_large = self.check_file_size(msg.file)
                if file_too_large:
                    if old_msg_id:
                        self.bot.send_message(chat_id=old_msg_id[0], reply_to_message_id=old_msg_id[1],
                                              text=file_too_large)
                    else:
                        # Send placeholder text first
                        message = self.bot.send_message(chat_id=tg_dest, reply_to_message_id=target_msg_id,
                                                        message_thread_id=thread_id,
                                                        text=self.html_substitutions(msg),
                                                        parse_mode="HTML", reply_markup=reply_markup,
                                                        disable_notification=silent,
                                                        prefix=msg_template, suffix=reactions,
                                                        **self._make_send_kwargs(
                                                            msg, mode='blocking', on_complete=on_db_complete,
                                                        ))
                        sync_reply_text(self.bot, message, file_too_large, quote=True)
                        return message

                try:
                    assert msg.file is not None
                    pic_img: Image.Image = Image.open(msg.file)
                    webp_img = tempfile.NamedTemporaryFile(suffix='.webp', dir=utils.ExperimentalFlagsManager.get_temp_dir(self.channel))
                    pic_img.convert("RGBA").save(webp_img, 'webp')
                    webp_img.seek(0)
                    file = self.process_file_obj(webp_img, webp_img.name, msg.filename)
                    return self.bot.send_sticker(tg_dest, file, reply_markup=sticker_reply_markup,
                                                 message_thread_id=thread_id,
                                                 reply_to_message_id=target_msg_id,
                                                 disable_notification=silent,
                                                 **self._make_send_kwargs(msg, old_msg_id, on_complete=on_db_complete))
                except IOError:
                    self.logger.warning("[%s] Failed to convert image to webp sticker, sending as document.", msg.uid)
                    assert msg.file and msg.path
                    file = self.process_file_obj(msg.file, msg.path, msg.filename)
                    return self.bot.send_document(tg_dest, file, prefix=msg_template, suffix=reactions,
                                                  message_thread_id=thread_id,
                                                  caption=msg.text, filename=msg.filename,
                                                  reply_to_message_id=target_msg_id,
                                                  reply_markup=reply_markup,
                                                  disable_notification=silent,
                                                  **self._make_send_kwargs(msg, old_msg_id, on_complete=on_db_complete))
                finally:
                    if webp_img and not webp_img.closed:
                        webp_img.close()
        finally:
            if msg.file and not msg.file.closed:
                msg.file.close()
            self._cleanup_pending_local_api_files()

    @staticmethod
    def build_chat_info_inline_keyboard(msg: Message, msg_template: str, reactions: str,
                                        reply_markup: Optional[InlineKeyboardMarkup]
                                        ) -> InlineKeyboardMarkup:
        """
        Build inline keyboard markup with message header and footer (reactions). Buttons are attached
        before any other commands attached.
        """
        # A long name would push the date out of a shared button.
        headers = (msg_template.header, msg_template.timestamp) if isinstance(msg_template, DatedHeader) else (msg_template,)
        description = [[InlineKeyboardButton(str(header), callback_data="void")] for header in headers if header]
        if msg.text and qq_sticker.STICKER_KEY not in (msg.vendor_specific or {}):
            description.append([InlineKeyboardButton(msg.text, callback_data="void")])
        if reactions:
            description.append([InlineKeyboardButton(reactions, callback_data="void")])
        effective_reply_markup = reply_markup if isinstance(reply_markup, InlineKeyboardMarkup) else InlineKeyboardMarkup([])
        existing_rows = [list(row) for row in effective_reply_markup.inline_keyboard]
        return InlineKeyboardMarkup(description + existing_rows)


    def slave_message_file(self, msg: Message, tg_dest: TelegramChatID,
                           thread_id: Optional[TelegramTopicID], msg_template: str, reactions: str,
                           old_msg_id: Optional[OldMsgID] = None,
                           target_msg_id: Optional[TelegramMessageID] = None,
                           reply_markup: Optional[ReplyMarkup] = None,
                           silent: bool = False,
                           on_db_complete: Optional[Callable[[], None]] = None) -> telegram.Message:
        if not self._is_picture_fill(msg):
            self.bot.send_chat_action(tg_dest, ChatAction.UPLOAD_DOCUMENT, message_thread_id=thread_id)

        remote_image_url = self._remote_image_url(msg) if msg.type == MsgType.Image else None
        if remote_image_url:
            file_name = self._remote_image_filename(msg, remote_image_url)
        elif msg.filename is None and msg.path is not None:
            file_name = os.path.basename(msg.path)
        else:
            assert msg.filename is not None  # mypy compliance
            file_name = msg.filename

        # Telegram Bot API drops everything after `;` in filenames
        # Replace it with a space
        # Note: it also seems to strip off a lot of unicode punctuations
        file_name = file_name.replace(';', ' ')

        if msg.text:
            text = self.html_substitutions(msg)
        elif msg_template:
            text = utils.media_prompt("file", self.flag("default_media_prompt"), self._)
        else:
            text = ""

        try:
            if remote_image_url:
                if old_msg_id:
                    edit_kwargs = self._get_edit_kwargs(msg)
                    if msg.edit_media:
                        res = self.bot.edit_message_media(
                            chat_id=old_msg_id[0],
                            message_id=old_msg_id[1],
                            media=InputMediaDocument(remote_image_url),
                            **edit_kwargs
                        )
                        if not text:
                            return res
                    return self.bot.edit_message_caption(chat_id=old_msg_id[0], message_id=old_msg_id[1],
                                                         reply_markup=reply_markup,
                                                         prefix=msg_template, suffix=reactions, caption=text,
                                                         parse_mode="HTML", **edit_kwargs)
                try:
                    return self.bot.send_document(tg_dest, remote_image_url,
                                                  prefix=msg_template, suffix=reactions,
                                                  caption=text, parse_mode="HTML", filename=file_name,
                                                  reply_to_message_id=target_msg_id,
                                                  message_thread_id=thread_id,
                                                  reply_markup=reply_markup,
                                                  disable_notification=silent,
                                                  **self._make_send_kwargs(
                                                      msg, mode='blocking', on_complete=on_db_complete,
                                                  ))
                except telegram.error.BadRequest as e:
                    self.logger.warning('[%s] Failed to send remote image URL as document, sending editable placeholder. '
                                        'Reason: %s', msg.uid, e)
                    return self._send_remote_image_placeholder(tg_dest, thread_id, msg_template, reactions, text,
                                                               target_msg_id, reply_markup, silent, as_document=True,
                                                               msg=msg, on_db_complete=on_db_complete)

            file_too_large = self.check_file_size(msg.file)
            edit_media = msg.edit_media
            if file_too_large:
                if old_msg_id:
                    if msg.edit_media:
                        edit_media = False
                    self.bot.send_message(chat_id=old_msg_id[0], reply_to_message_id=old_msg_id[1], text=file_too_large)
                else:
                    message = self.bot.send_message(chat_id=tg_dest, reply_to_message_id=target_msg_id,
                                                    message_thread_id=thread_id, text=text,
                                                    parse_mode="HTML", reply_markup=reply_markup,
                                                    disable_notification=silent,
                                                    prefix=msg_template, suffix=reactions,
                                                    **self._make_send_kwargs(
                                                        msg, mode='blocking', on_complete=on_db_complete,
                                                    ))
                    sync_reply_text(self.bot, message, file_too_large, quote=True)
                    return message

            if old_msg_id:
                edit_kwargs = self._get_edit_kwargs(msg)
                if edit_media:
                    assert msg.file is not None and msg.path is not None
                    file = self.process_file_obj(msg.file, msg.path, msg.filename)
                    if self._is_picture_fill(msg):
                        return self._edit_fill(*old_msg_id, partial(InputMediaDocument, file),
                                               self.bot._affix_queued_content(text, msg_template, reactions, "HTML"),
                                               reply_markup, edit_kwargs.get('_sender_bot_id'))
                    res = self.bot.edit_message_media(chat_id=old_msg_id[0], message_id=old_msg_id[1],
                                                      media=InputMediaDocument(file), **edit_kwargs)
                    if not text:
                        return res
                return self.bot.edit_message_caption(chat_id=old_msg_id[0], message_id=old_msg_id[1], reply_markup=reply_markup,
                                                     prefix=msg_template, suffix=reactions, caption=text, parse_mode="HTML",
                                                     **edit_kwargs)
            assert msg.file is not None and msg.path is not None
            self.logger.debug("[%s] Uploading file %s (%s) as %s", msg.uid,
                              msg.file.name, msg.mime, file_name)
            file = self.process_file_obj(msg.file, msg.path, file_name)
            return self.bot.send_document(tg_dest, file,
                                          prefix=msg_template, suffix=reactions,
                                          caption=text, parse_mode="HTML", filename=file_name,
                                          reply_to_message_id=target_msg_id,
                                          message_thread_id=thread_id,
                                          reply_markup=reply_markup,
                                          disable_notification=silent,
                                          **self._make_send_kwargs(msg, old_msg_id, on_complete=on_db_complete))
        finally:
            if msg.file is not None:
                msg.file.close()
            self._cleanup_pending_local_api_files()

    def slave_message_voice(self, msg: Message, tg_dest: TelegramChatID,
                            thread_id: Optional[TelegramTopicID], msg_template: str, reactions: str,
                            old_msg_id: Optional[OldMsgID] = None,
                            target_msg_id: Optional[TelegramMessageID] = None,
                            reply_markup: Optional[ReplyMarkup] = None,
                            silent: bool = False,
                            on_db_complete: Optional[Callable[[], None]] = None) -> telegram.Message:
        self.bot.send_chat_action(tg_dest, ChatAction.RECORD_VOICE, message_thread_id=thread_id)
        if msg.text:
            text = self.html_substitutions(msg)
        else:
            text = ""
        self.logger.debug("[%s] Message is a voice file.", msg.uid)
        try:
            file_too_large = self.check_file_size(msg.file)
            edit_media = msg.edit_media
            if file_too_large:
                if old_msg_id:
                    if msg.edit_media:
                        edit_media = False
                    self.bot.send_message(chat_id=old_msg_id[0], reply_to_message_id=old_msg_id[1], text=file_too_large)
                else:
                    message = self.bot.send_message(chat_id=tg_dest, reply_to_message_id=target_msg_id,
                                                    message_thread_id=thread_id, text=text,
                                                    parse_mode="HTML", reply_markup=reply_markup,
                                                    disable_notification=silent,
                                                    prefix=msg_template, suffix=reactions,
                                                    **self._make_send_kwargs(
                                                        msg, mode='blocking', on_complete=on_db_complete,
                                                    ))
                    sync_reply_text(self.bot, message, file_too_large, quote=True)
                    return message

            if old_msg_id:
                if edit_media:
                    self.logger.warning("[%s] Cannot edit voice message media. Sending new message instead.", msg.uid)
                    msg_template += " " + self._("[Edited]")
                    if str(tg_dest) == old_msg_id[0]:
                        target_msg_id = target_msg_id or old_msg_id[1]
                    old_msg_id = None
                else:
                    edit_kwargs = self._get_edit_kwargs(msg)
                    return self.bot.edit_message_caption(chat_id=old_msg_id[0], message_id=old_msg_id[1],
                                                         reply_markup=reply_markup, prefix=msg_template,
                                                         suffix=reactions, caption=text, parse_mode="HTML", **edit_kwargs)
            if not old_msg_id:
                assert msg.file is not None
                import pydub

                with tempfile.NamedTemporaryFile(suffix=".ogg", dir=utils.ExperimentalFlagsManager.get_temp_dir(self.channel)) as f:
                    try:
                        pydub.AudioSegment.from_file(msg.file).export(f.name, format="ogg", codec="libopus",
                                                                      parameters=['-vbr', 'on'])
                        processed_path = self.process_file_obj(f, f.name, msg.filename)
                        tg_msg = self.bot.send_voice(tg_dest, processed_path, prefix=msg_template, suffix=reactions,
                                                     caption=text, parse_mode="HTML",
                                                     reply_to_message_id=target_msg_id,
                                                     message_thread_id=thread_id, reply_markup=reply_markup,
                                                     disable_notification=silent,
                                                     **self._make_send_kwargs(msg, old_msg_id, on_complete=on_db_complete))
                        return tg_msg
                    except pydub.exceptions.CouldntDecodeError as e:
                        self.logger.error("[%s] Failed to decode audio file for conversion: %s. Sending as file.", msg.uid, e)
                        msg.file.seek(0)
                        return self.slave_message_file(msg, tg_dest, thread_id, msg_template, reactions,
                                                       old_msg_id=None,
                                                       target_msg_id=target_msg_id, reply_markup=reply_markup,
                                                       silent=silent, on_db_complete=on_db_complete)
            raise RuntimeError("Unreachable: voice message send path not entered")
        finally:
            if msg.file is not None:
                msg.file.close()
            self._cleanup_pending_local_api_files()

    def slave_message_location(self, msg: Message, tg_dest: TelegramChatID,
                               thread_id: Optional[TelegramTopicID], msg_template: str, reactions: str,
                               old_msg_id: Optional[OldMsgID] = None,
                               target_msg_id: Optional[TelegramMessageID] = None,
                               reply_markup: Optional[InlineKeyboardMarkup] = None,
                               silent: bool = False,
                               on_db_complete: Optional[Callable[[], None]] = None) -> telegram.Message:
        # Location messages cannot be edited in content by bots.
        # If an edit request comes, send a new message replying to the old one.
        self.bot.send_chat_action(tg_dest, ChatAction.FIND_LOCATION, message_thread_id=thread_id)
        assert (isinstance(msg.attributes, LocationAttribute))
        attributes: LocationAttribute = msg.attributes
        self.logger.info("[%s] Sending as a Telegram venue.\nlat: %s, long: %s\ntitle: %s\naddress: %s",
                         msg.uid,
                         attributes.latitude, attributes.longitude,
                         msg.text, msg_template)

        self.logger.debug("[%s] Location message received with old_msg_id %s, compare it with tg_dest %s", msg.uid, old_msg_id, tg_dest)
        if old_msg_id and old_msg_id[0] == str(tg_dest):
            # TRANSLATORS: Flag for messages edited on slave channels, but cannot be edited on Telegram.
            msg_template += " " + self._('[edited]')
            target_msg_id = target_msg_id or old_msg_id[1]
            self.logger.debug("[%s] updated target_msg_id %s", msg.uid, target_msg_id)

        location_reply_markup = self.build_chat_info_inline_keyboard(msg, msg_template, reactions, reply_markup)

        # TODO: Use live location if possible? Lift live location messages to EFB Framework?
        return self.bot.send_location(tg_dest, latitude=attributes.latitude,
                                      longitude=attributes.longitude, reply_to_message_id=target_msg_id,
                                      message_thread_id=thread_id,
                                      reply_markup=location_reply_markup,
                                      disable_notification=silent,
                                      **self._make_send_kwargs(msg, old_msg_id, on_complete=on_db_complete))

    def slave_message_video(self, msg: Message, tg_dest: TelegramChatID,
                            thread_id: Optional[TelegramTopicID], msg_template: str, reactions: str,
                            old_msg_id: Optional[OldMsgID] = None,
                            target_msg_id: Optional[TelegramMessageID] = None,
                            reply_markup: Optional[ReplyMarkup] = None,
                            silent: bool = False,
                            on_db_complete: Optional[Callable[[], None]] = None) -> telegram.Message:
        self.bot.send_chat_action(tg_dest, ChatAction.UPLOAD_VIDEO, message_thread_id=thread_id)
        if msg.text:
            text = self.html_substitutions(msg)
        elif msg_template:
            text = utils.media_prompt("video", self.flag("default_media_prompt"), self._)
        else:
            text = ""
        try:
            file_too_large = self.check_file_size(msg.file)
            edit_media = msg.edit_media
            if file_too_large:
                if old_msg_id:
                    if msg.edit_media:
                        edit_media = False
                    self.bot.send_message(chat_id=old_msg_id[0], reply_to_message_id=old_msg_id[1], text=file_too_large)
                else:
                    message = self.bot.send_message(chat_id=tg_dest, reply_to_message_id=target_msg_id,
                                                    message_thread_id=thread_id, text=text,
                                                    parse_mode="HTML", reply_markup=reply_markup,
                                                    disable_notification=silent,
                                                    prefix=msg_template, suffix=reactions,
                                                    **self._make_send_kwargs(
                                                        msg, mode='blocking', on_complete=on_db_complete,
                                                    ))
                    sync_reply_text(self.bot, message, file_too_large, quote=True)
                    return message

            if old_msg_id:
                edit_kwargs = self._get_edit_kwargs(msg)
                if edit_media:
                    assert msg.file is not None and msg.path is not None
                    file = self.process_file_obj(msg.file, msg.path, msg.filename)
                    res = self.bot.edit_message_media(chat_id=old_msg_id[0], message_id=old_msg_id[1], media=InputMediaVideo(file),
                                                reply_markup=reply_markup, **edit_kwargs)
                    if not text:
                        return res
                return self.bot.edit_message_caption(chat_id=old_msg_id[0], message_id=old_msg_id[1], reply_markup=reply_markup,
                                                     prefix=msg_template, suffix=reactions, caption=text, parse_mode="HTML",
                                                     **edit_kwargs)
            assert msg.file is not None and msg.path is not None
            file = self.process_file_obj(msg.file, msg.path, msg.filename)
            return self.bot.send_video(tg_dest, file, prefix=msg_template, suffix=reactions,
                                       caption=text, parse_mode="HTML",
                                       reply_to_message_id=target_msg_id,
                                       message_thread_id=thread_id,
                                       reply_markup=reply_markup,
                                       disable_notification=silent,
                                       **self._make_send_kwargs(msg, old_msg_id, on_complete=on_db_complete))
        finally:
            if msg.file is not None:
                msg.file.close()
            self._cleanup_pending_local_api_files()

    def slave_message_unsupported(self, msg: Message, tg_dest: TelegramChatID,
                                  thread_id: Optional[TelegramTopicID], msg_template: str, reactions: str,
                                  old_msg_id: Optional[OldMsgID] = None,
                                  target_msg_id: Optional[TelegramMessageID] = None,
                                  reply_markup: Optional[ReplyMarkup] = None,
                                  silent: bool = False,
                                  on_db_complete: Optional[Callable[[], None]] = None) -> telegram.Message:
        self.logger.debug("[%s] Sending as an unsupported message.", msg.uid)
        self.bot.send_chat_action(tg_dest, ChatAction.TYPING, message_thread_id=thread_id)
        if msg.text:
            text = self.html_substitutions(msg)
        else:
            text = ""

        _sender_bot_id = (msg.vendor_specific or {}).get('_sender_bot_id')

        if not old_msg_id:
            tg_msg = self.bot.send_message(tg_dest,
                                           text=text, parse_mode="HTML",
                                           prefix=msg_template + " " + self._("(unsupported)"),
                                           suffix=reactions,
                                           reply_to_message_id=target_msg_id,
                                           message_thread_id=thread_id,
                                           reply_markup=reply_markup,
                                           disable_notification=silent,
                                           **self._make_send_kwargs(msg, old_msg_id, on_complete=on_db_complete))
        else:
            # Cannot change reply_to_message_id or thread_id when editing a message
            edit_kwargs = dict(chat_id=old_msg_id[0],
                               message_id=old_msg_id[1],
                               text=text, parse_mode="HTML",
                               prefix=msg_template + " " + self._("(unsupported) [Edited]"),
                               suffix=reactions,
                               reply_markup=reply_markup)
            if _sender_bot_id:
                edit_kwargs['_sender_bot_id'] = _sender_bot_id
            tg_msg = self.bot.edit_message_text(**edit_kwargs)

        self.logger.debug("[%s] Processed and sent as text message", msg.uid)
        return tg_msg

    def slave_message_status(self, msg: Message, tg_dest: TelegramChatID,
                             thread_id: Optional[TelegramTopicID]):
        attributes = msg.attributes
        assert isinstance(attributes, StatusAttribute)
        if attributes.status_type is StatusAttribute.Types.TYPING:
            self.bot.send_chat_action(tg_dest, ChatAction.TYPING, message_thread_id=thread_id)
        elif attributes.status_type is StatusAttribute.Types.UPLOADING_VOICE:
            self.bot.send_chat_action(tg_dest, ChatAction.RECORD_VOICE, message_thread_id=thread_id)
        elif attributes.status_type is StatusAttribute.Types.UPLOADING_IMAGE:
            self.bot.send_chat_action(tg_dest, ChatAction.UPLOAD_PHOTO, message_thread_id=thread_id)
        elif attributes.status_type is StatusAttribute.Types.UPLOADING_VIDEO:
            self.bot.send_chat_action(tg_dest, ChatAction.UPLOAD_VIDEO, message_thread_id=thread_id)
        elif attributes.status_type is StatusAttribute.Types.UPLOADING_FILE:
            self.bot.send_chat_action(tg_dest, ChatAction.UPLOAD_DOCUMENT, message_thread_id=thread_id)

    def send_status(self, status: Status):
        if isinstance(status, ChatUpdates):
            self.logger.debug("Received chat updates from channel %s", status.channel)
            for i in status.removed_chats:
                self.db.delete_slave_chat_info(status.channel.channel_id, i)
                self.chat_manager.delete_chat_object(status.channel.channel_id, i)
            for i in itertools.chain(status.new_chats, status.modified_chats):
                chat = status.channel.get_chat(i)
                self.channel.chat_binding.sync_chat_title(
                    self.chat_manager.update_chat_obj(chat, full_update=True))
        elif isinstance(status, MemberUpdates):
            self.logger.debug("Received member updates from channel %s about group %s",
                              status.channel, status.chat_id)
            for i in status.removed_members:
                self.db.delete_slave_chat_info(status.channel.channel_id, i, status.chat_id)
            self.chat_manager.delete_chat_members(status.channel.channel_id, status.chat_id, status.removed_members)
            chat = status.channel.get_chat(status.chat_id)
            self.chat_manager.update_chat_obj(chat, full_update=True)
        elif isinstance(status, MessageRemoval):
            self.logger.debug("Received message removal request from channel %s on message %s",
                              status.source_channel, status.message)
            aggregation = self.bot.live_aggregation
            identity = (str(utils.chat_id_to_str(chat=status.message.chat)), str(status.message.uid))
            for whole, collected in list(self._collected_parts.items()):
                if any(member_identity(member) == identity for _, _, member in list(collected.parts)):
                    self._send_parts(whole)
            message = status.message
            if message.author is None:
                restored = None
                for row in self.db.get_source_message_logs(*identity):
                    members = self.db.get_container_members(row.master_msg_id)
                    member = next((child for child in members if (child["origin_uid"], child["source_id"]) == identity), None)
                    restored = row.build_source_member(member, self.chat_manager) if member else row.build_etm_msg(self.chat_manager)
                    break
                if restored is None:
                    cancellation = aggregation.queue.cancelled_source(identity)
                    if cancellation:
                        restored = member_message(cancellation["member"])
                    for row in aggregation.queue.aggregation_rows():
                        from .queued_log import decode_aggregation
                        saved = decode_aggregation(row.log_context)
                        members = saved.get("members", []) + saved.get("updates", [])
                        if saved.get("member"):
                            members.append(saved["member"])
                        if saved.get("aggregate"):
                            members += saved["aggregate"]["children"]
                        member = next((child for child in members if member_identity(child) == identity), None)
                        if member:
                            restored = member_message(member)
                            break
                if restored is not None:
                    message = restored
                else:
                    self._remove_unsent(status, identity)
                    return
            self._remove_other_parts(status, message)
            msg_template, (target, topic) = self.get_slave_msg_dest(message)
            key = (identity[0], int(target), str(topic) if topic is not None else None) if target is not None else None
            if key is not None and aggregation.remove_source_member(key, identity):
                return
            resolved = self.db.resolve_source_member(*identity, str(target), key[2]) if key else None
            old_msg = resolved[0] if resolved else None
            if old_msg:
                old_msg_id: OldMsgID = utils.message_id_str_to_id(
                    utils.TgChatMsgIDStr(old_msg.master_msg_id_alt or old_msg.master_msg_id)
                )
                self.logger.debug("Found message to mark removed in Telegram: %s.%s",
                                  *old_msg_id)
                try:
                    source = old_msg.build_etm_msg(self.chat_manager)
                    operation, kwargs = removal_edit(old_msg.media_type, source.text or "", prefix=msg_template,
                        link=source.attributes if isinstance(source.attributes, LinkAttribute) else None)
                    getattr(self.bot, operation)(chat_id=old_msg_id[0], message_id=old_msg_id[1],
                                                _sender_bot_id=old_msg.sender_bot_id, **kwargs)
                    return
                except TelegramError as e:
                    self.logger.warning("Failed to mark message %s.%s removed: %s. Sending notification instead.", *old_msg_id, e)
                    pass
                self.bot.send_message(chat_id=old_msg_id[0],
                                      text=self._("Message is removed in remote chat."),
                                      reply_to_message_id=old_msg_id[1],
                                      disable_notification=True)
            else:
                self._remove_unsent(status, identity, low_only=True)
        elif isinstance(status, MessageReactionsUpdate):
            self.update_reactions(status)
        else:
            self.logger.error('Received an unsupported type of status: %s', status)

    def _remove_unsent(self, status: MessageRemoval, identity: tuple[str, str], *, low_only: bool = False):
        """Withdraw a message that waits in the queue, or mark a sticker or large file being sent once it is out."""
        message = self.bot.withdraw_queued_message(identity, low_only=low_only)
        if message:
            self.logger.info("Source removal withdraws a message still in the queue: %s", identity)
        elif sending := self.bot.low_send_in_flight(identity):
            row, sender_bot_id, message = sending
            self.logger.info("Source removal waits for the send of its message: %s", identity)
            # The queue keeps only the ID of the chat.
            message.chat = self.chat_manager.get_chat(message.chat.module_id, message.chat.uid, build_dummy=True)
            msg_template, _ = self.get_slave_msg_dest(message)
            member = apply_member_event(make_source_member(
                message, display_prefix=msg_template.removesuffix(":")), MemberEvent.REMOVE).member
            topic = str(row.thread_id) if row.thread_id is not None else None
            self.bot.live_aggregation.queue_deferred_update(
                (identity[0], row.telegram_chat_id, topic), member, row.id,
                sender=sender_bot_id or "__main__", mode="low")
        else:
            self.logger.info("Source removal has no saved message: %s", identity)
            return
        self._remove_other_parts(status, message)

    def _remove_other_parts(self, status: MessageRemoval, message: Message):
        """The removal of a source message names only its first part: remove the others too."""
        part = message_part(message)
        if part and part["number"] == 1:
            for number in range(1, part["total"]):
                other = copy.copy(message)
                other.uid, other.author = MessageID(f"{message.uid}_{number}"), None  # type: ignore[assignment]
                self.send_status(MessageRemoval(status.source_channel, status.destination_channel, other))

    @staticmethod
    def build_reactions_footer(reactions: Reactions) -> str:
        """Generate a footer string for reactions in the format similar to [🙂×3, ❤️×1].
        Returns '' if no reaction is found.
        """
        result = "[" + ", ".join(f"{k}×{len(v)}" for k, v in reactions.items() if len(v)) + "]"
        if result == "[]":
            return ""
        return result

    @staticmethod
    def _reaction_target_message_id(old_msg: ETMMsg, old_msg_db) -> utils.TgChatMsgIDStr:
        """Choose which Telegram message should surface a reaction update.

        Most slave-originated text/link messages should edit the primary
        Telegram message. Messages mirrored from Telegram user input keep the
        original user message as the primary record and use ``master_msg_id_alt``
        for the editable bot reply, so reactions must target the alternate
        message when it exists.
        """
        if old_msg_db.master_msg_id_alt:
            if old_msg.deliver_to and old_msg.deliver_to.channel_id == old_msg.chat.module_id:
                return old_msg_db.master_msg_id_alt
        if old_msg.type in (MsgType.Text, MsgType.Link):
            return old_msg_db.master_msg_id or old_msg_db.master_msg_id_alt
        return old_msg_db.master_msg_id_alt or old_msg_db.master_msg_id

    @staticmethod
    def _reaction_edit_target_missing(error: telegram.error.BadRequest) -> bool:
        message = (error.message or '').strip().casefold()
        if message.startswith('bad request: '):
            message = message.removeprefix('bad request: ').strip()
        return message in {'message to edit not found', 'message not found'}

    def update_reactions(self, status: MessageReactionsUpdate):
        """Update reactions to a Telegram message."""
        slave_origin_uid = utils.chat_id_to_str(chat=status.chat)
        old_msg_db = self.db.get_msg_log(slave_msg_id=status.msg_id,
                                         slave_origin_uid=slave_origin_uid)
        deadline = time.monotonic() + self.REACTION_DB_WAIT_TIMEOUT
        while old_msg_db is None and time.monotonic() < deadline:
            time.sleep(self.REACTION_DB_WAIT_INTERVAL)
            old_msg_db = self.db.get_msg_log(slave_msg_id=status.msg_id,
                                             slave_origin_uid=slave_origin_uid)
        if old_msg_db is None:
            self.logger.error('Trying to update reactions of message, but message is not found in database. '
                              'Message ID %s from %s, status: %s.', status.msg_id, status.chat, status.reactions)
            return

        aggregate = getattr(old_msg_db, "aggregate", None)
        if aggregate:
            member = next((child for child in aggregate["children"]
                           if (child["origin_uid"], child["source_id"]) == (slave_origin_uid, str(status.msg_id))), None)
            if member is None:
                return
            source_msg = old_msg_db.build_source_member(member, self.chat_manager)
            _, (target, topic) = self.get_slave_msg_dest(source_msg)
            resolved = self.db.resolve_source_member(slave_origin_uid, str(status.msg_id), str(target),
                                                     str(topic) if topic is not None else None)
            if resolved is None or target is None:
                return
            if resolved[0].aggregate:
                # Container reactions have no single source author; member sync is deferred.
                self.db.save_photo_reactions(resolved[0].master_msg_id, status.reactions)
                self.bot.live_aggregation.keep_photo(
                    (slave_origin_uid, int(target), str(topic) if topic is not None else None),
                    (slave_origin_uid, str(status.msg_id)))
                return
            old_msg_db = resolved[0]
        old_msg: ETMMsg = old_msg_db.build_etm_msg(chat_manager=self.chat_manager)
        old_msg.reactions = status.reactions
        old_msg.edit = True
        old_msg.edit_media = False

        if old_msg_db.sender_bot_id:
            old_msg.vendor_specific = old_msg.vendor_specific or {}
            old_msg.vendor_specific['_sender_bot_id'] = old_msg_db.sender_bot_id

        msg_template, (tg_dest, thread_id) = self.get_slave_msg_dest(old_msg)
        if tg_dest is None:
            self.logger.error('Cannot update reactions for message %s from %s: destination not found.',
                              status.msg_id, status.chat)
            return

        aggregation = self.bot.live_aggregation
        if isinstance(getattr(old_msg_db, "source_member", None), dict):
            key = (str(slave_origin_uid), int(tg_dest), str(thread_id) if thread_id is not None else None)
            self._aggregate_source_edit(aggregation, key, old_msg, msg_template, False)
            return

        effective_msg = self._reaction_target_message_id(old_msg, old_msg_db)
        chat_id, msg_id = utils.message_id_str_to_id(effective_msg)

        telegram_origin = bool(
            old_msg.deliver_to and old_msg.deliver_to.channel_id == old_msg.chat.module_id
        )
        if telegram_origin and not old_msg_db.master_msg_id_alt:
            old_msg.edit = False
            old_msg.vendor_specific = old_msg.vendor_specific or {}
            old_msg.vendor_specific['_force_send_mode'] = 'blocking'
            self.dispatch_message(
                old_msg, msg_template, None, tg_dest, thread_id,
                database_old_msg_id=(chat_id, msg_id), target_msg_id_override=msg_id,
            )
            return

        aggregation.keep_photo((str(slave_origin_uid), int(tg_dest), str(thread_id) if thread_id is not None else None),
                               (str(slave_origin_uid), str(status.msg_id)))
        try:
            self.dispatch_message(old_msg, msg_template, (chat_id, msg_id), tg_dest, thread_id)
        except telegram.error.BadRequest as error:
            if not (
                telegram_origin and old_msg_db.master_msg_id_alt and
                self._reaction_edit_target_missing(error)
            ):
                raise

            primary_chat_id, primary_msg_id = utils.message_id_str_to_id(
                utils.TgChatMsgIDStr(old_msg_db.master_msg_id)
            )
            old_msg.edit = False
            old_msg.vendor_specific = old_msg.vendor_specific or {}
            old_msg.vendor_specific['_force_send_mode'] = 'blocking'
            self.dispatch_message(
                old_msg, msg_template, None, primary_chat_id, thread_id,
                database_old_msg_id=(chat_id, msg_id), target_msg_id_override=primary_msg_id,
            )

    def _author_custom_emoji(self, msg: Message) -> UserEmoji | None:
        """The author's custom emoji if it is known; for a group author not known yet, ask for it to be created.

        A known author's avatar is checked for changes now and then in the background,
        sooner after a message from a private chat than after one from a group.
        This runs while the message is being prepared for sending, so it only reads memory.
        """
        store = self.channel.custom_emoji
        author = msg.author
        if isinstance(author, SelfChatMember) or author == getattr(msg.chat, "self", None):
            return None
        uid = utils.chat_id_to_str(channel_id=author.module_id, chat_uid=author.uid)
        found = store.lookup(uid)
        if store.config.enabled:
            creator = self.channel.custom_emoji_creator
            private_chat = isinstance(msg.chat, PrivateChat)
            if found is not None:
                creator.refresh(uid, lambda: self._load_author_avatar(author), private_chat)
            elif not private_chat:
                creator.request(uid, lambda: self._load_author_avatar(author))
        return found

    @staticmethod
    def _load_author_avatar(author: ChatMember) -> BinaryIO:
        slave_channel = coordinator.slaves[author.module_id]
        get_member_picture = getattr(slave_channel, "get_chat_member_picture", None)
        if callable(get_member_picture):
            return get_member_picture(author)
        return slave_channel.get_chat_picture(cast(Chat, author))

    def generate_message_template(self, msg: Message, singly_linked: bool) -> str:
        msg_prefix = ""  # For group member name
        author_emoji = None
        if isinstance(msg.chat, GroupChat):
            self.logger.debug("[%s] Message is from a group. Sender: %s", msg.uid, msg.author)
            msg_prefix = msg.author.long_name
            author_emoji = self._author_custom_emoji(msg)
            if author_emoji:
                msg_prefix = f"{author_emoji.fallback} {msg_prefix}"
        elif isinstance(msg.chat, PrivateChat):
            self._author_custom_emoji(msg)  # private headers show no emoji, but the author's avatar may be due a check

        emoji_offset = 0
        if singly_linked:
            if msg_prefix:  # if group message
                msg_template = f"{msg_prefix}:"
            else:
                if msg.chat != msg.author:
                    msg_template = f"{msg.author.long_name}:"
                else:
                    msg_template = ""
        elif isinstance(msg.chat, PrivateChat):
            emoji_prefix = msg.chat.channel_emoji + Emoji.USER
            name_prefix = msg.chat.long_name
            if msg.chat.other != msg.author:
                name_prefix += f", {msg.author.long_name}"
            msg_template = f"{emoji_prefix} {name_prefix}:"
        elif isinstance(msg.chat, GroupChat):
            emoji_prefix = msg.chat.channel_emoji + Emoji.GROUP
            name_prefix = msg.chat.long_name
            msg_template = f"{emoji_prefix} {msg_prefix} [{name_prefix}]:"
            emoji_offset = len(emoji_prefix) + 1
        elif isinstance(msg.chat, SystemChat):
            emoji_prefix = msg.chat.channel_emoji + Emoji.SYSTEM
            name_prefix = msg.chat.long_name
            if msg.chat.other != msg.author:
                name_prefix += f", {msg.author.long_name}"
            msg_template = f"{emoji_prefix} {name_prefix}:"
        else:
            msg_template = f"{Emoji.UNKNOWN} {msg.author.long_name} ({msg.chat.display_name}):"
        if author_emoji and msg_template:
            return AuthorEmojiHeader(msg_template, author_emoji, emoji_offset)
        return msg_template

    def check_file_size(self, file: Optional[IO[bytes]]) -> Optional[str]:
        """
        Return an error message if the file is too large to upload,
        None otherwise.
        """
        if not file or getattr(file, "closed", True):
            return None
        file.seek(0, 2)
        file_size = file.tell()
        file.seek(0)
        if not self.channel.flag("local_tdlib_api") and file_size > telegram.constants.FileSizeLimit.FILESIZE_UPLOAD:
            size_str = humanize.naturalsize(file_size)
            max_size_str = humanize.naturalsize(telegram.constants.FileSizeLimit.FILESIZE_UPLOAD)
            return self._(
                "Attachment is too large ({size}). Maximum allowed by Telegram Bot API is {max_size}. (AT02)").format(
                size=size_str, max_size=max_size_str)
        return None

    def process_file_obj(self, file: IO[bytes], path: Union[str, Path], filename: Optional[str] = None) -> Union[IO[bytes], str]:
        """Process file object for sending to Telegram.

        When using local TDLIB API, files need to be accessible by the Docker container.
        If local_tdlib_temp_dir is configured and the file is outside that directory,
        the file will be copied to the shared directory first.

        Args:
            file: The file object
            path: Path to the file
            filename: Optional original filename to preserve when copying

        Returns:
            file:// URI if using local TDLIB API, otherwise the file object
        """
        if self.channel.flag("local_tdlib_api"):
            abs_path = Path(path).absolute()
            temp_dir = utils.ExperimentalFlagsManager.get_temp_dir(self.channel)

            if temp_dir:
                temp_dir_path = Path(temp_dir)
                try:
                    abs_path.relative_to(temp_dir_path)
                except ValueError:
                    import shutil
                    import tempfile as tmp

                    suffix = ''
                    if filename:
                        suffix = Path(filename).suffix

                    if not suffix:
                        suffix = abs_path.suffix

                    if not suffix:
                        file.seek(0)
                        head = file.read(16)
                        file.seek(0)
                        if head[:4] == b'RIFF' and head[8:12] == b'WEBP':
                            suffix = '.webp'
                        elif head[:8] == b'\x89PNG\r\n\x1a\n':
                            suffix = '.png'
                        elif head[:2] == b'\xff\xd8':
                            suffix = '.jpg'
                        elif head[:6] in (b'GIF87a', b'GIF89a'):
                            suffix = '.gif'
                        elif head[4:8] == b'ftyp':
                            suffix = '.mp4'
                        elif head[:4] == b'OggS':
                            suffix = '.ogg'
                        elif head[:4] == b'%PDF':
                            suffix = '.pdf'

                    if filename:
                        safe_filename = os.path.basename(filename)
                        dest_path = os.path.join(temp_dir, safe_filename)
                        if os.path.exists(dest_path):
                            import uuid
                            name_parts = os.path.splitext(safe_filename)
                            safe_filename = f"{name_parts[0]}_{uuid.uuid4().hex[:8]}{name_parts[1]}"
                            dest_path = os.path.join(temp_dir, safe_filename)
                    else:
                        with tmp.NamedTemporaryFile(suffix=suffix, dir=temp_dir, delete=False) as dest:
                            dest_path = dest.name

                    file.seek(0)
                    with open(dest_path, 'wb') as dest:
                        shutil.copyfileobj(file, dest)

                    os.chmod(dest_path, 0o644)

                    abs_path = Path(dest_path)
                    self.logger.debug("Copied file from %s to shared temp dir: %s (original filename: %s)",
                                      path, dest_path, filename or "N/A")

                    tls = self.bot._cleanup_tls
                    if not hasattr(tls, 'pending_cleanup'):
                        tls.pending_cleanup = []
                    tls.pending_cleanup.append(dest_path)

            return abs_path.as_uri()
        return file

    def _cleanup_pending_local_api_files(self):
        """Delete temp files copied to shared dir for local Bot API sends in this thread.
        Only cleans up files that were NOT already claimed by a queued task."""
        tls = self.bot._cleanup_tls
        pending = getattr(tls, 'pending_cleanup', [])
        for path in pending:
            try:
                os.unlink(path)
                self.logger.debug("Cleaned up local API temp file: %s", path)
            except OSError as e:
                self.logger.warning("Failed to clean up local API temp file %s: %s", path, e)
        tls.pending_cleanup = []
