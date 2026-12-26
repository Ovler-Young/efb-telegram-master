# coding=utf-8

import html
import io
import logging
import re
import shlex
import urllib.parse
import threading
import time
from collections.abc import Collection, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, suppress
from typing import Tuple, Dict, Optional, List, TYPE_CHECKING, IO, Union, Pattern, cast

import telegram  # lgtm [py/import-and-import-from]
from PIL import Image
from telegram import Update, Message, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatAction, ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.helpers import escape_markdown
from telegram.ext import ConversationHandler, CommandHandler, CallbackQueryHandler, CallbackContext, MessageHandler
from telegram.ext._utils.types import ConversationDict

from ehforwarderbot import coordinator, Channel, MsgType
from ehforwarderbot.channel import SlaveChannel
from ehforwarderbot.chat import SystemChatMember
from ehforwarderbot.exceptions import EFBChatNotFound, EFBOperationNotSupported
from ehforwarderbot.types import ModuleID, ChatID, MessageID
from . import utils
from .aggregate import MemberStatus, render_members
from .utils import DEFAULT_TIMEZONE, format_message_time
from .chat import ETMChatType, ETMGroupChat, build_topic_title, unpickle
from .constants import Emoji, Flags
from .locale_mixin import LocaleMixin
from .message import ETMMsg
from .msg_type import TGMsgType
from .outbound import HISTORY_REPLAY_KEY
from .ptb_compat import Filters, get_forwarded_chat, sync_reply_text
from .utils import EFBChannelChatIDStr, TelegramChatID, TelegramMessageID, TgChatMsgIDStr, TelegramTopicID

if TYPE_CHECKING:
    from . import TelegramChannel
    from .bot_manager import TelegramBotManager
    from .chat_object_cache import ChatObjectCacheManager
    from .db import DatabaseManager

__all__ = ['ChatBindingManager']


class ChatListStorage:
    """
    Storage for list of chats displayed in a message as inline buttons.

    Attributes:
        chats (List[ETMChat]): List of chats to display
        channels (Dict[str, SlaveChannel]): List of channels involved
        offset (int): Current offset to display
    """

    def __init__(self, chats: List[ETMChatType], offset: int = 0):
        self.__chats: List[ETMChatType] = []
        self.channels: Dict[ModuleID, SlaveChannel] = dict()
        self.chats = chats.copy()  # initialize chats with setter.
        self.offset: int = offset
        self.update: Optional[Update] = None
        self.candidates: Optional[List[EFBChannelChatIDStr]] = None
        # None = auto (backfill on first link, skip on relink)
        # True = always backfill, False = never backfill
        self.backfill_mode: Optional[bool] = None

    @property
    def length(self) -> int:
        return len(self.chats)

    @property
    def chats(self) -> List[ETMChatType]:
        return self.__chats

    @chats.setter
    def chats(self, value: List[ETMChatType]):
        self.__chats = value
        self.channels = dict()
        for i in value:
            if i.module_id not in self.channels and i.module_id in coordinator.slaves:
                self.channels[i.module_id] = coordinator.slaves[i.module_id]

    def set_chat_suggestion(self, update: Update):
        """Set suggestion message without recipient indicated."""
        assert isinstance(update, Update)
        self.update = update


