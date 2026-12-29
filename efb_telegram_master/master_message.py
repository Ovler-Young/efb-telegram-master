# coding=utf-8

import copy
import logging
from concurrent.futures import wait
from contextlib import suppress
from pickle import UnpicklingError
from queue import Empty, Queue
from threading import Thread
from typing import Optional, TYPE_CHECKING, Tuple, Any

import humanize
from telegram import Update, Message, Chat, Contact, File
from telegram.constants import FileSizeLimit
from telegram.error import TelegramError
from telegram.ext import MessageHandler, ContextTypes, CommandHandler
from telegram.helpers import escape_markdown

from ehforwarderbot import coordinator
from ehforwarderbot.constants import MsgType
from ehforwarderbot.exceptions import EFBMessageTypeNotSupported, EFBChatNotFound, \
    EFBMessageError, EFBOperationNotSupported, EFBException
from ehforwarderbot.message import LocationAttribute
from ehforwarderbot.status import MessageRemoval
from ehforwarderbot.types import ModuleID, MessageID, ChatID
from . import utils
from .chat_destination_cache import ChatDestinationCache
from .locale_mixin import LocaleMixin
from .message import ETMMsg
from .member_selection import SourceMemberSelector, SourceIdentity
from .msg_type import TGMsgType, get_msg_type
from .outbound import QueueRequest
from .ptb_compat import Filters, sync_reply_text
from .queued_log import message_part
from .utils import EFBChannelChatIDStr, TelegramChatID, TelegramMessageID, removal_edit

ForumRoute = Tuple[Optional[EFBChannelChatIDStr]]
QueuedMessage = Tuple[Update, ContextTypes.DEFAULT_TYPE, Optional[ForumRoute]]

if TYPE_CHECKING:
    from . import TelegramChannel
    from .bot_manager import TelegramBotManager
    from .db import DatabaseManager, MsgLog
    from .chat_object_cache import ChatObjectCacheManager