class ChatBindingManager(LocaleMixin):
    """
    Manages chat bindings (links), generation of chat heads, and chat recipient suggestion.
    """

    # Message storage
    msg_storage: Dict[Tuple[TelegramChatID, TelegramMessageID], ChatListStorage] = dict()
    logger: logging.Logger = logging.getLogger(__name__)

    # Consts
    TELEGRAM_MIN_PROFILE_PICTURE_SIZE = 256
    MAX_LEN_CHAT_TITLE = 255
    MAX_LEN_CHAT_DESC = 255
    MAX_LEN_SYNCED_TITLE = 128  # Telegram's limit for topic names and group titles
    CUT_NAME_MODULE = "milkice.qq"  # QQ cuts the group names it sends to 30 bytes
    MAX_LEN_CAPTION = 1023  # from 1024 on, the bot manager adds the full caption as a file
    FORUM_RELINK_THRESHOLD = 960_000
    PHOTO_CHECK_INTERVAL = 24 * 3600.0  # channels report no picture changes, so pictures are compared this often
    SWEEP_PHOTO_WAIT = 120.0  # a stalled download must not hold up the sweep for longer than this
    SWEEP_START_DELAY = 60.0  # lets the channels connect before their chats are listed
    SWEEP_INTERVAL = 24 * 3600.0
    PIN_INTERVAL = 30.0  # seems pinning message has a special rate limit but I didn't find the official documentation
    display_timezone = DEFAULT_TIMEZONE

    def __init__(self, channel: 'TelegramChannel'):
        self.channel: 'TelegramChannel' = channel
        self.display_timezone = channel.flag.timezone
        self._history_ownership_swept = False
        self.bot: 'TelegramBotManager' = channel.bot_manager
        self.db: 'DatabaseManager' = channel.db
        self.chat_manager: 'ChatObjectCacheManager' = channel.chat_manager
        self._topic_mutex = threading.RLock()
        self._forum_limit_warned: set[int] = set()
        self._forum_limit_warned_lock = threading.Lock()
        self._history_migration_locks_lock = threading.Lock()
        self._history_migration_locks: Dict[Tuple[int, Optional[TelegramTopicID]], threading.Lock] = {}
        self._history_migration_thread: Optional[threading.Thread] = None
        self._synced_titles: dict[EFBChannelChatIDStr, str] = {}
        self._photo_checked_at: dict[EFBChannelChatIDStr, float] = {}
        self._pin_lock = threading.Lock()
        self.title_sync_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ETM title sync")
        self.chat_sweep_stopped = threading.Event()

        # Link handler
        non_edit_filter = Filters.update.message | Filters.update.channel_post
        self.bot.dispatcher.add_handler(
            CommandHandler("link", self.bot.as_async_callback(self.link_chat_show_list), filters=non_edit_filter))
        self.link_handler = ConversationHandler(
            entry_points=[],
            states={
                Flags.LINK_CONFIRM: [CallbackQueryHandler(self.bot.as_async_callback(self.link_chat_confirm))],
                Flags.LINK_EXEC: [CallbackQueryHandler(self.bot.as_async_callback(self.link_chat_exec))],
            },
            fallbacks=[CallbackQueryHandler(self.bot.as_async_callback(self.bot.session_expired))],
            per_message=True,
            per_chat=True,
            per_user=False
        )
        self.bot.dispatcher.add_handler(self.link_handler)

        # Chat head handler
        self.bot.dispatcher.add_handler(
            CommandHandler("chat", self.bot.as_async_callback(self.start_chat_list), filters=non_edit_filter))
        self.chat_head_handler = ConversationHandler(
            entry_points=[],
            states={
                Flags.CHAT_HEAD_CONFIRM: [CallbackQueryHandler(self.bot.as_async_callback(self.make_chat_head))],
            },
            fallbacks=[CallbackQueryHandler(self.bot.as_async_callback(self.bot.session_expired))],
            per_message=True,
            per_chat=True,
            per_user=False
        )
        self.bot.dispatcher.add_handler(self.chat_head_handler)

        # Unlink all
        self.bot.dispatcher.add_handler(
            CommandHandler("unlink_all", self.bot.as_async_callback(self.unlink_all)))

        # Recipient suggestion
        self.suggestion_handler: ConversationHandler = ConversationHandler(
            entry_points=[],
            states={Flags.SUGGEST_RECIPIENTS: [CallbackQueryHandler(self.bot.as_async_callback(self.suggested_recipient))]},
            fallbacks=[CallbackQueryHandler(self.bot.as_async_callback(self.bot.session_expired))],
            per_message=True,
            per_chat=True,
            per_user=False
        )

        self.bot.dispatcher.add_handler(self.suggestion_handler)

        # Update group title and profile picture
        self.bot.dispatcher.add_handler(CommandHandler('update_info', self.bot.as_async_callback(self.update_group_info)))
        self.bot.dispatcher.add_handler(CommandHandler('init_topics', self.bot.as_async_callback(self.topic_migration)))
        self.bot.dispatcher.add_handler(CommandHandler('relink', self.bot.as_async_callback(self.relink_forum)))

        self.bot.dispatcher.add_handler(
            MessageHandler(Filters.status_update.migrate, self.bot.as_async_callback(self.chat_migration)))
        self.bot.dispatcher.add_handler(
            MessageHandler(Filters.status_update.new_chat_members, self.bot.as_async_callback(self.chat_joined)))
        self.bot.dispatcher.add_handler(
            MessageHandler(Filters.status_update.left_chat_member, self.bot.as_async_callback(self.chat_left)))
        # In group 0, the first handler takes every update that is not from an admin, so the bot's own too.
        self.bot.dispatcher.add_handler(
            MessageHandler(Filters.status_update.pinned_message & Filters.user(user_id=self._get_bot_user().id),
                           self.bot.as_async_callback(self.delete_pin_line)), group=-3)
        self.resume_pending_history_migrations()

    @staticmethod
    def _set_conversation_state(handler: ConversationHandler, key: Tuple[int, ...], state: object) -> None:
        conversations = getattr(handler, "_conversations", None)
        if conversations is None:
            conversations = getattr(handler, "conversations")
        conversations = cast(ConversationDict, conversations)
        conversations[key] = state

    @staticmethod
    def _clear_conversation_state(handler: ConversationHandler, key: Tuple[int, ...]) -> None:
        conversations = getattr(handler, "_conversations", None)
        if conversations is None:
            conversations = getattr(handler, "conversations")
        conversations = cast(ConversationDict, conversations)
        conversations.pop(key, None)

    def _get_bot_user(self) -> telegram.User:
        bot_user = self.bot.me
        if bot_user is None:
            bot_user = self.bot.get_me()
            self.bot.me = bot_user
        return bot_user

    def pre_link_check(self, message: Message):
        """Check if the bot would work properly in a linked group.
        If potential error is found, reply error messages to the user.

        Args:
            message: /link command message.
        """
        err_msg = []

        # self.bot.me is not refreshed after startup, need to refresh it here
        # to check if user has updated the setting with bot father.
        # Assuming user will not revert the settings back.

        # Refresh bot status if any of the settings is not enabled.
        bot_user = self._get_bot_user()
        if not bot_user.can_join_groups or not bot_user.can_read_all_group_messages:
            bot_user = self.bot.get_me()
            self.bot.me = bot_user

        if not bot_user.can_join_groups:
            err_msg.append(self._(
                "This bot cannot join groups. "
                "Chat linking might not work properly. "
                "Please enable this setting with @BotFather."
            ))
        if not bot_user.can_read_all_group_messages:
            err_msg.append(self._(
                "This bot cannot read all messages in a group chat. "
                "Message delivery in linked groups might not work properly. "
                "Please adjust my privacy settings with @BotFather."
            ))

        if err_msg:
            sync_reply_text(self.bot, message, "\n".join(err_msg))

    def link_chat_show_list(self, update: Update, context: CallbackContext):
        """
        Show the list of available chats for linking.
        Triggered by `/link`.

        When triggered in private chat, it shows all chats available,
        or list of remote chats linked to the group otherwise.
        If no chat is linked to this group, then the bot messages
        the full list privately.
        """
        assert isinstance(update, Update)
        assert update.effective_message

        args = context.args or []
        message: Message = update.effective_message

        # Perform pre-link check
        self.pre_link_check(message)

        # Send link confirmation message when replying to a Telegram message
        # that is recorded in database.
        if message.reply_to_message:
            rtm: Message = message.reply_to_message
            msg_log = self.db.get_msg_log(
                master_msg_id=utils.message_id_to_str(
                    chat_id=TelegramChatID(rtm.chat_id),
                    message_id=TelegramMessageID(rtm.message_id)
                ), include_managed_alt=True
            )
            if msg_log:
                if msg_log.aggregate:
                    origins = {child['origin_uid'] for child in msg_log.aggregate['children']}
                    if len(origins) != 1:
                        return self.bot.reply_error(update, self._('Cannot determine the source chat of this container.'))
                    origin_uid = origins.pop()
                else:
                    origin_uid = msg_log.slave_origin_uid
                channel_id, chat_id, _ = utils.chat_id_str_to_id(EFBChannelChatIDStr(origin_uid))
                chat: ETMChatType = self.chat_manager.get_chat(channel_id, chat_id, build_dummy=True)
                tg_chat_id = TelegramChatID(message.chat_id)
                tg_msg_id = TelegramMessageID(
                    sync_reply_text(self.bot, message, self._("Processing..."), _force_main_bot=True).message_id
                )
                storage_id: Tuple[TelegramChatID, TelegramMessageID] = (tg_chat_id, tg_msg_id)
                self._set_conversation_state(self.link_handler, storage_id, Flags.LINK_EXEC)
                self.msg_storage[storage_id] = ChatListStorage([chat])
                return self.build_link_action_message(chat, tg_chat_id, tg_msg_id)
            if message.message_thread_id:
                topic = message.message_thread_id
                if topic:
                    slave_origin_uid = self.db.get_topic_slave(
                        topic_chat_id=TelegramChatID(message.chat_id),
                        message_thread_id=TelegramTopicID(topic)
                    )
                    if slave_origin_uid:
                        channel_id, chat_id, _ = utils.chat_id_str_to_id(slave_origin_uid)
                        topic_chat: ETMChatType = self.chat_manager.get_chat(channel_id, chat_id, build_dummy=True)
                        topic_tg_chat_id = TelegramChatID(message.chat_id)
                        topic_tg_msg_id = TelegramMessageID(
                            sync_reply_text(self.bot, message, self._("Processing..."), _force_main_bot=True).message_id
                        )
                        topic_storage_id: Tuple[TelegramChatID, TelegramMessageID] = (topic_tg_chat_id, topic_tg_msg_id)
                        self._set_conversation_state(self.link_handler, topic_storage_id, Flags.LINK_EXEC)
                        self.msg_storage[topic_storage_id] = ChatListStorage([topic_chat])
                        return self.build_link_action_message(topic_chat, topic_tg_chat_id, topic_tg_msg_id)

        if message.chat.type != ChatType.PRIVATE:
            links = self.db.get_chat_assoc(
                master_uid=utils.chat_id_to_str(self.channel.channel_id, ChatID(str(message.chat.id))))
            if links:
                return self.link_chat_gen_list(TelegramChatID(message.chat.id), pattern=" ".join(args),
                                               chats=links, filter_availability=False)
        elif (forwarded_chat := get_forwarded_chat(message)) and forwarded_chat.type == ChatType.CHANNEL:
            chat_id = ChatID(str(forwarded_chat.id))
            links = self.db.get_chat_assoc(
                master_uid=utils.chat_id_to_str(self.channel.channel_id, chat_id))
            if links:
                return self.link_chat_gen_list(TelegramChatID(message.chat.id),
                                               pattern=" ".join(args),
                                               chats=links, filter_availability=False)
        assert message.from_user
        return self.link_chat_gen_list(TelegramChatID(message.from_user.id), pattern=" ".join(args))

    def slave_chats_pagination(self, storage_id: Tuple[TelegramChatID, TelegramMessageID],
                               offset: int = 0,
                               pattern: Optional[str] = "",
                               source_chats: Optional[List[EFBChannelChatIDStr]] = None,
                               filter_availability: bool = True) \
            -> Tuple[List[str], List[List[InlineKeyboardButton]]]:
        """
        Generate a list of (list of) `InlineKeyboardButton`s of chats in slave channels,
        based on the status of message located by `storage_id` and the paging from
        `offset` value.

        Args:
            pattern: Regular expression filter for chat details
            storage_id (Tuple[int, int]): Message_storage ID for generating the buttons list.
            offset (int): Offset for pagination
            source_chats (Optional[List[str]]): A list of chats used to generate the pagination list.
                Each str is in the format of "{channel_id}.{chat_uid}".
            filter_availability (bool): Whether to filter chats based on the availabilities.
                Only works when ``source_chats`` is specified.

        Returns:
            Tuple[List[str], List[List[telegram.InlineKeyboardButton]]]:
                A tuple: legend, chat_btn_list
                `legend` is the legend of all Emoji headings in the entire list.
                `chat_btn_list` is a list which can be fit into `telegram.InlineKeyboardMarkup`.
        """
        self.logger.debug("Generating pagination of chats.\nStorage ID: %s; Offset: %s; Filter: %s; Source chats: %s;",
                          storage_id, offset, pattern, source_chats)
        legend: List[str] = [
            self._("{0}: Linked").format(Emoji.LINK),
            self._("{0}: User").format(Emoji.USER),
            self._("{0}: Group").format(Emoji.GROUP),
        ]

        chat_list: Optional[ChatListStorage] = self.msg_storage.get(storage_id, None)

        if chat_list is None or chat_list.length == 0:
            # Generate the full chat list first
            re_filter: Union[str, Pattern, None] = None
            if pattern:
                self.logger.debug("Filter pattern: %s", pattern)
                escaped_pattern = re.escape(pattern)
                # Use simple string match if no regex significance is found.
                if pattern == escaped_pattern:
                    re_filter = pattern
                else:
                    # Use simple string match if regex provided is invalid
                    try:
                        re_filter = re.compile(pattern, re.DOTALL | re.IGNORECASE)
                    except re.error:
                        re_filter = pattern
            chats: List[ETMChatType] = []
            if source_chats:
                for s_chat in source_chats:
                    channel_id, chat_uid, _ = utils.chat_id_str_to_id(s_chat)
                    with suppress(NameError):
                        coordinator.get_module_by_id(channel_id)
                    chat = self.chat_manager.get_chat(channel_id, chat_uid, build_dummy=not filter_availability)
                    if not chat:
                        self.logger.debug("slave_chats_pagination with chat list: Chat %s not found.", s_chat)
                        continue
                    if chat.match(re_filter):
                        chats.append(chat)
            else:
                for etm_chat in self.chat_manager.all_chats:
                    if etm_chat.match(re_filter):
                        chats.append(etm_chat)

            chats.sort(key=lambda a: a.last_message_time, reverse=True)
            chat_list = self.msg_storage[storage_id] = ChatListStorage(chats, offset)

        # self._db_update_slave_chats_cache(chat_list.chats)

        for ch in chat_list.channels.values():
            legend.append(f"{ch.channel_emoji}: {ch.channel_name}")

        # Build inline button list
        chat_btn_list: List[List[InlineKeyboardButton]] = []
        chats_per_page = self.channel.flag("chats_per_page")
        for idx in range(offset, min(offset + chats_per_page, chat_list.length)):
            chat = chat_list.chats[idx]
            if chat.linked:
                mode = Emoji.LINK
            else:
                mode = ""
            chat_type = chat.chat_type_emoji
            chat_name = chat.long_name
            button_text = f"{chat.channel_emoji}{chat_type}{mode}: {chat_name}"
            button_callback = f"chat {idx}"
            chat_btn_list.append([InlineKeyboardButton(button_text, callback_data=button_callback)])

        # Pagination
        page_number_row: List[InlineKeyboardButton] = []

        if offset - chats_per_page >= 0:
            page_number_row.append(InlineKeyboardButton(self._("< Prev"),
                                                        callback_data=f"offset {offset - chats_per_page}"))
        page_number_row.append(InlineKeyboardButton(self._("Cancel"),
                                                    callback_data=Flags.CANCEL_PROCESS))
        if offset + chats_per_page < chat_list.length:
            page_number_row.append(InlineKeyboardButton(self._("Next >"),
                                                        callback_data=f"offset {offset + chats_per_page}"))
        chat_btn_list.append(page_number_row)

        return legend, chat_btn_list

    def link_chat_gen_list(self, chat_id: TelegramChatID,
                           message_id: Optional[TelegramMessageID] = None, offset: int = 0,
                           pattern: str = "", chats: Optional[List[EFBChannelChatIDStr]] = None,
                           filter_availability: bool = True):
        """
        Generate the list for chat linking, and update it to a message.

        Args:
            chat_id: Chat ID
            message_id: ID of message to be updated, None to send a new message.
            offset: Offset for pagination.
            pattern (str): Regex expression to filter chats.
            chats (List[str]): Specified chats to link
            filter_availability (bool): Whether to show only chats that are available.
                Only works when ``chats`` are specified.

        Returns:
            int: The next state
        """

        if message_id is None:
            message_id = self.bot.send_message(chat_id, self._("Processing..."), _force_main_bot=True).message_id
        self.bot.send_chat_action(chat_id, ChatAction.TYPING)
        if chats:
            msg_text = self._("This Telegram group is currently linked with...")
        else:
            msg_text = self._("Please choose the chat you want to link with...")
        msg_text += self._("\n\nLegend:\n")

        legend, chat_btn_list = self.slave_chats_pagination((chat_id, message_id),
                                                            offset,
                                                            pattern=pattern,
                                                            source_chats=chats,
                                                            filter_availability=filter_availability)
        for i in legend:
            msg_text += "%s\n" % i

        self.bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=msg_text,
                                   reply_markup=InlineKeyboardMarkup(chat_btn_list))

        self._set_conversation_state(self.link_handler, (chat_id, message_id), Flags.LINK_CONFIRM)

        return Flags.LINK_CONFIRM

    def link_chat_confirm(self, update: Update, context: CallbackContext) -> int:
        """
        Confirmation of chat linking. Triggered by callback message on status `Flags.CONFIRM_LINK`.

        A part of ``/link`` conversation handler.

        Returns:
            int: Next status
        """
        assert isinstance(update, Update)
        assert update.effective_chat
        assert update.effective_message
        assert update.callback_query
        assert update.callback_query.data

        tg_chat_id = TelegramChatID(update.effective_chat.id)
        tg_msg_id = TelegramMessageID(update.effective_message.message_id)
        callback_uid: str = update.callback_query.data
        if callback_uid.split()[0] == "offset":
            # Offer a new page of chats
            self.bot.answer_callback_query(update.callback_query.id)
            return self.link_chat_gen_list(tg_chat_id, message_id=tg_msg_id, offset=int(callback_uid.split()[1]))

        if callback_uid == Flags.CANCEL_PROCESS:
            # Terminate the process
            txt = self._("Cancelled.")
            self.bot.edit_message_text(text=txt,
                                       chat_id=tg_chat_id,
                                       message_id=tg_msg_id)
            self.msg_storage.pop((tg_chat_id, tg_msg_id), None)
            self.bot.answer_callback_query(update.callback_query.id)
            return ConversationHandler.END

        if callback_uid[:4] != "chat":
            # The only possible command now is "chat".
            txt = self._("Invalid parameter ({0}). (IP01)").format(callback_uid)
            self.bot.edit_message_text(text=txt,
                                       chat_id=tg_chat_id,
                                       message_id=tg_msg_id)
            self.msg_storage.pop((tg_chat_id, tg_msg_id), None)
            self.bot.answer_callback_query(update.callback_query.id)
            return ConversationHandler.END

        callback_idx: int = int(callback_uid.split()[1])
        chat: ETMChatType = self.msg_storage[(tg_chat_id, tg_msg_id)].chats[callback_idx]

        self.build_link_action_message(chat, tg_chat_id, tg_msg_id)

        self.bot.answer_callback_query(update.callback_query.id)
        return Flags.LINK_EXEC

    def build_link_action_message(self, chat: ETMChatType,
                                  tg_chat_id: TelegramChatID,
                                  tg_msg_id: TelegramMessageID):
        chat_display_name = chat.full_name
        self.msg_storage[(tg_chat_id, tg_msg_id)].chats = [chat]
        txt = self._("You've selected chat {0}.").format(html.escape(chat_display_name))
        if chat.linked:
            txt += self._("\nThis chat has already linked to Telegram.")
        txt += self._("\nWhat would you like to do?\n\n"
                      "<i>* If the link button doesn't work for you, please try to link manually.</i>")
        bot_username = self._get_bot_user().username
        assert bot_username is not None
        link_url = f"https://telegram.me/{bot_username}?" \
                   f"startgroup={urllib.parse.quote(utils.b64en(utils.message_id_to_str(tg_chat_id, tg_msg_id)))}"
        self.logger.debug("Telegram start trigger for linking chat: %s", link_url)
        if chat.linked:
            btn_list = [InlineKeyboardButton(self._("Relink"), url=link_url),
                        InlineKeyboardButton(self._("Restore"), callback_data="unlink 0")]
        else:
            btn_list = [InlineKeyboardButton(self._("Link"), url=link_url)]
        btn_list.append(InlineKeyboardButton(self._("Manual {link_or_relink}")
                                             .format(link_or_relink=btn_list[0].text),
                                             callback_data="manual_link 0"))
        buttons = [btn_list,
                   [InlineKeyboardButton(self._("Cancel"), callback_data=Flags.CANCEL_PROCESS)]]

        self.bot.edit_message_text(text=txt,
                                   chat_id=tg_chat_id,
                                   message_id=tg_msg_id,
                                   reply_markup=InlineKeyboardMarkup(buttons),
                                   parse_mode='HTML')

    def link_chat_exec(self, update: Update, context: CallbackContext) -> int:
        """
        Action to link a chat. Triggered by callback message with status `Flags.LINK_EXEC`.
        """
        assert isinstance(update, Update)
        assert update.effective_chat
        assert update.effective_message
        assert update.callback_query
        assert update.callback_query.data

        tg_chat_id = TelegramChatID(update.effective_chat.id)
        tg_msg_id = TelegramMessageID(update.effective_message.message_id)
        callback_uid = update.callback_query.data

        if callback_uid == Flags.CANCEL_PROCESS:
            txt = self._("Cancelled.")
            self.bot.edit_message_text(text=txt, chat_id=tg_chat_id, message_id=tg_msg_id)
            self.msg_storage.pop((tg_chat_id, tg_msg_id), None)
            self.bot.answer_callback_query(update.callback_query.id)
            return ConversationHandler.END

        cmd, chat_lid = callback_uid.split()
        chat: ETMChatType = self.msg_storage[(tg_chat_id, tg_msg_id)].chats[int(chat_lid)]
        chat_display_name = chat.full_name
        if cmd == "unlink":
            chat.unlink()
            txt = self._('Chat {} is restored.').format(chat_display_name)
            self.bot.edit_message_text(text=txt, chat_id=tg_chat_id, message_id=tg_msg_id)
        elif cmd == "manual_link":
            txt = self._("To link {chat_display_name} manually, please:\n\n"
                         "1. Add me to the Telegram Group you want to link to.\n"
                         "2. Send one of the following codes:\n\n"
                         "<code>/start {code}</code>\n"
                         "<code>/start {code} true</code>\n"
                         "<code>/start {code} false</code>\n\n"
                         "<i>* The second argument can override backfill behaviour:</i>\n"
                         "<i>* true/on/1  -> always backfill</i>\n"
                         "<i>* false/off/0 -> never backfill</i>\n"
                         "3. Then I would notify you if the chat is linked successfully.\n"
                         "\n"
                         "<i>* To link a channel, send one of the codes above to your channel, "
                         "and forward it to the bot. Note that the bot will not process any "
                         "message others sent in channels.</i>") \
                .format(chat_display_name=html.escape(chat_display_name),
                        code=html.escape(utils.b64en(utils.message_id_to_str(tg_chat_id, tg_msg_id))))
            self.bot.edit_message_text(text=txt, chat_id=tg_chat_id, message_id=tg_msg_id,
                                       reply_markup=InlineKeyboardMarkup(
                                           [[InlineKeyboardButton(self._("Cancel"),
                                                                  callback_data=Flags.CANCEL_PROCESS)]]),
                                       parse_mode='HTML')
            return Flags.LINK_EXEC
        else:
            txt = self._("Command ‘{command}’ ({query}) is not recognised, please try again.") \
                .format(command=cmd, query=callback_uid)
            self.bot.edit_message_text(text=txt, chat_id=tg_chat_id, message_id=tg_msg_id)
        self.bot.answer_callback_query(update.callback_query.id)
        self.msg_storage.pop((tg_chat_id, tg_msg_id), None)
        return ConversationHandler.END

    def link_chat(self, update: Update, args: Optional[List[str]]):
        """Actual code of linking a chat by manipulating database.
        Triggered by ``/start BASE64(msg_id_to_str(chat_id, msg_id))``.
        """
        assert isinstance(update, Update)
        assert update.message
        assert update.effective_message
        assert update.effective_chat
        assert args

        resolved_args = list(args)
        message_text = update.effective_message.text
        if isinstance(message_text, str) and message_text:
            try:
                raw_args = shlex.split(message_text)[1:]
            except ValueError:
                raw_args = message_text.split()[1:]
            if len(raw_args) > len(resolved_args):
                resolved_args = raw_args

        try:
            msg_id = utils.message_id_str_to_id(TgChatMsgIDStr(utils.b64de(resolved_args[0])))
            storage_key = (TelegramChatID(int(msg_id[0])), TelegramMessageID(int(msg_id[1])))
            data = self.msg_storage[storage_key]
        except KeyError:
            return sync_reply_text(self.bot, update.message, self._("Session expired or unknown parameter. (SE02)"))
        chat: ETMChatType = data.chats[0]
        is_relink = chat.linked
        chat_display_name = chat.full_name
        slave_channel, slave_chat_uid = chat.module_id, chat.uid
        chat_uid = utils.chat_id_to_str(slave_channel, slave_chat_uid)
        try:
            coordinator.get_module_by_id(slave_channel)
        except NameError:
            self.bot.edit_message_text(
                text=self._("{module_id} is not activated in current profile. "
                            "It cannot be linked.").format(module_id=slave_channel),
                chat_id=storage_key[0],
                message_id=storage_key[1])

        # Use channel ID if command is forwarded from a channel.
        forwarded_chat = get_forwarded_chat(update.effective_message)
        if forwarded_chat and forwarded_chat.type == ChatType.CHANNEL:
            tg_chat_to_link = forwarded_chat
        else:
            tg_chat_to_link = update.effective_chat

        # Optional second argument can override backfill behaviour:
        #   true/on/1  -> always backfill
        #   false/off/0 -> never backfill
        backfill_override: Optional[bool] = None
        if len(resolved_args) >= 2:
            flag = resolved_args[1].strip().lower()
            if flag in ("true", "on", "yes", "1"):
                backfill_override = True
            elif flag in ("false", "off", "no", "0"):
                backfill_override = False

        txt = self._('Trying to link chat {0}...').format(chat_display_name)
        msg = self.bot.send_message(tg_chat_to_link.id, text=txt)

        chat.link(self.channel.channel_id, ChatID(str(tg_chat_to_link.id)), self.channel.flag("multiple_slave_chats"))
        self.db.remove_topic_assoc(
            slave_uid=chat_uid,
        )

        thread_id = None
        if tg_chat_to_link.is_forum:
            thread_id = self.create_topic(slave_uid=chat_uid, telegram_chat_id=TelegramChatID(tg_chat_to_link.id))
            if not thread_id:
                self.bot.send_message(
                    msg.chat.id,
                    self._(
                        "Failed to create topic for {name} in the group.\n"
                        "Please make sure the bot has the right.\n"
                        "You can send /init_topics to create again."
                    ).format(name=chat_display_name),
                    reply_to_message_id=msg.message_id)
                thread_id = None
            else:
                try:
                    self._update_single_topic_info(TelegramChatID(tg_chat_to_link.id), thread_id, chat_uid)
                except Exception as e:
                    self.logger.warning("Auto update group info failed for %s: %s", chat_display_name, e)

        txt = self._("Chat {0} is now linked.").format(chat_display_name)
        self.bot.edit_message_text(
            text=txt,
            chat_id=msg.chat.id,
            message_id=msg.message_id,
            _sender_bot_id=getattr(msg, 'sender_bot_id', None),
        )

        self.bot.edit_message_text(chat_id=storage_key[0],
                                   message_id=storage_key[1],
                                   text=txt)
        backfill_mode = data.backfill_mode  # None=auto, True=always, False=never
        if backfill_override is not None:
            backfill_mode = backfill_override
        self.msg_storage.pop(storage_key, None)
        self._clear_conversation_state(self.link_handler, storage_key)

        # migrate history
        # auto:   backfill on first link, send history link on relink
        # True:   always backfill (even on relink)
        # False:  skip both (user opted out)
        do_backfill = (backfill_mode is True) or (backfill_mode is None and not is_relink)
        do_history_link = (backfill_mode is None and is_relink)

        if do_backfill:
            try:
                self.migrate_chat_history(chat_uid, tg_chat_to_link.id, thread_id, storage_key)
            except Exception as e:
                self.logger.warning("History migration failed for %s: %s", chat_display_name, e)
                try:
                    notice_kwargs = {
                        'chat_id': tg_chat_to_link.id,
                        'text': self._("⚠️ History backfill failed, but the chat is linked."),
                        'disable_notification': True
                    }
                    if thread_id:
                        notice_kwargs['message_thread_id'] = thread_id
                    self.bot.send_message(**notice_kwargs)
                except Exception:
                    pass
        elif do_history_link:
            self.send_history_link(chat_uid, tg_chat_to_link.id, storage_key, thread_id)

    def send_history_link(self, slave_chat_id: EFBChannelChatIDStr,
                          tg_chat_id: int, storage_key: Tuple[int, int],
                          thread_id: Optional[TelegramTopicID] = None,
                          empty_history: bool = False):
        """Send a history backfill status message."""
        try:
            if empty_history:
                text = self._("No historical messages were available to backfill.")
            else:
                original_chat_id_int = int(storage_key[0])
                original_msg_id = int(storage_key[1])

                if str(original_chat_id_int).startswith("-100"):
                    # Supergroup: remove '-100' prefix and use /c/{short_id}/{msg_id}
                    short_id = str(original_chat_id_int)[4:]
                    link = f"https://t.me/c/{short_id}/{original_msg_id}"
                elif str(original_chat_id_int).startswith("-"):
                    # Regular group: use group link format
                    link = f"https://t.me/{abs(original_chat_id_int)}/{original_msg_id}"
                else:
                    # Channel or user: fallback to /c/{id}/{msg_id}
                    link = f"https://t.me/c/{original_chat_id_int}/{original_msg_id}"

                text = self._("This chat was previously linked. History messages are not migrated. "
                              "You can view previous messages here: {link}").format(link=link)

            kwargs = {
                'chat_id': tg_chat_id,
                'text': text,
                'disable_notification': True
            }
            if thread_id:
                kwargs['message_thread_id'] = thread_id
            self.bot.send_message(**kwargs)
            return True

        except Exception as e:
            self.logger.warning("Failed to send history link for %s: %s", slave_chat_id, e)
            return False

    def warn_forum_limit(self, chat_id: int, message_id: int) -> None:
        """Privately remind the primary admin once when a linked forum approaches the limit."""
        try:
            if message_id < self.FORUM_RELINK_THRESHOLD:
                return
            with self._forum_limit_warned_lock:
                if chat_id in self._forum_limit_warned:
                    return
            master_uid = utils.chat_id_to_str(self.channel.channel_id, ChatID(str(chat_id)))
            if not self.db.get_chat_assoc(master_uid=master_uid):
                return
            with self._forum_limit_warned_lock:
                if chat_id in self._forum_limit_warned:
                    return
                self._forum_limit_warned.add(chat_id)
            try:
                self.bot.send_main_notification(
                    self.channel.config['admins'][0],
                    self._("Forum {chat_id} has reached message ID {message_id}. "
                           "Create a new forum and run /relink {chat_id} there.").format(
                        chat_id=chat_id, message_id=message_id),
                )
            except Exception:
                with self._forum_limit_warned_lock:
                    self._forum_limit_warned.discard(chat_id)
                raise
        except Exception as e:
            self.logger.warning("Could not send forum relink warning for %s: %s", chat_id, e)

    def relink_forum(self, update: Update, context: CallbackContext):
        """Move a forum's remote-chat bindings into this new forum without history backfill."""
        assert isinstance(update, Update)
        assert update.effective_message
        assert update.effective_chat
        if not update.effective_chat.is_forum:
            return self.bot.reply_error(update, self._('Run /relink inside the new forum group.'))
        new_chat_id = TelegramChatID(update.effective_chat.id)
        if context.args == ["repair"]:
            return self.repair_forum_history(update, new_chat_id)
        if not context.args or len(context.args) != 1:
            return self.bot.reply_error(update, self._('Usage: /relink <old_forum_id> or /relink repair'))
        try:
            old_chat_id = TelegramChatID(int(context.args[0]))
        except ValueError:
            return self.bot.reply_error(update, self._('The old forum ID must be a number.'))
        if old_chat_id == new_chat_id:
            return self.bot.reply_error(update, self._('The old and new forum must be different.'))
        try:
            if not self.bot.get_chat_info(old_chat_id).is_forum:
                return self.bot.reply_error(update, self._('The old group is not a forum.'))
        except TelegramError as e:
            return self.bot.reply_error(update, self._('Unable to access the old forum: {error}').format(error=e))

        old_master_uid = utils.chat_id_to_str(self.channel.channel_id, ChatID(str(old_chat_id)))
        new_master_uid = utils.chat_id_to_str(self.channel.channel_id, ChatID(str(new_chat_id)))
        slave_uids = self.db.get_chat_assoc(master_uid=old_master_uid)
        if not slave_uids:
            return self.bot.reply_error(update, self._('No remote chats are linked to the old forum.'))

        moved = 0
        for slave_uid in slave_uids:
            old_thread_id = self.db.get_topic_thread_id(slave_uid, old_chat_id)
            try:
                channel_id, chat_uid, _ = utils.chat_id_str_to_id(slave_uid)
            except Exception as e:
                self.logger.warning("Failed to create relink topic for %s: %s", slave_uid, e)
                continue
            topic_name = None
            try:
                chat = self.chat_manager.get_chat(channel_id, chat_uid, build_dummy=True)
                if chat.alias or str(chat.name) != str(chat_uid):
                    topic_name = self._topic_title(chat)
            except Exception as e:
                self.logger.warning("Could not retrieve relink topic title for %s: %s", slave_uid, e)
            if topic_name is None:
                topic_name = self._get_cached_topic_title(channel_id, chat_uid) or str(chat_uid)
            try:
                topic = self.bot.create_forum_topic(chat_id=new_chat_id, name=self.truncate_ellipsis(topic_name, 128))
                new_thread_id = TelegramTopicID(topic.message_thread_id)
            except Exception as e:
                self.logger.warning("Failed to create relink topic for %s: %s", slave_uid, e)
                continue

            try:
                with self._topic_mutex:
                    self.db.relink_forum_binding(new_master_uid, new_chat_id, new_thread_id, slave_uid)
            except Exception as e:
                self.logger.warning("Failed to switch relink binding for %s: %s", slave_uid, e)
                continue
            moved += 1
            try:
                link = f"https://t.me/c/{str(old_chat_id)[4:]}"
                if old_thread_id:
                    link = f"{link}/{old_thread_id}"
                self.bot.send_message(new_chat_id, self._('Previous forum topic: {link}').format(link=link),
                                      message_thread_id=new_thread_id, disable_notification=True)
            except Exception as e:
                self.logger.warning("Failed to link previous topic for %s: %s", slave_uid, e)
            try:
                self._update_single_topic_info(new_chat_id, new_thread_id, slave_uid)
            except Exception as e:
                self.logger.warning("Failed to update relinked topic for %s: %s", slave_uid, e)

        if moved:
            sync_reply_text(self.bot, update.effective_message,
                            self.ngettext('Relinked {count} remote chat without copying history.',
                                          'Relinked {count} remote chats without copying history.', moved).format(count=moved))
        else:
            self.bot.reply_error(update, self._('No remote chats were relinked.'))

    def _get_cached_topic_title(self, channel_id: ModuleID, chat_uid: ChatID) -> Optional[str]:
        """Return a stored chat title without asking the slave channel."""
        try:
            cached_chat = self.chat_manager.cache.get((channel_id, chat_uid))
            if cached_chat and (cached_chat.alias or str(cached_chat.name) != str(chat_uid)):
                return self._topic_title(cached_chat)
        except Exception as e:
            self.logger.warning("Could not read in-memory topic title for %s: %s", chat_uid, e)

        chat_info = self.db.get_slave_chat_info(channel_id, chat_uid)
        if not chat_info:
            return None
        if chat_info.pickle:
            try:
                cached_chat = unpickle(chat_info.pickle, self.db)
                if cached_chat.alias or str(cached_chat.name) != str(chat_uid):
                    return self._topic_title(cached_chat)
            except Exception as e:
                self.logger.warning("Could not read cached topic title for %s: %s", chat_uid, e)
        cached_name = chat_info.slave_chat_alias or chat_info.slave_chat_name
        if not cached_name or str(cached_name) == str(chat_uid):
            return None
        type_emoji = {
            "Private": Emoji.USER, "PrivateChat": Emoji.USER,
            "System": Emoji.SYSTEM, "SystemChat": Emoji.SYSTEM,
            "Group": Emoji.GROUP, "GroupChat": Emoji.GROUP,
        }.get(chat_info.slave_chat_type, Emoji.UNKNOWN)
        return build_topic_title(channel_id, cached_name, chat_info.slave_channel_emoji, type_emoji,
                                 channel_emoji=self.channel.flag("topic_channel_emoji"),
                                 chat_type_emoji=self.channel.flag("topic_chat_type_emoji"))

    def _topic_title(self, chat: ETMChatType) -> str:
        """Forum topic name of a chat, following the topic emoji flags."""
        return chat.topic_title(channel_emoji=self.channel.flag("topic_channel_emoji"),
                                chat_type_emoji=self.channel.flag("topic_chat_type_emoji"))

    def repair_forum_history(self, update: Update, new_chat_id: TelegramChatID):
        """Restore cached topic names and post available previous-message links."""
        assert update.effective_message
        topic_slaves = self.db.get_topic_slaves(new_chat_id) or []
        if not topic_slaves:
            return self.bot.reply_error(update, self._('No remote chats are linked to this forum.'))

        sent = restored = 0
        missing: List[str] = []
        failed: List[str] = []
        title_missing: List[str] = []
        title_failed: List[str] = []
        for slave_uid, thread_id in topic_slaves:
            topic = str(thread_id)
            try:
                channel_id, chat_uid, _ = utils.chat_id_str_to_id(slave_uid)
                topic_name = self._get_cached_topic_title(channel_id, chat_uid)
            except Exception as e:
                self.logger.warning("Could not retrieve cached topic title for %s: %s", slave_uid, e)
                topic_name = None
            if topic_name is None:
                title_missing.append(topic)
            else:
                try:
                    self.bot.edit_forum_topic(
                        chat_id=new_chat_id,
                        message_thread_id=thread_id,
                        name=self.truncate_ellipsis(topic_name, 128),
                    )
                    restored += 1
                except TelegramError as e:
                    if e.message.replace("_", " ").casefold() == "topic not modified":
                        restored += 1
                    else:
                        self.logger.warning("Failed to restore topic title for %s: %s", slave_uid, e)
                        title_failed.append(topic)
                except Exception as e:
                    self.logger.warning("Failed to restore topic title for %s: %s", slave_uid, e)
                    title_failed.append(topic)

            previous = self.db.get_previous_forum_message(slave_uid, new_chat_id)
            if not previous:
                missing.append(topic)
                continue
            try:
                old_chat_id, old_message_id = previous.master_msg_id.split(".", 1)
                storage_key = (TelegramChatID(int(old_chat_id)), TelegramMessageID(int(old_message_id)))
            except (TypeError, ValueError):
                self.logger.warning("Invalid previous forum message ID for %s: %s", slave_uid,
                                    previous.master_msg_id)
                missing.append(topic)
                continue
            if self.send_history_link(slave_uid, new_chat_id, storage_key, thread_id):
                sent += 1
            else:
                failed.append(topic)

        summary = self._('Repair complete: restored or confirmed {count} cached topic title(s) and posted '
                         '{links} previous-message link(s).').format(count=restored, links=sent)
        if title_missing:
            summary += self._(' No cached title for topic IDs: {topics}.').format(topics=', '.join(title_missing))
        if title_failed:
            summary += self._(' Failed to restore cached titles for topic IDs: {topics}.').format(
                topics=', '.join(title_failed))
        if missing:
            summary += self._(' No stored previous message for topic IDs: {topics}.').format(
                topics=', '.join(missing))
        if failed:
            summary += self._(' Failed to post previous-message links for topic IDs: {topics}.').format(
                topics=', '.join(failed))
        sync_reply_text(self.bot, update.effective_message, summary)

    def unlink_all(self, update: Update, context: CallbackContext):
        """
        Unlink all chats linked to the telegram group.
        Triggered by `/unlink_all`.
        """
        assert isinstance(update, Update)
        assert update.message

        if update.message.chat.type != ChatType.PRIVATE:

            links = self.db.get_chat_assoc(master_uid=utils.chat_id_to_str(self.channel.channel_id,
                                                                           ChatID(str(update.message.chat.id))))
            if len(links) < 1:
                return self.bot.send_message(update.message.chat.id, self._("No chat is linked to the group."),
                                             reply_to_message_id=update.message.message_id)
            else:
                self.db.remove_chat_assoc(master_uid=utils.chat_id_to_str(self.channel.channel_id,
                                                                          ChatID(str(update.message.chat.id))))
                return self.bot.send_message(update.message.chat.id,
                                             self.ngettext("All {0} chat has been unlinked from this group.",
                                                           "All {0} chats has been unlinked from this group.",
                                                           len(links)).format(len(links)),
                                             reply_to_message_id=update.message.message_id)
        else:
            forwarded_chat = get_forwarded_chat(update.message)
            if forwarded_chat and forwarded_chat.type == ChatType.CHANNEL:
                links = self.db.get_chat_assoc(
                    master_uid=utils.chat_id_to_str(self.channel.channel_id, ChatID(str(forwarded_chat.id))))

                if len(links) < 1:
                    return self.bot.send_message(update.message.chat.id, self._("No chat is linked to the channel."),
                                                 reply_to_message_id=update.message.message_id)
                else:
                    self.db.remove_chat_assoc(
                        master_uid=utils.chat_id_to_str(self.channel.channel_id, ChatID(str(forwarded_chat.id))))
                    return self.bot.send_message(update.message.chat.id,
                                                 self.ngettext("All {0} chat has been unlinked from this channel.",
                                                               "All {0} chats has been unlinked from this channel.",
                                                               len(links)).format(len(links)),
                                                 reply_to_message_id=update.message.message_id)
            else:
                return self.bot.send_message(update.message.chat.id,
                                             self._("Send `/unlink_all` to a group to unlink all remote chats "
                                                    "from it."),
                                             parse_mode=ParseMode.MARKDOWN,
                                             reply_to_message_id=update.message.message_id)

    def start_chat_list(self, update: Update, context: CallbackContext):
        """
        Send a list to for chat list generation.
        Triggered by `/chat`.
        """
        assert isinstance(update, Update)
        assert update.message

        args = context.args or []
        chats = None
        if update.message.chat.type != ChatType.PRIVATE:
            chats = self.db.get_chat_assoc(
                master_uid=utils.chat_id_to_str(self.channel.channel_id, ChatID(str(update.message.chat_id)))
            )
            chats = chats or None
        if chats:
            target = TelegramChatID(update.message.chat_id)
        elif update.message.from_user:
            target = TelegramChatID(update.message.from_user.id)
        else:
            raise Exception("No target chat is found when generating chat list.")
        return self.chat_head_req_generate(target, pattern=" ".join(args), chats=chats)

    def chat_head_req_generate(self, chat_id: TelegramChatID,
                               message_id: Optional[TelegramMessageID] = None,
                               offset: int = 0, pattern: str = "",
                               chats: Optional[List[EFBChannelChatIDStr]] = None):
        """
        Generate the list for chat head, and update it to a message.

        Args:
            chat_id: Chat ID
            message_id: ID of message to be updated, None to send a new message.
            offset: Offset for pagination.
            pattern: Regex String used as a filter.
            chats: Specified list of chats to start a chat head.
        """
        if message_id is None:
            message_id = self.bot.send_message(chat_id, text=self._("Processing..."), _force_main_bot=True).message_id
        self.bot.send_chat_action(chat_id, ChatAction.TYPING)

        if chats and len(chats):
            if len(chats) == 1:
                slave_channel_id, slave_chat_id, _ = utils.chat_id_str_to_id(chats[0])
                # TODO: Channel might be gone, add a check here.
                chat = self.chat_manager.get_chat(slave_channel_id, slave_chat_id)
                if chat:
                    msg_text = self._('This group is linked to {0}. '
                                      'Send a message to this group to deliver it to the chat.\n'
                                      'Do NOT reply to this system message.').format(chat.full_name)

                else:
                    try:
                        channel = coordinator.get_module_by_id(slave_channel_id)
                        if isinstance(channel, Channel):
                            name = channel.channel_name
                        else:
                            name = channel.middleware_name
                        msg_text = self._("This group is linked to an unknown chat ({chat_id}) "
                                          "on channel {channel_name} ({channel_id}). Possibly you can "
                                          "no longer reach this chat. Send /unlink_all to unlink all chats "
                                          "from this group.").format(channel_name=name,
                                                                     channel_id=slave_channel_id,
                                                                     chat_id=slave_chat_id)
                    except NameError:
                        msg_text = self._("This group is linked to a chat from a channel that is not activated "
                                          "({channel_id}, {chat_id}). You cannot reach this chat unless the channel is "
                                          "enabled. Send /unlink_all to unlink all chats "
                                          "from this group.").format(channel_id=slave_channel_id,
                                                                     chat_id=slave_chat_id)
                self.bot.edit_message_text(text=msg_text,
                                           chat_id=chat_id,
                                           message_id=message_id)
                return ConversationHandler.END
            else:
                msg_text = self._("This Telegram group is linked to the following chats, "
                                  "choose one to start a conversation with.")
        else:
            msg_text = "Choose a chat you want to start a conversation with."

        legend, chat_btn_list = self.slave_chats_pagination((chat_id, message_id), offset, pattern=pattern,
                                                            source_chats=chats)

        msg_text += self._("\n\nLegend:\n")
        for i in legend:
            msg_text += f"{i}\n"
        self.bot.edit_message_text(text=msg_text,
                                   chat_id=chat_id,
                                   message_id=message_id,
                                   reply_markup=InlineKeyboardMarkup(chat_btn_list))

        self._set_conversation_state(self.chat_head_handler, (chat_id, message_id), Flags.CHAT_HEAD_CONFIRM)

    def make_chat_head(self, update: Update, context: CallbackContext) -> int:
        """
        Create a chat head. Triggered by callback message with status `Flags.CHAT_HEAD_CONFIRM`.

        This message is a part of the ``/chat`` conversation handler.
        """
        assert isinstance(update, Update)
        assert update.effective_chat
        assert update.effective_message
        assert update.callback_query
        assert update.callback_query.data

        tg_chat_id = TelegramChatID(update.effective_chat.id)
        tg_msg_id = TelegramMessageID(update.effective_message.message_id)
        callback_uid: str = update.callback_query.data

        # Refresh with a new set of pages
        if callback_uid.split()[0] == "offset":
            self.bot.answer_callback_query(update.callback_query.id)
            return self.chat_head_req_generate(tg_chat_id, message_id=tg_msg_id,
                                               offset=int(callback_uid.split()[1]))
        if callback_uid == Flags.CANCEL_PROCESS:
            txt = self._("Cancelled.")
            self.msg_storage.pop((tg_chat_id, tg_msg_id), None)
            self.bot.edit_message_text(text=txt,
                                       chat_id=tg_chat_id,
                                       message_id=tg_msg_id)
            self.bot.answer_callback_query(update.callback_query.id)
            return ConversationHandler.END

        if not callback_uid.startswith("chat "):
            # Invalid command
            txt = self._("Invalid command. ({0})").format(callback_uid)
            self.msg_storage.pop((tg_chat_id, tg_msg_id), None)
            self.bot.edit_message_text(text=txt,
                                       chat_id=tg_chat_id,
                                       message_id=tg_msg_id)
            self.bot.answer_callback_query(update.callback_query.id)
            return ConversationHandler.END

        callback_idx = int(callback_uid.split()[1])
        chat: ETMChatType = self.msg_storage[(tg_chat_id, tg_msg_id)].chats[callback_idx]
        chat_display_name = chat.full_name
        self.msg_storage.pop((tg_chat_id, tg_msg_id), None)
        txt = self._("Reply to this message to chat with {0}.").format(chat_display_name)
        chat_head_etm = ETMMsg()
        chat_head_etm.chat = chat
        chat_head_etm.author = chat.self or chat.add_self()
        chat_head_etm.uid = MessageID("__chathead__")
        chat_head_etm.type = MsgType.Text
        chat_head_etm.text = txt
        chat_head_etm.type_telegram = TGMsgType.Text
        chat_head_etm.deliver_to = self.channel
        self.db.add_or_update_message_log(chat_head_etm, update.effective_message)
        self.bot.edit_message_text(text=txt, chat_id=tg_chat_id, message_id=tg_msg_id)
        self.bot.answer_callback_query(update.callback_query.id)
        return ConversationHandler.END

    def register_suggestions(self, update: Update,
                             candidates: List[EFBChannelChatIDStr],
                             chat_id: TelegramChatID, message_id: TelegramMessageID):
        storage_id = (chat_id, message_id)
        legends, buttons = self.channel.chat_binding.slave_chats_pagination(
            storage_id, 0, source_chats=candidates)
        if len(buttons) <= 1:
            # Stop editing the message as no valid suggestion is available.
            # Remove message from cache and return
            del self.msg_storage[storage_id]
            return
        # chat_list: Optional[ChatListStorage] = self.msg_storage.get(storage_id, None)
        self.msg_storage[storage_id].set_chat_suggestion(update)
        self._set_conversation_state(self.suggestion_handler, storage_id, Flags.SUGGEST_RECIPIENTS)
        self.bot.edit_message_text(text=self._("Error: No recipient specified.\n"
                                               "Please reply to a previous message, "
                                               "or choose a recipient:\n\nLegend:\n") + "\n".join(legends),
                                   chat_id=chat_id, message_id=message_id,
                                   reply_markup=InlineKeyboardMarkup(buttons))

    def suggested_recipient(self, update: Update, context: CallbackContext):
        """Send the message to selected recipient among all suggested when a
        message is sent with unspecified recipient.

        Triggered by flag ``SUGGEST_RECIPIENTS``.
        """
        assert isinstance(update, Update)
        assert update.effective_message
        assert update.effective_chat
        assert update.callback_query
        assert update.callback_query.data

        chat_id = TelegramChatID(update.effective_chat.id)
        msg_id = TelegramMessageID(update.effective_message.message_id)
        param = update.callback_query.data

        storage_id = (chat_id, msg_id)
        if param.startswith("chat "):
            if storage_id not in self.msg_storage:
                self.bot.edit_message_text(text=self._("Error: No recipient specified.\n"
                                                       "Please reply to a previous message.\n\n"
                                                       "Session expired, please try again."),
                                           chat_id=chat_id,
                                           message_id=msg_id)
            update_ = self.msg_storage[storage_id].update
            assert update_
            update = update_
            chats = self.msg_storage[storage_id].chats
            if not chats:
                self.bot.edit_message_text(text=self._("Error: No recipient specified.\n"
                                                       "Please reply to a previous message.\n\n"
                                                       "Session expired, please try again."),
                                           chat_id=chat_id,
                                           message_id=msg_id)
                if update.callback_query:
                    self.bot.answer_callback_query(update.callback_query.id)
                return ConversationHandler.END
            slave_chat = chats[int(param.split(' ', 1)[1])]
            slave_chat_id = utils.chat_id_to_str(chat=slave_chat)
            self.channel.master_messages.process_telegram_message(update, context, slave_chat_id)
            self.bot.edit_message_text(text=self._("Delivering the message to {0}.").format(slave_chat.full_name),
                                       chat_id=chat_id,
                                       message_id=msg_id)
        elif param == Flags.CANCEL_PROCESS:
            self.bot.edit_message_text(text=self._("Error: No recipient specified.\n"
                                                   "Please reply to a previous message."),
                                       chat_id=chat_id,
                                       message_id=msg_id)
        else:
            self.bot.edit_message_text(text=self._("Error: No recipient specified.\n"
                                                   "Please reply to a previous message.\n\n"
                                                   "Invalid parameter ({0}).").format(param),
                                       chat_id=chat_id,
                                       message_id=msg_id)
        del self.msg_storage[storage_id]
        if update.callback_query:
            self.bot.answer_callback_query(update.callback_query.id)
        return ConversationHandler.END

    def update_group_info(self, update: Update, context: CallbackContext):
        """
        Update the title and profile picture of singly-linked Telegram group
        according to the linked remote chat.

        Triggered by ``/update_info`` command.
        """
        assert isinstance(update, Update)
        assert update.effective_message
        assert update.effective_chat

        if update.effective_chat.type == ChatType.PRIVATE:
            return self.bot.reply_error(update, self._('Send /update_info to a group where this bot is a group admin '
                                                       'to update group title, description and profile picture.'))

        # if update.effective_chat.is_forum:
        #     return self.update_thread_info(update, context)

        forwarded_from_chat = get_forwarded_chat(update.effective_message)
        if forwarded_from_chat and forwarded_from_chat.type == ChatType.CHANNEL:
            tg_chat = forwarded_from_chat
        else:
            tg_chat = update.effective_chat

        chats = self.db.get_chat_assoc(master_uid=utils.chat_id_to_str(channel=self.channel,
                                                                       chat_uid=ChatID(str(tg_chat.id))))

        if tg_chat.is_forum and len(chats) > 1:
            try:
                current_thread_id = update.effective_message.message_thread_id
                success, message, updated_count = self._update_forum_group_info(
                    TelegramChatID(tg_chat.id), TelegramTopicID(current_thread_id) if current_thread_id else None
                )
                if success:
                    sync_reply_text(self.bot, update.effective_message, message)
                else:
                    return self.bot.reply_error(update, message)
            except Exception as e:
                self.logger.exception("Error occurred while updating forum group info.")
                return self.bot.reply_error(update, self._('Error occurred while updating forum group info.\n{0}').format(str(e)))
            return

        if len(chats) != 1:
            return self.bot.reply_error(update, self.ngettext('This only works in a group linked with one chat. '
                                                              'Currently {0} chat linked to this group.',
                                                              'This only works in a group linked with one chat. '
                                                              'Currently {0} chats linked to this group.',
                                                              len(chats)).format(len(chats)))

        channel_id, chat_uid, _ = utils.chat_id_str_to_id(chats[0])
        if channel_id not in coordinator.slaves:
            self.logger.exception(f"Channel linked ({channel_id}) is not found.")
            return self.bot.reply_error(update, self._('Channel linked ({channel}) is not found.')
                                        .format(channel=channel_id))
        channel = coordinator.slaves[channel_id]
        try:
            chat = self.chat_manager.update_chat_obj(channel.get_chat(chat_uid), full_update=True)

            self.bot.set_chat_title(tg_chat.id, self.truncate_ellipsis(chat.chat_title, self.MAX_LEN_CHAT_TITLE))

            desc, picture, pic_resized = self._get_chat_info_and_picture(chat, channel)

            if desc:
                self._set_group_description(TelegramChatID(tg_chat.id), desc)

            if picture:
                self._set_group_photo(TelegramChatID(tg_chat.id), chat, picture, pic_resized)
            else:
                raise EFBOperationNotSupported()

            sync_reply_text(self.bot, update.effective_message, self._('Chat details updated.'))
        except EFBChatNotFound:
            self.logger.exception("Chat linked (%s) is not found in the slave channel "
                                  "(%s).", channel_id, chat_uid)
            return self.bot.reply_error(update, self._("Chat linked ({chat_uid}) is not found in the slave channel "
                                                       "({channel_name}, {channel_id}).")
                                        .format(channel_name=channel.channel_name, channel_id=channel_id,
                                                chat_uid=chat_uid))
        except TelegramError as e:
            self.logger.exception("Error occurred while update chat details.")
            return self.bot.reply_error(update, self._('Error occurred while update chat details.\n'
                                                       '{0}'.format(e.message)))
        except EFBOperationNotSupported:
            return self.bot.reply_error(update, self._('No profile picture provided from this chat.'))
        except Exception as e:
            self.logger.exception("Unknown error caught when querying chat.")
            return self.bot.reply_error(update, self._('Error occurred while update chat details. \n'
                                                       '{0}'.format(e)))
        finally:
            if picture and getattr(picture, 'close', None):
                picture.close()
            if pic_resized and getattr(pic_resized, 'close', None):
                pic_resized.close()

    def _set_group_description(self, tg_chat_id: TelegramChatID, desc: str) -> None:
        try:
            self.bot.set_chat_description(tg_chat_id, self.truncate_ellipsis(desc, self.MAX_LEN_CHAT_DESC))
        except BadRequest as e:
            if "Chat description is not modified" not in e.message:
                self.logger.exception("Exception occurred while trying to update chat description: %s", e)
        except TelegramError as e:  # description is not updated
            self.logger.exception("Exception occurred while trying to update chat description: %s", e)

    def _get_chat_info_and_picture(self, chat: ETMChatType, channel: SlaveChannel) -> Tuple[Optional[str], Optional[IO], Optional[IO]]:
        """
        Get chat description and picture with proper processing.

        Returns:
            Tuple[Optional[str], Optional[IO], Optional[IO]]:
            (description, original_picture, resized_picture)
        """
        picture: Optional[IO] = None
        pic_resized: Optional[IO] = None

        try:

            # Update remote group members list to Telegram group description if available
            desc = chat.description or ""
            if isinstance(chat, ETMGroupChat):
                names = [i.long_name for i in chat.members if not isinstance(i, SystemChatMember)]
                # TRANSLATORS: Separator between group members in a Telegram group description generated by /update_info
                members = self._(", ").join(names)
                if desc:
                    desc += "\n"
                desc += self.ngettext("{count} group member: {list}", "{count} group members: {list}",
                                    len(names)).format(count=len(names), list=members)

            picture = channel.get_chat_picture(chat)
            if not picture:
                raise EFBOperationNotSupported()
            pic_img = Image.open(picture)

            if pic_img.size[0] < self.TELEGRAM_MIN_PROFILE_PICTURE_SIZE or \
                    pic_img.size[1] < self.TELEGRAM_MIN_PROFILE_PICTURE_SIZE:
                # resize
                scale = self.TELEGRAM_MIN_PROFILE_PICTURE_SIZE / min(pic_img.size)
                pic_resized = io.BytesIO()
                resample_bicubic = getattr(getattr(Image, "Resampling", Image), "BICUBIC")
                new_size = (int(scale * pic_img.size[0]), int(scale * pic_img.size[1]))
                pic_img.resize(new_size, resample_bicubic) \
                    .save(pic_resized, 'PNG')
                pic_resized.seek(0)

            picture.seek(0)
        except EFBOperationNotSupported:
            pass
        except Exception as e:
            self.logger.warning(f"Failed to get chat picture: {e}")

        return desc, picture, pic_resized

    def _update_forum_group_info(self, tg_chat_id: TelegramChatID, current_thread_id: Optional[TelegramTopicID] = None):
        """
        Update forum group info for multiple linked chats.
        Send a message with avatar and description in each topic and pin it.

        Returns:
            Tuple[bool, str, int]: (success, message, updated_count)
        """
        topic_slaves = self.db.get_topic_slaves(topic_chat_id=tg_chat_id)
        if not topic_slaves:
            return False, self._('No topics found in this forum group.'), 0

        topics_to_update = []
        if current_thread_id:
            for slave_uid, thread_id in topic_slaves:
                if thread_id == current_thread_id:
                    topics_to_update.append((slave_uid, thread_id))
                    break
            if not topics_to_update:
                return False, self._('This topic is not managed by this bot.'), 0
        else:
            topics_to_update = topic_slaves

        updated_count = 0
        for slave_uid, thread_id in topics_to_update:
            try:
                success = self._update_single_topic_info(tg_chat_id, thread_id, slave_uid, paced=True)
                if success:
                    updated_count += 1
            except Exception as e:
                self.logger.warning(f"Failed to update topic {thread_id}: {e}")

        if updated_count > 0:
            message = self.ngettext('Updated {count} topic.', 'Updated {count} topics.', updated_count).format(count=updated_count)
            return True, message, updated_count

        return False, self._('Failed to update any topics.'), 0

    def start_chat_sweep(self) -> None:
        """Sync the linked chats shortly after start and then daily, so quiet ones follow their channel too."""
        threading.Thread(target=self._run_chat_sweeps, name="ETM chat sweep", daemon=True).start()

    def _run_chat_sweeps(self) -> None:
        delay = self.SWEEP_START_DELAY
        while not self.chat_sweep_stopped.wait(delay):
            self.sweep_chats()
            delay = self.SWEEP_INTERVAL

    def sweep_chats(self) -> None:
        """Sync the title and picture of every linked chat that the channels list."""
        checked = failed = 0
        for channel_id, channel in list(coordinator.slaves.items()):
            try:
                chats = channel.get_chats()
            except Exception:
                failed += 1
                self.logger.debug("Failed to list the chats of %s", channel_id, exc_info=True)
                continue
            for chat in chats:
                if self.chat_sweep_stopped.is_set():
                    return
                try:
                    slave_uid = utils.chat_id_to_str(chat=chat)
                    if not self.db.get_chat_assoc(slave_uid=slave_uid) and \
                            self.db.get_topic_thread_id(slave_uid) is None:
                        continue
                    etm_chat = self.chat_manager.update_chat_obj(chat)
                    checked += 1
                    push = self.sync_chat_title(etm_chat)
                    if push is not None:  # one at a time: renames seen in messages must not wait for the whole sweep
                        push.result()
                    photo_check = self.sync_chat_photo(etm_chat)  # after the push: a rename checks it already
                    if photo_check is not None:  # one at a time: hundreds of downloads at once may upset a channel
                        photo_check.join(self.SWEEP_PHOTO_WAIT)
                except Exception:
                    failed += 1
                    self.logger.debug("Failed to sync a chat of %s", channel_id, exc_info=True)
        self.logger.info("Chat sweep: %d linked chats checked, %d failures", checked, failed)

    def sync_chat_title(self, chat: ETMChatType) -> Future[None] | None:
        """Give a remote chat's name to its forum topic and singly-linked group, in the background.

        Each name is checked once per run, so a chat renamed while ETM was not
        running catches up the next time it is seen.
        """
        slave_uid = utils.chat_id_to_str(chat=chat)
        if self._synced_titles.get(slave_uid) == chat.chat_title:
            return None
        first = slave_uid not in self._synced_titles
        self._synced_titles[slave_uid] = chat.chat_title
        with suppress(RuntimeError):  # the worker is already shut down
            return self.title_sync_worker.submit(self._push_chat_title, slave_uid, chat, first)
        return None

    def _may_be_cut(self, chat: ETMChatType) -> bool:
        """Whether the name is of a kind QQ cuts: 28 to 30 bytes, or ending in a character cut in half."""
        return isinstance(chat, ETMGroupChat) and chat.module_id.startswith(self.CUT_NAME_MODULE) \
            and (28 <= len(chat.display_name.encode()) <= 30 or chat.display_name.endswith("\ufffd"))

    def _ask_full_name(self, chat: ETMChatType) -> ETMChatType:
        """The chat, with the name its channel gives now when the one held may be cut: a longer one is kept."""
        if not self._may_be_cut(chat):
            return chat
        try:
            return self.chat_manager.update_chat_obj(coordinator.slaves[chat.module_id].get_chat(chat.uid))
        except Exception:
            self.logger.debug("Failed to ask %s for the name of %s", chat.module_id, chat.uid, exc_info=True)
            return chat

    def _push_chat_title(self, slave_uid: EFBChannelChatIDStr, chat: ETMChatType, first: bool) -> None:
        try:
            forum_id = self.db.get_topic_chat_id(slave_uid)
            master_uids = self.db.get_chat_assoc(slave_uid=slave_uid)
            if forum_id is None and not master_uids:
                return
            chat = self._ask_full_name(chat)
            # The stored name keeps a name cut short from replacing this one after a restart.
            chat.update_to_db()
            # First seen this run, still of a cut-like length and what ETM knew at start:
            # the topic and group may show a longer name.
            keep = first and self._may_be_cut(chat) \
                and chat.display_name == self.chat_manager.names_before_run.get(self.chat_manager.get_cache_key(chat))
        except Exception:
            self.logger.warning("Failed to look up the Telegram titles of %s", slave_uid, exc_info=True)
            return
        renamed: set[str] = set()
        if forum_id is not None and not keep:
            try:
                thread_id = self.db.get_topic_thread_id(slave_uid, forum_id)
                name = self.truncate_ellipsis(self._topic_title(chat), self.MAX_LEN_SYNCED_TITLE)
                topic = f"{forum_id} {thread_id}"
                info = self.db.get_slave_chat_info(chat.module_id, chat.uid)
                previous = info and info.applied_topic_name
                if previous != f"{topic} {name}":
                    try:
                        # Name only: passing an icon, even an empty one, would replace the topic's icon.
                        self.bot.edit_forum_topic(chat_id=forum_id, message_thread_id=thread_id, name=name)
                        if previous and previous.startswith(f"{topic} "):  # not the first name seen for it
                            renamed.add(topic)
                    except Exception as e:
                        if str(e).replace("_", " ").casefold() != "topic not modified":
                            raise
                    self.db.set_applied_topic_name(chat, f"{topic} {name}")
            except Exception:
                self.logger.warning("Failed to rename the topic of %s", slave_uid, exc_info=True)
        for master_uid in master_uids:
            try:
                group = self._etm_titled_group(master_uid, chat)
                if group is None:
                    continue
                tg_chat_id, current_title = group
                title = self.truncate_ellipsis(chat.chat_title, self.MAX_LEN_SYNCED_TITLE)
                # A title that only goes on from the new one is kept: the new name may be cut short.
                if not keep and not current_title.startswith(title):
                    self.bot.set_chat_title(tg_chat_id, title)
                    renamed.add(str(tg_chat_id))
            except Exception:
                self.logger.warning("Failed to rename the group of %s", slave_uid, exc_info=True)
        if renamed:
            self.sync_chat_photo(chat, renamed)

    def _etm_titled_group(self, master_uid: EFBChannelChatIDStr,
                          chat: ETMChatType) -> tuple[TelegramChatID, str] | None:
        """ID and title of a Telegram group whose title and photo may follow ``chat``.

        That is a non-forum group linked to this chat only, with a title set by ETM.
        """
        if len(self.db.get_chat_assoc(master_uid=master_uid)) != 1:
            return None
        tg_chat_id = TelegramChatID(int(utils.chat_id_str_to_id(master_uid)[1]))
        tg_chat = self.bot.get_chat_info(tg_chat_id)
        # Only a title starting with this chat's emoji was set by ETM; others are the user's own.
        own_prefix = chat.chat_title.removesuffix(chat.display_name)
        if tg_chat.is_forum or not tg_chat.title.startswith(own_prefix):
            return None
        return tg_chat_id, tg_chat.title

    def sync_chat_photo(self, chat: ETMChatType, renamed: Collection[str] = ()) -> threading.Thread | None:
        """Give a remote chat's picture to its topic and singly-linked group, in the background.

        The picture is fetched at most once per ``PHOTO_CHECK_INTERVAL``, and when a destination in ``renamed`` was
        just renamed. Returns the started check, if any.
        """
        slave_uid = utils.chat_id_to_str(chat=chat)
        now = time.monotonic()
        checked_at = self._photo_checked_at.get(slave_uid)
        if not renamed and checked_at is not None and now - checked_at < self.PHOTO_CHECK_INTERVAL:
            return None
        self._photo_checked_at[slave_uid] = now
        # A download may stall without a timeout, and pins are paced: neither may hold up title pushes or exit.
        check = threading.Thread(target=self._push_chat_photo, args=(slave_uid, chat, renamed),
                                 name="ETM photo check", daemon=True)
        check.start()
        return check

    def _push_chat_photo(self, slave_uid: EFBChannelChatIDStr, chat: ETMChatType,
                         renamed: Collection[str] = ()) -> None:
        """Run the rest of ``/update_info`` for each destination in ``renamed`` or whose picture changed.

        A group's photo is set only when the picture changed. A destination seen for the first time only remembers
        the picture.
        """
        picture = pic_resized = None
        try:
            groups = [group for master_uid in self.db.get_chat_assoc(slave_uid=slave_uid)
                      if (group := self._etm_titled_group(master_uid, chat))]
            forum_id = self.db.get_topic_chat_id(slave_uid)
            if not groups and forum_id is None:
                return
            desc, picture, pic_resized = self._get_chat_info_and_picture(chat, coordinator.slaves[chat.module_id])
            if not picture and not renamed:
                return
            outline = self._picture_outline(picture) if picture else None
            info = self.db.get_slave_chat_info(chat.module_id, chat.uid)
            for tg_chat_id, _ in groups:
                if desc and str(tg_chat_id) in renamed:
                    self._set_group_description(tg_chat_id, desc)
                if not picture or outline is None:
                    continue
                # Setting even an identical photo posts a service message in the group.
                changed = self._picture_changed(info and info.applied_group_photo, str(tg_chat_id), outline)
                if changed is None:
                    self.db.set_applied_group_photo(chat, f"{tg_chat_id} {outline.hex()}")
                elif changed:
                    self._set_group_photo(tg_chat_id, chat, picture, pic_resized)
            if forum_id is not None:
                thread_id = self.db.get_topic_thread_id(slave_uid, forum_id)
                topic = f"{forum_id} {thread_id}"
                changed = self._picture_changed(info and info.applied_topic_photo, topic, outline) if outline else False
                if thread_id is not None and (changed or topic in renamed):
                    self._update_single_topic_info(forum_id, thread_id, slave_uid, rename=False, paced=True)
                elif changed is None and outline:
                    self.db.set_applied_topic_photo(chat, f"{topic} {outline.hex()}")
        except Exception:
            self.logger.warning("Failed to update the picture of %s", slave_uid, exc_info=True)
        finally:
            for file in (picture, pic_resized):
                if file:
                    file.close()

    @staticmethod
    def _picture_outline(picture: IO) -> bytes:
        """An 8x8 greyscale outline: each download of an unchanged picture may be encoded anew."""
        picture.seek(0)
        with Image.open(picture) as image:
            outline = image.convert("L").resize((8, 8), Image.Resampling.BOX).tobytes()
        picture.seek(0)
        return outline

    @staticmethod
    def _picture_changed(applied: str | None, destination: str, outline: bytes) -> bool | None:
        """Whether ``outline`` differs from the one stored for ``destination``; None if none is stored."""
        stored, _, previous_hex = (applied or "").rpartition(" ")
        if stored != destination:
            return None
        previous = bytes.fromhex(previous_hex)
        return len(previous) != len(outline) or any(abs(a - b) > 16 for a, b in zip(previous, outline))

    def _set_group_photo(self, tg_chat_id: TelegramChatID, chat: ETMChatType, picture: IO,
                         pic_resized: IO | None) -> None:
        outline = self._picture_outline(picture)
        upload = pic_resized or picture
        upload.seek(0)
        self.bot.set_chat_photo(tg_chat_id, upload)
        self.db.set_applied_group_photo(chat, f"{tg_chat_id} {outline.hex()}")

    @contextmanager
    def _pin_pace(self, paced: bool) -> Iterator[None]:
        """Let paced pins go one at a time, ``PIN_INTERVAL`` apart."""
        if not paced:
            yield
            return
        with self._pin_lock:
            try:
                yield
            finally:
                time.sleep(self.PIN_INTERVAL)

    def _update_single_topic_info(self, tg_chat_id: TelegramChatID, thread_id: TelegramTopicID, slave_uid: str,
                                  rename: bool = True, paced: bool = False) -> bool:
        """
        Update a single topic with chat avatar and description, then pin the message.
        Returns True if successful.
        """
        picture = None
        pic_resized = None
        try:
            channel_id, chat_uid, _ = utils.chat_id_str_to_id(EFBChannelChatIDStr(slave_uid))
            if channel_id not in coordinator.slaves:
                self.logger.warning(f"Channel linked ({channel_id}) is not found.")
                return False

            channel = coordinator.slaves[channel_id]
            chat = self.chat_manager.update_chat_obj(channel.get_chat(chat_uid), full_update=True)

            try:
                if rename:
                    self.bot.edit_forum_topic(
                        chat_id=tg_chat_id,
                        message_thread_id=thread_id,
                        name=self.truncate_ellipsis(
                            self._topic_title(chat),
                            self.MAX_LEN_CHAT_TITLE),
                        icon_custom_emoji_id=""
                    )
            except TelegramError as e:
                if e.message != "Topic_not_modified":
                    self.logger.warning(f"Failed to update topic {thread_id} for chat {slave_uid}: {e}")
                    return False

            desc, picture, pic_resized = self._get_chat_info_and_picture(chat, channel)

            sent_message = None
            with self._pin_pace(paced and bool(picture or desc)):
                if picture:
                    outline = self._picture_outline(picture)
                    sent_message = self.bot.send_photo(
                        chat_id=tg_chat_id,
                        photo=picture or pic_resized,
                        caption=self._cut_caption(desc or chat.chat_title),
                        message_thread_id=thread_id,
                        disable_notification=True
                    )
                    self.db.set_applied_topic_photo(chat, f"{tg_chat_id} {thread_id} {outline.hex()}")
                elif desc:
                    sent_message = self.bot.send_message(
                        chat_id=tg_chat_id,
                        text=desc or chat.chat_title,
                        message_thread_id=thread_id,
                        disable_notification=True
                    )

                if sent_message:
                    self.bot.pin_chat_message(
                        chat_id=tg_chat_id,
                        message_id=sent_message.message_id,
                        disable_notification=True
                    )
                    self._unpin_previous_post(chat, tg_chat_id, thread_id, sent_message.message_id)

            return True

        except Exception as e:
            self.logger.warning(f"Failed to update topic {thread_id} for chat {slave_uid}: {e}")
            return False
        finally:
            if picture and getattr(picture, 'close', None):
                picture.close()
            if pic_resized and getattr(pic_resized, 'close', None):
                pic_resized.close()

    def _unpin_previous_post(self, chat: ETMChatType, tg_chat_id: TelegramChatID, thread_id: TelegramTopicID,
                             pinned_id: int) -> None:
        """Remember the post just pinned in a chat's topic, and unpin the one pinned there before it."""
        topic = f"{tg_chat_id} {thread_id}"
        info = self.db.get_slave_chat_info(chat.module_id, chat.uid)
        stored, _, previous_id = (info and info.applied_topic_pin or "").rpartition(" ")
        self.db.set_applied_topic_pin(chat, f"{topic} {pinned_id}")
        if stored != topic:
            return
        try:
            self.bot.unpin_chat_message(tg_chat_id, int(previous_id))
        except TelegramError as e:
            self.logger.warning("Failed to unpin message %s in topic %s: %s", previous_id, topic, e)

    def delete_pin_line(self, update: Update, context: CallbackContext) -> None:
        """Delete the "pinned a message" line that Telegram posts when this bot pins a message."""
        assert update.effective_message
        self.bot.delete_main_message_later(update.effective_message.chat_id, update.effective_message.message_id)

    def chat_joined(self, update: Update, context: CallbackContext):
        """Triggered when new members join a chat. Updates aux bot membership cache."""
        assert isinstance(update, Update)
        assert update.effective_message

        message = update.effective_message
        if not message.new_chat_members or not self.bot.bot_pool:
            return

        joined_ids = [m.id for m in message.new_chat_members]
        self.bot.bot_pool.on_bots_joined_chat(joined_ids, message.chat.id)

    def chat_left(self, update: Update, context: CallbackContext):
        """Triggered by any message update with either
        ``left_chat_member``.
        """
        assert isinstance(update, Update)
        assert update.effective_message

        message = update.effective_message
        if message.left_chat_member is None:
            return

        left_member_id = message.left_chat_member.id

        # Check if main bot was removed
        if left_member_id == self._get_bot_user().id:
            chat_id = ChatID(str(message.chat.id))
            self.db.remove_chat_assoc(master_uid=utils.chat_id_to_str(self.channel.channel_id, chat_id))
            return

        # Check if an auxiliary bot was removed
        if self.bot.bot_pool:
            self.bot.bot_pool.on_bot_left_chat(left_member_id, message.chat.id)

    def update_thread_info(self, update: Update, context: CallbackContext):
        assert isinstance(update, Update)
        assert update.effective_message
        assert update.effective_chat

        thread_id = update.effective_message.message_thread_id
        if not thread_id:
            return self.bot.reply_error(update, self._("No topic found."))
        slave_origin_uid = self.db.get_topic_slave(
            topic_chat_id=TelegramChatID(update.effective_message.chat_id),
            message_thread_id=TelegramTopicID(thread_id) if thread_id else None
        )
        if not slave_origin_uid:
            return self.bot.reply_error(update, self._("This topic is not managed by this bot. Update failed"))
        channel_id, chat_uid, _ = utils.chat_id_str_to_id(slave_origin_uid)
        if channel_id not in coordinator.slaves:
            self.logger.exception(f"Channel linked ({channel_id}) is not found.")
            return self.bot.reply_error(update, self._('Channel linked ({channel}) is not found.')
                                        .format(channel=channel_id))
        channel = coordinator.slaves[channel_id]
        etm_chat: ETMChatType = self.chat_manager.get_chat(channel_id, chat_uid, build_dummy=True)
        try:
            self.bot.edit_forum_topic(
                chat_id=update.effective_chat.id,
                message_thread_id=thread_id,
                name=self.truncate_ellipsis(
                    self._topic_title(etm_chat),
                    self.MAX_LEN_CHAT_TITLE),
                icon_custom_emoji_id=""  # param required by telegram
            )
            sync_reply_text(self.bot, update.effective_message, self._('Chat details updated.'))
        except EFBChatNotFound:
            self.logger.exception("Chat linked (%s) is not found in the slave channel "
                                  "(%s).", channel_id, chat_uid)
            return self.bot.reply_error(update, self._("Chat linked ({chat_uid}) is not found in the slave channel "
                                                       "({channel_name}, {channel_id}).")
                                        .format(channel_name=channel.channel_name, channel_id=channel_id,
                                                chat_uid=chat_uid))
        except TelegramError as e:
            if e.message == "Topic_not_modified":
                sync_reply_text(self.bot, update.effective_message, self._('Chat details updated.'))
            else:
                self.logger.exception("Error occurred while update chat details.")
                return self.bot.reply_error(update, self._('Error occurred while update chat details.\n'
                                                        '{0}'.format(e.message)))
        except EFBOperationNotSupported:
            return self.bot.reply_error(update, self._('No profile picture provided from this chat.'))
        except Exception as e:
            self.logger.exception("Unknown error caught when querying chat.")
            return self.bot.reply_error(update, self._('Error occurred while update chat details. \n'
                                                       '{0}'.format(e)))

    def topic_migration(self, update: Update, context: CallbackContext):
        assert isinstance(update, Update)
        assert update.effective_message

        message = update.effective_message
        chats = self.db.get_chat_assoc(master_uid=utils.chat_id_to_str(self.channel.channel_id, ChatID(str(message.chat.id))))
        for i in chats:
            self.create_topic(slave_uid=i, telegram_chat_id=TelegramChatID(message.chat.id))

    def create_topic(self, slave_uid: EFBChannelChatIDStr, telegram_chat_id: TelegramChatID) -> Optional[TelegramTopicID]:
        thread_id = self.db.get_topic_thread_id(slave_uid=slave_uid, topic_chat_id=telegram_chat_id)
        if not thread_id:
            with self._topic_mutex:
                thread_id = self.db.get_topic_thread_id(slave_uid=slave_uid, topic_chat_id=telegram_chat_id)
                if not thread_id:
                    channel_id, chat_id, _ = utils.chat_id_str_to_id(slave_uid)
                    chat: ETMChatType = self.chat_manager.get_chat(channel_id, chat_id, build_dummy=True)
                    try:
                        topic_name = self._topic_title(self._ask_full_name(chat))
                        topic = self.bot.create_forum_topic(
                            chat_id=telegram_chat_id,
                            name=topic_name
                        )
                        thread_id = TelegramTopicID(topic.message_thread_id)
                        self.db.add_topic_assoc(
                            topic_chat_id=telegram_chat_id,
                            message_thread_id=thread_id,
                            slave_uid=slave_uid,
                        )
                    except Exception as e:
                        self.logger.info('Failed to create topic, Reason: %s', e)
        return thread_id

    def chat_migration(self, update: Update, context: CallbackContext):
        """Triggered by any message update with either
        ``migrate_from_chat_id`` or ``migrate_to_chat_id``
        or both (which shouldn’t happen).
        """
        assert isinstance(update, Update)
        assert update.effective_message

        message = update.effective_message
        if message.migrate_from_chat_id is not None:
            from_id = ChatID(str(message.migrate_from_chat_id))
            to_id = ChatID(str(message.chat.id))
        elif message.migrate_to_chat_id is not None:
            from_id = ChatID(str(message.chat.id))
            to_id = ChatID(str(message.migrate_to_chat_id))
            if str(message.migrate_to_chat_id).startswith('-100') and self.bot.get_chat_info(message.migrate_to_chat_id).is_forum:
                self.topic_migration(update, context)
        else:
            # Per ptb filter specs, this part of code should not be reached.
            return
        self.chat_migration_by_id(from_id, to_id)

    def chat_migration_by_id(self, from_id, to_id):
        from_str = utils.chat_id_to_str(self.channel.channel_id, from_id)
        to_str = utils.chat_id_to_str(self.channel.channel_id, to_id)
        for i in self.db.get_chat_assoc(master_uid=from_str):
            self.db.add_chat_assoc(master_uid=to_str, slave_uid=i, multiple_slave=True)
        self.db.remove_chat_assoc(master_uid=from_str)

    def migrate_chat_history(self, slave_chat_id: EFBChannelChatIDStr,
                             tg_chat_id: int, thread_id: Optional[TelegramTopicID] = None,
                             storage_key: Optional[Tuple[TelegramChatID, TelegramMessageID]] = None):
        """Migrate historical messages to the newly linked chat.

        This method starts a background thread to avoid blocking the bot.

        Args:
            slave_chat_id: The slave chat identifier
            tg_chat_id: The Telegram chat ID to migrate messages to
            thread_id: Optional thread ID for forum groups
            storage_key: Original link-session message for the empty-history notice
        """
        # Run migration in background thread to avoid blocking the bot
        migration_thread = threading.Thread(
            target=self._queue_and_process_history_migration,
            args=(slave_chat_id, tg_chat_id, thread_id, storage_key),
            daemon=True,  # Allow program to exit even if migration is ongoing
            name=f"HistoryMigration-{slave_chat_id}"
        )
        migration_thread.start()

    def _migrate_chat_history_background(self, slave_chat_id: EFBChannelChatIDStr,
                                         tg_chat_id: int, thread_id: Optional[TelegramTopicID] = None,
                                         storage_key: Optional[Tuple[TelegramChatID, TelegramMessageID]] = None):
        """Background method that performs the actual migration work.

        Args:
            slave_chat_id: The slave chat identifier
            tg_chat_id: The Telegram chat ID to migrate messages to
            thread_id: Optional thread ID for forum groups
            storage_key: Original link-session message for the empty-history notice
        """
        self._queue_and_process_history_migration(slave_chat_id, tg_chat_id, thread_id, storage_key)

    def resume_pending_history_migrations(self):
        try:
            if self.db.has_pending_history_migrations() or self.bot.history_ownership_page(limit=1):
                self._start_history_migration_worker()
        except Exception as e:
            self.logger.warning("Failed to check pending history migrations: %s", e)

    def _start_history_migration_worker(self):
        existing_thread = self._history_migration_thread
        if existing_thread is not None and existing_thread.is_alive():
            return
        self._history_migration_thread = threading.Thread(
            target=self._resume_pending_history_migrations,
            daemon=True,
            name="HistoryMigrationResume",
        )
        self._history_migration_thread.start()

    def _resume_pending_history_migrations(self):
        for target_chat_id, message_thread_id in self.db.get_pending_history_migration_targets():
            threading.Thread(
                target=self._process_pending_history_migrations_for_target,
                args=(int(target_chat_id), message_thread_id),
                daemon=True,
                name=f"HistoryMigration-{target_chat_id}-{message_thread_id or 'main'}",
            ).start()

    def _sweep_history_ownership(self) -> None:
        """Forget ownership keys whose queue row is already gone."""
        after = ""
        while True:
            keys = self.bot.history_ownership_page(after=after)
            if not keys:
                return
            present = self.db.existing_history_ownership(keys)
            self.bot.forget_history_entries(set(keys) - present)
            after = keys[-1]

    def _history_migration_lock_for_target(
        self, target_chat_id: int, message_thread_id: Optional[TelegramTopicID] = None,
    ) -> threading.Lock:
        key = (target_chat_id, message_thread_id)
        with self._history_migration_locks_lock:
            lock = self._history_migration_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._history_migration_locks[key] = lock
            return lock

    def _queue_and_process_history_migration(self, slave_chat_id: EFBChannelChatIDStr,
                                             tg_chat_id: int,
                                             thread_id: Optional[TelegramTopicID] = None,
                                             storage_key: Optional[Tuple[TelegramChatID, TelegramMessageID]] = None):
        try:
            with self._history_migration_lock_for_target(tg_chat_id, thread_id):
                queued_count = self._queue_history_migration_entries(slave_chat_id, tg_chat_id, thread_id)
                if queued_count:
                    self._process_pending_history_migrations_locked(tg_chat_id, thread_id)
                elif storage_key is not None:
                    self.send_history_link(slave_chat_id, tg_chat_id, storage_key, thread_id, empty_history=True)
        except Exception as e:
            self.logger.error("Error during history migration for %s: %s", slave_chat_id, e)

    def _queue_history_migration_entries(self, slave_chat_id: EFBChannelChatIDStr,
                                         tg_chat_id: int,
                                         thread_id: Optional[TelegramTopicID] = None) -> int:
        def entries():
            after = None
            position = 0
            while True:
                page = self.db.get_recent_messages(slave_chat_id, limit=32, after=after)
                for msg_log in page:
                    # A photo that took texts replays as the photo; its caption holds them.
                    aggregate = msg_log.aggregate if msg_log.media_type in (None, 'Text') else None
                    members = aggregate["children"] if aggregate is not None else [msg_log.source_member]
                    for member in members:
                        if member is not None and member["status"] == MemberStatus.REDIRECTED:
                            continue
                        source_time = member["source_time"] if member is not None else msg_log.time
                        received_time = member["received_time"] if member is not None else None
                        media_type = 'Text' if aggregate is not None else msg_log.media_type
                        formatted_text = None
                        if member is not None and not (media_type and media_type != 'Text'):
                            # History has its own author/timestamp header. Render
                            # only the saved body/reply here, never the live hint
                            # or destination display prefix.
                            message_text = render_members(
                                [dict(member, display_prefix="")], history=True,
                            ).text
                            author_name = escape_markdown(member["author_name"] or "Unknown")
                            message_text = escape_markdown(message_text)
                        else:
                            message_text = msg_log.text or ""
                            if message_text.strip() and not (media_type and media_type != 'Text'):
                                etm_msg = msg_log.build_etm_msg(self.chat_manager, recur=False)
                                author_name = etm_msg.author.display_name if etm_msg.author else "Unknown"
                        if (member is not None or message_text.strip()) and not (media_type and media_type != 'Text'):
                            display_time = source_time or received_time
                            timestamp = format_message_time(display_time, self.display_timezone) if display_time else "Unknown"
                            formatted_text = f"*{author_name}* `{timestamp}`\n{message_text}\n\n"
                        yield {
                            "slave_chat_id": str(slave_chat_id),
                            "target_chat_id": str(tg_chat_id),
                            "message_thread_id": str(thread_id) if thread_id is not None else None,
                            "source_master_msg_id": msg_log.master_msg_id,
                            "formatted_text": formatted_text,
                            "media_type": media_type,
                            "source_time": source_time,
                            "received_time": received_time,
                            "position": position,
                        }
                        position += 1
                if len(page) < 32:
                    return
                after = page[-1].time, page[-1].master_msg_id

        queued_count = self.db.replace_history_migration_entries(slave_chat_id, tg_chat_id, thread_id, entries())
        self.logger.info("Queued %s historical messages for chat %s", queued_count, slave_chat_id)
        return queued_count

    def _process_pending_history_migrations_for_target(
        self, target_chat_id: int, message_thread_id: Optional[TelegramTopicID] = None,
    ):
        with self._history_migration_lock_for_target(target_chat_id, message_thread_id):
            self._process_pending_history_migrations_locked(target_chat_id, message_thread_id)

    def _process_pending_history_migrations_locked(
        self, target_chat_id: Optional[int] = None,
        message_thread_id: Optional[TelegramTopicID] = None,
    ):
        # One lane per topic would otherwise repeat this global sweep N times.
        if not self._history_ownership_swept:
            self._sweep_history_ownership()
            self._history_ownership_swept = True
        while True:
            target = self.db.get_next_history_migration_target(target_chat_id, message_thread_id)
            if target is None:
                return
            if not self._process_history_migration_target(target):
                return

    def _process_history_migration_target(self, target):
        slave_chat_id = EFBChannelChatIDStr(target.slave_chat_id)
        tg_chat_id = int(target.target_chat_id)
        thread_id = TelegramTopicID(int(target.message_thread_id)) if target.message_thread_id is not None else None
        def pending_entries():
            after = None
            while True:
                if after is None:
                    page = self.db.get_history_migration_entries(slave_chat_id, tg_chat_id, thread_id, limit=32)
                else:
                    page = self.db.get_history_migration_entries(
                        slave_chat_id, tg_chat_id, thread_id, limit=32, after=after
                    )
                owned = self.bot.owned_history_entries([entry.ownership_key for entry in page])
                for entry in page:
                    # A page holds only the published generation.
                    if entry.ownership_key in owned:
                        self.db.delete_history_migration_entry(entry.id)
                        self.bot.forget_history_entries([entry.ownership_key])
                    else:
                        yield entry
                if len(page) < 32:
                    return
                after = page[-1].position, page[-1].id

        # Database pages and original senders are not text batch boundaries.
        # Flush only for media or the existing Telegram text length limit.
        text_parts: List[str] = []
        entry_ids: List[int] = []
        text_kwargs: dict[str, object] = {}
        text_length = 0

        def flush_text() -> bool:
            if not entry_ids:
                return True
            kwargs = dict(text_kwargs, text="".join(text_parts))
            if not self._enqueue_history_batch(slave_chat_id, tg_chat_id, "send_message", kwargs, entry_ids):
                return False
            text_parts.clear()
            entry_ids.clear()
            return True

        for entry in pending_entries():
            try:
                prepared_call = self._prepare_history_migration_call(
                    entry,
                    tg_chat_id,
                    thread_id,
                )
            except Exception as error:
                self.logger.warning(
                    "History migration entry %d retained because it could not be prepared: %s",
                    entry.id,
                    error,
                )
                # In particular, a transient MsgLog lookup failure must not
                # silently remove a video from the requested replay.
                return False

            if prepared_call is None:
                self.db.delete_history_migration_entry(entry.id)
                self.logger.info("History migration entry %d completed 0 calls", entry.id)
                continue

            operation, kwargs = prepared_call
            text = kwargs.get('text')
            if operation == 'send_message' and isinstance(text, str):
                if text_parts and text_length + len(text) > 4096 - 20:
                    if not flush_text():
                        return False
                    text_length = 0
                text_kwargs = kwargs
                text_parts.append(text)
                entry_ids.append(entry.id)
                text_length += len(text)
                continue
            if not flush_text():
                return False
            text_length = 0
            if not self._enqueue_history_batch(slave_chat_id, tg_chat_id, operation, kwargs, [entry.id]):
                return False
        return flush_text()

    def _enqueue_history_batch(self, slave_chat_id, tg_chat_id, operation, kwargs, entry_ids) -> bool:
        identifiers = list(entry_ids)
        keys = self.db.get_history_migration_ownership_keys(identifiers)
        try:
            waiter = self.bot.enqueue_history_operation(
                source_key=str(slave_chat_id), target_chat_id=tg_chat_id,
                operation=operation, args=(), kwargs=kwargs, history_entry_ids=identifiers, history_keys=keys,
            )
        except BaseException as error:
            self.logger.warning(
                "History migration entries %s retained because durable enqueue failed: %s",
                identifiers, error,
            )
            return False
        # Ownership transfers to the durable outbound row, not to the Future.
        # The original MsgLog rows are never deleted or rewritten by backfill.
        for identifier in identifiers:
            self.db.delete_history_migration_entry(identifier)
        self.bot.forget_history_entries(keys)
        try:
            waiter.result()
        except BaseException as error:
            self.logger.warning(
                "History migration entries %s failed after durable enqueue: %s", identifiers, error,
            )
        return True

    def _prepare_history_migration_call(
        self,
        entry,
        tg_chat_id: int,
        thread_id: Optional[TelegramTopicID],
    ) -> Optional[tuple[str, dict[str, object]]]:
        if entry.formatted_text == "":
            return None
        if entry.formatted_text is not None:
            kwargs: dict[str, object] = {
                'chat_id': tg_chat_id,
                'text': entry.formatted_text,
                'parse_mode': 'Markdown',
                'disable_notification': True,
            }
            if thread_id is not None:
                kwargs['message_thread_id'] = thread_id
            return 'send_message', kwargs

        original_chat_id, original_msg_id = utils.message_id_str_to_id(
            TgChatMsgIDStr(entry.source_master_msg_id)
        )
        kwargs = {
            'chat_id': tg_chat_id,
            'from_chat_id': original_chat_id,
            'message_id': original_msg_id,
            'disable_notification': True,
        }
        if thread_id is not None:
            kwargs['message_thread_id'] = thread_id
        source = self.db.get_msg_log(master_msg_id=TgChatMsgIDStr(entry.source_master_msg_id))
        if source is None:
            return 'copy_message', kwargs
        if source.master_msg_id_alt:
            original_chat_id, original_msg_id = utils.message_id_str_to_id(
                TgChatMsgIDStr(source.master_msg_id_alt)
            )
            kwargs.update(from_chat_id=original_chat_id, message_id=original_msg_id)
        media_arguments = {
            'Photo': ('send_photo', 'photo'), 'Video': ('send_video', 'video'),
            'Animation': ('send_animation', 'animation'), 'Document': ('send_document', 'document'),
            'Audio': ('send_audio', 'audio'), 'Voice': ('send_voice', 'voice'),
            'Sticker': ('send_sticker', 'sticker'), 'AnimatedSticker': ('send_sticker', 'sticker'),
            'VideoSticker': ('send_sticker', 'sticker'),
        }
        media_call = media_arguments.get(source.media_type)
        if media_call is not None and source.file_id:
            operation, argument = media_call
            fallback = {argument: source.file_id}
            if argument != 'sticker' and source.text:
                fallback['caption'] = source.text
            # The stored file ID is fetched with its owner, not used to pin
            # the sender. Recovered bytes use the ordinary outbound selection.
            kwargs[HISTORY_REPLAY_KEY] = {
                'fallback_operation': operation, 'fallback_kwargs': fallback,
                'source_sender_bot_id': source.file_bot_id,
            }
        return 'copy_message', kwargs

    @classmethod
    def _cut_caption(cls, text: str) -> str:
        """Cut a caption to ``MAX_LEN_CAPTION`` as Telegram counts it, in UTF-16 code units."""
        units = text.encode("utf-16-le")
        if len(units) <= cls.MAX_LEN_CAPTION * 2:
            return text
        return units[:(cls.MAX_LEN_CAPTION - 1) * 2].decode("utf-16-le", "ignore") + "…"

    @staticmethod
    def truncate_ellipsis(text: str, length: int) -> str:
        """Truncate a string with ellipsis added to the end if needed."""
        if len(text) <= length:
            return text
        return text[:length - 1] + "…"