class MasterMessageProcessor(LocaleMixin):
    """
    Processes messages from Telegram user and delivers to the slave channels
    """

    DELETE_FLAG = 'rm`'

    STICKER_VENDOR_KEY = "blueset.telegram.sticker"
    """Set to ``True`` in ``vendor_specific`` of a moving sticker, which slaves get as an animation like a GIF."""

    STOP_TIMEOUT = 300.0
    """Seconds a stop waits at most until the messages already taken from Telegram are handed on."""

    # Constants
    TYPE_DICT = {
        TGMsgType.Text: MsgType.Text,
        TGMsgType.Audio: MsgType.File,
        TGMsgType.Document: MsgType.File,
        TGMsgType.Photo: MsgType.Image,
        TGMsgType.Sticker: MsgType.Sticker,
        # TGMsgType.AnimatedSticker: MsgType.Animation,
        TGMsgType.VideoSticker: MsgType.Animation,
        TGMsgType.Video: MsgType.Video,
        TGMsgType.VideoNote: MsgType.Video,
        TGMsgType.Voice: MsgType.Voice,
        TGMsgType.Location: MsgType.Location,
        TGMsgType.Venue: MsgType.Location,
        TGMsgType.Animation: MsgType.Animation,
        TGMsgType.Contact: MsgType.Text,
        TGMsgType.Dice: MsgType.Text,
    }

    def __init__(self, channel: 'TelegramChannel') -> None:
        self.channel: 'TelegramChannel' = channel
        self.bot: 'TelegramBotManager' = channel.bot_manager
        self.db: 'DatabaseManager' = channel.db
        self.chat_dest_cache: ChatDestinationCache = channel.chat_dest_cache
        self.chat_manager: 'ChatObjectCacheManager' = channel.chat_manager

        self.members = SourceMemberSelector(self)
        self.bot.dispatcher.add_handler(CommandHandler("rm", self.bot.as_async_callback(self.delete_message)))

        message_update_filter = (
            Filters.update.message
            | Filters.update.channel_post
            | Filters.update.edited_message
            | Filters.update.edited_channel_post
        )

        self.bot.dispatcher.add_handler(MessageHandler(
            (Filters.text | Filters.photo | Filters.sticker | Filters.document |
             Filters.venue | Filters.location | Filters.audio | Filters.voice |
             Filters.video | Filters.animation | Filters.contact | Filters.video_note |
             Filters.dice) & message_update_filter,
            self.bot.as_async_callback(self.enqueue_message)
        ))
        self.bot.dispatcher.add_handler(MessageHandler(
            (Filters.passport_data | Filters.invoice | Filters.game | Filters.successful_payment |
             Filters.poll) & message_update_filter,
            self.bot.as_async_callback(self.unsupported_message)
        ))
        self.logger: logging.Logger = logging.getLogger(__name__)

        self.channel_id: ModuleID = self.channel.channel_id

        if self.channel.flag("animated_stickers"):
            self.TYPE_DICT[TGMsgType.AnimatedSticker] = MsgType.Animation

        self.message_queue: 'Queue[Optional[QueuedMessage]]' = Queue()
        self.message_in_hand: Optional[QueuedMessage] = None
        # A daemon, so that a slave that hangs does not keep the process from ending.
        self.message_worker_thread = Thread(
            target=self.message_worker, name="ETM master messages worker thread", daemon=True)
        self.message_worker_thread.start()

    def message_worker(self) -> None:
        # TODO: Implement a per-chat queue to prevent one message blocking all others?
        while True:
            content = self.message_queue.get()
            if content is None:
                self.message_queue.task_done()
                return
            self.message_in_hand = content
            update, context, forum_route = content
            try:
                self.msg(update, context, forum_route)
            except Exception as e:
                self.logger.exception(
                    "Error [%r] occurred while processing update %s.", e, update)
                if update.effective_message:
                    sync_reply_text(
                        self.bot,
                        update.effective_message,
                        self._("Unknown error has occurred while "
                               "trying to process this message. See log for "
                               "details.\n\n{error!r}").format(error=e),
                    )
            finally:
                self.message_in_hand = None
                self.message_queue.task_done()

    def stop_worker(self) -> None:
        """Wait until the messages in the queue are handed on, for ``STOP_TIMEOUT`` at most, and end the worker."""
        self.message_queue.put(None)
        self.message_worker_thread.join(timeout=self.STOP_TIMEOUT)
        waiting = []
        with suppress(Empty):
            while True:
                waiting.append(self.message_queue.get_nowait())
        # A worker that still has a message in hand ends after it.
        self.message_queue.put(None)
        # Taken from there, so that a second stop signal does not report it again.
        in_hand, self.message_in_hand = self.message_in_hand, None
        # A new message in a topic without a remote chat is for nobody. An edit goes where its message went.
        left = [content for content in (in_hand, *waiting) if content and (
            content[2] != (None,) or content[0].edited_message or content[0].edited_channel_post)]
        if left:
            self.logger.warning("The stop waits no longer; these messages from Telegram may not have reached "
                                "their chats: %s",
                                ", ".join(utils.message_id_to_str(update=content[0]) for content in left))
            self.answer_left_messages(left, in_hand)

    def answer_left_messages(self, left: list[QueuedMessage], in_hand: QueuedMessage | None) -> None:
        """Tell the chats which messages a stop cut off. An answer that cannot go out now does after the next start."""
        answers = []
        try:
            for content in left:
                update = content[0]
                assert update.effective_chat and update.effective_message
                if content is in_hand or update.edited_message or update.edited_channel_post:
                    text = self._("This message or its edit may not have been sent.\n\nETM stopped before this was "
                                  "done. Please check the remote chat before you send it again.")
                else:
                    text = self._("Message is not sent.\n\n{exception!s}").format(
                        exception=self._("ETM stopped before it came to this message. Please send it again."))
                # reply_error would wait for each answer in turn, and a flood wait would lose it.
                _, answer = self.bot._enqueue_requests([QueueRequest(
                    "send_message", (update.effective_chat.id, text),
                    {"reply_to_message_id": update.effective_message.message_id, "_send_mode": "eventual"})])
                answers.append(answer)
            wait(answers, timeout=self.bot.SHUTDOWN_DRAIN_TIMEOUT)
        except Exception:
            self.logger.exception("The chats were not told of all messages that the stop cut off.")

    def enqueue_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        assert isinstance(update, Update)

        forum_route: Optional[ForumRoute] = None
        message = update.effective_message
        if message and message.chat.is_forum and message.message_thread_id:
            with self.channel.chat_binding._topic_mutex:
                topic_destinations = self.db.get_topic_slaves(TelegramChatID(message.chat.id))
            if topic_destinations:
                destination = next(
                    (dest for dest, topic_id in topic_destinations if topic_id == message.message_thread_id),
                    None,
                )
                forum_route = (destination,)
        self.message_queue.put((update, context, forum_route))
        if not self.message_worker_thread.is_alive():
            if update.effective_message:
                sync_reply_text(
                    self.bot,
                    update.effective_message,
                    self._(
                        "ETM message worker is not running due to unforeseen reason. This might be a bug. Please see log for details."),
                )

    def msg(self, update: Update, context: ContextTypes.DEFAULT_TYPE,
            forum_route: Optional[ForumRoute] = None) -> Message | None:
        """
        Process, wrap and dispatch messages from user.
        """
        assert isinstance(update, Update)
        assert update.effective_message
        assert update.effective_chat

        message: Message = update.effective_message
        mid = utils.message_id_to_str(update=update)
        master_chat_uid = utils.chat_id_to_str(self.channel_id, ChatID(str(message.chat.id)))
        if message.chat.is_forum:
            self.channel.chat_binding.warn_forum_limit(message.chat.id, message.message_id)
        linked_slave_chats: Optional[list[EFBChannelChatIDStr]] = None

        def get_linked_slave_chats() -> list[EFBChannelChatIDStr]:
            nonlocal linked_slave_chats
            if linked_slave_chats is None:
                linked_slave_chats = self.db.get_chat_assoc(master_uid=master_chat_uid)
            return linked_slave_chats

        self.logger.debug("[%s] Received message from Telegram: %s", mid, message.to_dict())

        destination: Optional[EFBChannelChatIDStr] = None
        edited: Optional["MsgLog"] = None
        quote = False

        if update.edited_message or update.edited_channel_post:
            self.logger.debug('[%s] Message is edited: %s', mid, message.edit_date)
            msg_log = self.db.get_msg_log(master_msg_id=utils.message_id_to_str(update=update), include_managed_alt=True)
            if not msg_log or msg_log.aggregate or msg_log.slave_message_id.startswith(self.db.FAIL_FLAG):
                sync_reply_text(self.bot, message,
                                self._("Error: This message cannot be edited, and thus is not sent. (ME01)"),
                                quote=True)
                return
            destination = EFBChannelChatIDStr(msg_log.slave_origin_uid)
            edited = msg_log
            quote = msg_log.build_etm_msg(self.chat_manager).target is not None

        elif forum_route is not None:
            destination, = forum_route
            if destination is None:
                self.logger.debug("[%s] Ignored message as it's a topic which wasn't created by this bot", mid)
                return
            reply_to_message = message.reply_to_message
            quote = (
                reply_to_message is not None
                and reply_to_message.message_id != reply_to_message.message_thread_id
            )

        if destination is None:
            chats = get_linked_slave_chats()
            if len(chats) == 1:
                destination = chats[0]
            if destination:
                quote = message.reply_to_message is not None
                self.logger.debug("[%s] Chat %s is singly-linked to %s", mid, message.chat, destination)
                if message.chat.is_forum:
                    ideal_thread_id = self.db.get_topic_thread_id(slave_uid=destination, topic_chat_id=TelegramChatID(update.effective_chat.id))
                    if ideal_thread_id and ideal_thread_id != message.message_thread_id:
                        self.logger.debug("[%s] Chat %s is singly-linked to %s, but the thread ID is not matching.", mid, message.chat, destination)
                        destination = None
                        quote = False
                        return

        if destination is None and message.chat.is_forum:
            topic_destinations = self.db.get_topic_slaves(topic_chat_id=TelegramChatID(message.chat.id))
            if topic_destinations is not None and len(get_linked_slave_chats()) == len(topic_destinations):
                self.logger.debug("[%s] Chat %s is a forum, and all destinations are in topics. The new message is not in any topic, so ignore it.", mid, message.chat)
                return

        if destination is None:  # not singly linked
            quote = False
            self.logger.debug("[%s] Chat %s is not singly-linked", mid, update.effective_chat)
            reply_to = message.reply_to_message
            cached_dest = self.chat_dest_cache.get(str(message.chat.id))
            if reply_to:
                self.logger.debug("[%s] Message is quote-replying to %s", mid, reply_to)
                dest_msg = self.db.get_msg_log(
                    master_msg_id=utils.message_id_to_str(
                        TelegramChatID(reply_to.chat.id),
                        TelegramMessageID(reply_to.message_id)
                    ), include_managed_alt=True
                )
                if dest_msg:
                    if dest_msg.aggregate:
                        origins = {child["origin_uid"] for child in dest_msg.aggregate["children"]}
                        if len(origins) != 1:
                            return self.bot.reply_error(update, self._("Cannot determine the source chat of this container."))
                        destination = EFBChannelChatIDStr(origins.pop())
                        quote = True
                    else:
                        destination = EFBChannelChatIDStr(dest_msg.slave_origin_uid)
                        if dest_msg.source_member:
                            quote = True
                    self.chat_dest_cache.set(str(message.chat.id), destination)
                    self.logger.debug("[%s] Quoted message is found in database with destination: %s", mid, destination)
            elif cached_dest:
                self.logger.debug("[%s] Cached destination found: %s", mid, cached_dest)
                destination = EFBChannelChatIDStr(cached_dest)
                self._send_cached_chat_warning(update, TelegramChatID(message.chat.id), cached_dest)

        self.logger.debug("[%s] Destination chat = %s", mid, destination)

        if destination is None:
            self.logger.debug("[%s] Destination is not found for this message", mid)
            candidates = (
                 self.db.get_recent_slave_chats(TelegramChatID(message.chat.id), limit=5) or
                 get_linked_slave_chats()[:5]
            )
            if candidates:
                self.logger.debug("[%s] Candidate suggestions are found for this message: %s", mid, candidates)
                tg_err_msg = sync_reply_text(self.bot, message,
                                             self._("Error: No recipient specified.\n"
                                                    "Please reply to a previous message. (MS01)"),
                                             quote=True)
                self.channel.chat_binding.register_suggestions(update, candidates,
                                                               TelegramChatID(update.effective_chat.id),
                                                               TelegramMessageID(tg_err_msg.message_id))
            else:
                self.logger.debug("[%s] Candidate suggestions not found, give up.", mid)
                sync_reply_text(self.bot, message,
                                self._("Error: No recipient specified.\n"
                                       "Please reply to a previous message. (MS02)"),
                                quote=True)
        else:
            return self.process_telegram_message(update, context, destination, quote=quote, edited=edited)

    def process_telegram_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE,
                                 destination: EFBChannelChatIDStr, quote: bool = False,
                                 edited: Optional["MsgLog"] = None,
                                 selected_identity: Optional[SourceIdentity] = None) -> Message | None:
        """
        Process messages came from Telegram.

        Args:
            update: Telegram message update
            context: PTB update context
            destination: Destination of the message specified.
            quote: If the message shall quote another one
            edited: old message log entry if the message can be edited.
        """
        assert isinstance(update, Update)
        assert update.effective_message

        # Message ID for logging
        message_id = utils.message_id_to_str(update=update)

        message: Message = update.effective_message

        selected_target = None
        if quote and message.reply_to_message:
            target_log = self.db.get_msg_log(master_msg_id=utils.message_id_to_str(
                TelegramChatID(message.reply_to_message.chat_id),
                TelegramMessageID(message.reply_to_message.message_id)), include_managed_alt=True)
            if target_log and (target_log.aggregate or target_log.source_member):
                selected_target = self.members.select(update, context, target_log, destination, 'reply', selected_identity)
                if selected_target is None:
                    return
            elif selected_identity is not None:
                return self.bot.reply_error(update, self._(
                    'This selection has expired. Please retry the reply or /rm.'))

        channel, uid, gid = utils.chat_id_str_to_id(destination)
        if channel not in coordinator.slaves:
            return self.bot.reply_error(update,
                                        self._("Internal error: Slave channel “{0}” not found.").format(channel))

        m = ETMMsg()
        log_message = True
        slave_msg = None
        try:
            m.uid = MessageID(message_id)
            # Store Telegram message type
            m.type_telegram = mtype = get_msg_type(message)

            if self.TYPE_DICT.get(mtype, None):
                m.type = self.TYPE_DICT[mtype]
                self.logger.debug("[%s] EFB message type: %s", message_id, mtype)
            else:
                self.logger.info("[%s] Message type %s is not supported by ETM", message_id, mtype)
                log_message = False
                raise EFBMessageTypeNotSupported(
                    self._("{type_name} messages are not supported by EFB Telegram Master channel.")
                        .format(type_name=mtype.name))

            m.put_telegram_file(message)
            # Chat and author related stuff
            m.chat = self.chat_manager.get_chat(channel, uid, build_dummy=True)
            m.author = m.chat.self or m.chat.add_self()
            if message.from_user:
                m.telegram_sender_name = message.from_user.full_name

            m.deliver_to = coordinator.slaves[channel]

            if selected_target is not None:
                m.target = selected_target
            elif quote:
                self.attach_target_message(message, m, channel)
            # Type specific stuff
            self.logger.debug("[%s] Message type from Telegram: %s", message_id, mtype)

            if m.type not in coordinator.slaves[channel].supported_message_types:
                self.logger.info("[%s] Message type %s is not supported by channel %s",
                                 message_id, m.type.name, channel)
                raise EFBMessageTypeNotSupported(
                    self._("{type_name} messages are not supported by slave channel {channel_name}.")
                        .format(type_name=m.type.name,
                                channel_name=coordinator.slaves[channel].channel_name))

            # Convert message text and caption to markdown
            # Keep original text if what *_markdown_2 did is just escaping the text.
            msg_md_text = message.text and message.text_markdown_v2 or ""
            if message.text and msg_md_text == escape_markdown(message.text, version=2):
                msg_md_text = message.text
            msg_md_text = msg_md_text or ""

            msg_md_caption = message.caption and message.caption_markdown_v2 or ""
            if message.caption and msg_md_caption == escape_markdown(message.caption, version=2):
                msg_md_caption = message.caption
            msg_md_caption = msg_md_caption or ""

            # Flag for edited message
            if edited:
                m.edit = True
                text = msg_md_text or msg_md_caption

                m.uid = MessageID(edited.slave_message_id)
                if text.startswith(self.DELETE_FLAG):
                    coordinator.send_status(MessageRemoval(
                        source_channel=self.channel,
                        destination_channel=coordinator.slaves[channel],
                        message=m
                    ))
                    try:
                        operation, kwargs = removal_edit(get_msg_type(message).value,
                                                         (message.text or message.caption or "").removeprefix(self.DELETE_FLAG))
                        getattr(self.bot, operation)(chat_id=message.chat_id, message_id=message.message_id,
                                                    _sender_bot_id=edited.sender_bot_id, **kwargs)
                    except TelegramError:
                        sync_reply_text(self.bot, message, self._("Message is removed in remote chat."))
                    log_message = False
                    return
                self.logger.debug('[%s] Message is edited (%s)', m.uid, m.edit)
                if m.file_unique_id and m.file_unique_id != edited.file_unique_id:
                    self.logger.debug("[%s] Message media is edited (%s -> %s)", m.uid, edited.file_unique_id, m.file_unique_id)
                    m.edit_media = True

            if mtype in (TGMsgType.AnimatedSticker, TGMsgType.VideoSticker):
                m.vendor_specific[self.STICKER_VENDOR_KEY] = True

            # Enclose message as a Message object by message type.
            if mtype is TGMsgType.Text:
                m.text = msg_md_text
            elif mtype is TGMsgType.Photo:
                assert message.photo
                m.text = msg_md_caption
                m.mime = "image/jpeg"
                self._check_file_download(message.photo[-1])
            elif mtype in (TGMsgType.Sticker, TGMsgType.AnimatedSticker):
                assert message.sticker
                # Convert WebP to the more common PNG
                m.text = ""
                self._check_file_download(message.sticker)
            elif mtype is TGMsgType.Animation:
                assert message.animation
                m.text = msg_md_caption
                self.logger.debug("[%s] Telegram message is a \"Telegram GIF\".", message_id)
                m_filename = getattr(message.animation, "file_name", None) or None
                if m_filename and not m_filename.lower().endswith(".gif"):
                    m_filename += ".gif"
                m.filename = m_filename
                m.mime = message.animation.mime_type or m.mime
            elif mtype is TGMsgType.VideoSticker:
                assert message.sticker and message.sticker.is_video
                m.text = msg_md_caption
                self.logger.debug("[%s] Telegram message is a WebM sticker.", message_id)
                m_filename = getattr(message.sticker, "file_name", None) or "sticker"
                if m_filename and not m_filename.lower().endswith(".gif"):
                    m_filename += ".gif"
                m.filename = m_filename
                m.mime = "image/gif"
            elif mtype is TGMsgType.Document:
                assert message.document
                m.text = msg_md_caption
                self.logger.debug("[%s] Telegram message type is document.", message_id)
                m.filename = getattr(message.document, "file_name", None) or None
                m.mime = message.document.mime_type
                self._check_file_download(message.document)
            elif mtype is TGMsgType.Video:
                assert message.video
                m.text = msg_md_caption
                m.mime = message.video.mime_type
                self._check_file_download(message.video)
            elif mtype is TGMsgType.VideoNote:
                assert message.video_note
                m.text = msg_md_caption
                self._check_file_download(message.video_note)
            elif mtype is TGMsgType.Audio:
                assert message.audio
                m.text = "%s - %s\n%s" % (
                    message.audio.title, message.audio.performer, msg_md_caption)
                m.mime = message.audio.mime_type
                self._check_file_download(message.audio)
            elif mtype is TGMsgType.Voice:
                assert message.voice
                m.text = msg_md_caption
                m.mime = message.voice.mime_type
                self._check_file_download(message.voice)
            elif mtype is TGMsgType.Location:
                # TRANSLATORS: Message body text for location messages.
                assert message.location
                m.text = self._("Location")
                m.attributes = LocationAttribute(
                    message.location.latitude,
                    message.location.longitude
                )
            elif mtype is TGMsgType.Venue:
                assert message.venue
                m.text = f"📍 {message.venue.title}\n{message.venue.address}"
                m.attributes = LocationAttribute(
                    message.venue.location.latitude,
                    message.venue.location.longitude
                )
            elif mtype is TGMsgType.Contact:
                assert message.contact
                contact: Contact = message.contact
                m.text = self._("Shared a contact: {first_name} {last_name}\n{phone_number}").format(
                    first_name=contact.first_name, last_name=contact.last_name, phone_number=contact.phone_number
                )
            elif mtype is TGMsgType.Dice:
                assert message.dice
                m.text = f"{message.dice.emoji} = {message.dice.value}"
            else:
                raise EFBMessageTypeNotSupported(self._("Message type {0} is not supported.").format(mtype.name))

            slave_msg = coordinator.send_message(m)
            if slave_msg and slave_msg.uid:
                m.uid = slave_msg.uid
            else:
                m.uid = None
        except EFBChatNotFound as e:
            self.bot.reply_error(update, e.args[0] or self._("Chat is not found."))
        except EFBMessageTypeNotSupported as e:
            self.bot.reply_error(update, e.args[0] or self._("Message type is not supported."))
        except EFBOperationNotSupported as e:
            self.bot.reply_error(update,
                                 self._("Message editing is not supported.\n\n{exception!s}".format(exception=e)))
        except EFBException as e:
            self.bot.reply_error(update, self._("Message is not sent.\n\n{exception!s}".format(exception=e)))
            self.logger.exception("Message is not sent. (update: %s, exception: %s)", update, e)
        except Exception as e:
            self.bot.reply_error(update, self._("Message is not sent.\n\n{exception!r}".format(exception=e)))
            self.logger.exception("Message is not sent. (update: %s, exception: %s)", update, e)
        finally:
            if log_message:
                if slave_msg is None and not edited:
                    m.uid = None  # It was not delivered: its record gets the failure mark.
                self.db.add_or_update_message_log(m, update.effective_message)
                if m.file:
                    m.file.close()

    def attach_target_message(self, tg_msg: Message, etm_msg: ETMMsg, channel: ModuleID) -> ETMMsg:
        """Attach target message to an ETM message if possible"""
        reply_to = tg_msg.reply_to_message
        assert reply_to

        target_log = self.db.get_msg_log(
            master_msg_id=utils.message_id_to_str(
                TelegramChatID(reply_to.chat.id), TelegramMessageID(reply_to.message_id)), include_managed_alt=True)
        if not target_log or not target_log.slave_origin_uid:
            self.logger.error("[%s] Quoted message not found in database, give up quoting.",
                              tg_msg.message_id)
            return etm_msg
        target_channel, _, _ = utils.chat_id_str_to_id(EFBChannelChatIDStr(target_log.slave_origin_uid))
        if target_channel != channel:
            self.logger.error("[%s] Quoted message is sent to channel %s, but this message is sent to %s, give up quoting.",
                              tg_msg.message_id, target_channel, channel)
            return etm_msg
        if target_log.aggregate:
            # Aggregate targets are selected before processing the Telegram body.
            return etm_msg
        if target_log.source_member:
            member = target_log.source_member
            target_msg = self.members.resolve(target_log, (member['origin_uid'], member['source_id']))
            if target_msg is None:
                return etm_msg
        else:
            target_msg = target_log.build_etm_msg(self.chat_manager, recur=False)
        target_msg.target = None
        etm_msg.target = target_msg

        self.logger.debug("[%s] This message replies to another message of the same channel.\n"
                          "Chat ID: %s; Message ID: %s.",
                          tg_msg.message_id, target_msg.chat.uid, target_msg.uid)
        return etm_msg

    def _send_cached_chat_warning(self, update: Update,
                                  cache_key: TelegramChatID,
                                  cached_dest: EFBChannelChatIDStr) -> None:
        """Send warning about cached chat."""
        assert isinstance(update, Update)
        assert update.effective_message

        if self.channel.flag("send_to_last_chat") != "warn":
            return

        # Warn the user once every timeout threshold per Telegram group
        if not self.chat_dest_cache.is_warned(str(cache_key)):
            self.chat_dest_cache.set_warned(str(cache_key))

            dest_module, dest_chat_id, _ = utils.chat_id_str_to_id(cached_dest)
            dest_chat = self.chat_manager.get_chat(dest_module, dest_chat_id)
            if dest_chat:
                dest_name = dest_chat.full_name
            else:
                dest_name = cached_dest
            sync_reply_text(
                self.bot,
                update.effective_message,
                self._(
                    "This message is sent to “{dest}” with quick reply feature.\n"
                    "\n"
                    "Learn more about how this works, how to turn this feature off, "
                    "and how to stop this warning at {docs}."
                ).format(dest=dest_name,
                         docs="https://etm.1a23.studio/"),
                quote=True,
                disable_web_page_preview=True,
            )

    def _check_file_download(self, file_obj: Any) -> None:
        """
        Check if the file is available for download.

        Args:
            file_obj (telegram.File): PTB file object

        Raises:
            EFBMessageError: When file exceeds the maximum download size.
        """
        size = getattr(file_obj, "file_size", None)
        if size and not self.channel.flag("local_tdlib_api")\
                and size > FileSizeLimit.FILESIZE_DOWNLOAD:
            size_str = humanize.naturalsize(size)
            max_size_str = humanize.naturalsize(FileSizeLimit.FILESIZE_DOWNLOAD)
            raise EFBMessageError(
                self._(
                    "Attachment is too large ({size}). Maximum allowed by Telegram Bot API is {max_size}. (AT01)").format(
                    size=size_str, max_size=max_size_str))

    def delete_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE,
                       selected_identity: Optional[SourceIdentity] = None) -> Message | None:
        """Remove an arbitrary message from its remote chat.
        Triggered by command ``/rm``.
        """
        assert isinstance(update, Update)
        assert update.message

        message: Message = update.message
        if message.reply_to_message is None:
            return self.bot.reply_error(update, self._(
                "Reply /rm to a message to remove it from its remote chat."
            ))
        reply: Message = message.reply_to_message
        msg_log = self.db.get_msg_log(
            master_msg_id=utils.message_id_to_str(
                chat_id=TelegramChatID(reply.chat_id),
                message_id=TelegramMessageID(reply.message_id)), include_managed_alt=True)
        if not msg_log or msg_log.slave_message_id.startswith(self.db.FAIL_FLAG):
            return self.bot.reply_error(update, self._(
                "This message is not found in ETM database. You cannot remove it from its remote chat."
            ))
        aggregate = msg_log.aggregate
        try:
            if aggregate:
                origins = {child['origin_uid'] for child in aggregate['children']}
                if len(origins) != 1:
                    return self.bot.reply_error(update, self._('Cannot determine the source chat of this container.'))
                etm_msg = self.members.select(update, context, msg_log, origins.pop(), 'rm', selected_identity)
                if etm_msg is None:
                    return
            elif selected_identity is not None:
                return self.bot.reply_error(update, self._(
                    'This selection has expired. Please retry the reply or /rm.'))
            elif msg_log.source_member:
                source_member = msg_log.source_member
                etm_msg = self.members.resolve(msg_log, (source_member['origin_uid'], source_member['source_id']))
                if etm_msg is None:
                    return self.bot.reply_error(update, self._(
                        'This source message is no longer available here. Please retry the reply or /rm.'))
            else:
                etm_msg = msg_log.build_etm_msg(self.chat_manager)
        except UnpicklingError:
            return self.bot.reply_error(update, self._(
                "This message is not found in ETM database. You cannot remove it from its remote chat."
            ))
        dest_channel = coordinator.slaves.get(etm_msg.chat.module_id, None)
        if dest_channel is None:
            return self.bot.reply_error(update, self._(
                "Module of this message ({module_id}) could not be found, or is not a slave channel."
            ).format(module_id=etm_msg.chat.module_id))
        # noinspection PyBroadException
        try:
            coordinator.send_status(MessageRemoval(
                source_channel=self.channel, destination_channel=dest_channel, message=etm_msg
            ))
        except EFBException as e:
            self.logger.exception("Failed to remove message from remote chat. Message: %s; Error: %s", etm_msg, e)
            return sync_reply_text(self.bot, reply, self._(
                "Failed to remove this message from remote chat.\n\n{error!s}"
            ).format(error=e))
        except Exception as e:
            self.logger.exception("Failed to remove message from remote chat. Message: %s; Error: %s", etm_msg, e)
            return sync_reply_text(self.bot, reply, self._(
                "Failed to remove this message from remote chat.\n\n{error!r}"
            ).format(error=e))
        part = message_part(etm_msg)
        if part:
            # The remote chat removed the whole message, not only this part of it.
            first = copy.copy(etm_msg)
            # None: read from the log which message this is. EFB types the author as always set.
            first.author = None  # pyrefly: ignore[bad-assignment]
            if part["number"] > 1:
                first.uid = MessageID(str(etm_msg.uid).rsplit("_", 1)[0])
            self.channel.slave_messages.send_status(MessageRemoval(dest_channel, self.channel, first))
            return sync_reply_text(self.bot, message, self._("Message is removed in remote chat."))
        if aggregate or msg_log.source_member:
            origin = str(utils.chat_id_to_str(chat=etm_msg.chat))
            key = (origin, reply.chat_id, msg_log.master_message_thread_id)
            self.bot.live_aggregation.remove_source_member(key, (origin, str(etm_msg.uid)))
            return sync_reply_text(self.bot, message, self._("Message is removed in remote chat."))
        try:
            operation, kwargs = removal_edit(get_msg_type(reply).value, reply.text or reply.caption or "")
            getattr(self.bot, operation)(
                chat_id=reply.chat_id,
                message_id=reply.message_id,
                _sender_bot_id=msg_log.sender_bot_id,
                **kwargs,
            )
        except TelegramError:
            sync_reply_text(self.bot, reply, self._("Message is removed in remote chat."))

    def unsupported_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        assert isinstance(update, Update)
        assert update.effective_message

        message_type = get_msg_type(update.effective_message)
        self.bot.reply_error(
            update,
            self._("{type_name} messages are not supported by "
                   "EFB Telegram Master channel.")
                .format(type_name=message_type.name))
