# coding=utf-8

import html
import logging
import mimetypes
import os
import time
import gettext
import shlex
from gettext import NullTranslations, translation
from typing import Any, Optional, List, Callable, override
from xmlrpc.server import SimpleXMLRPCServer

import telegram  # lgtm [py/import-and-import-from]
import telegram.constants
import telegram.error
from language_tags import tags
from PIL import Image, WebPImagePlugin
from ruamel.yaml import YAML
from telegram import Update, Message
from telegram.constants import ChatType
from telegram.ext import CommandHandler, CallbackQueryHandler, ContextTypes, TypeHandler

import ehforwarderbot  # lgtm [py/import-and-import-from]
from ehforwarderbot import Channel, coordinator
from ehforwarderbot.channel import MasterChannel
from ehforwarderbot.message import Message as EFBMessage
from ehforwarderbot.chat import Chat
from ehforwarderbot.status import Status
from ehforwarderbot.constants import MsgType
from ehforwarderbot.exceptions import EFBException, EFBOperationNotSupported, EFBChatNotFound, \
    EFBMessageReactionNotPossible
from ehforwarderbot.status import ReactToMessage
from ehforwarderbot.types import ModuleID, InstanceID, MessageID, ReactionName, ChatID
from .aggregation_settings import AggregationSettings
from . import utils as etm_utils
from .__version__ import __version__
from .bot_manager import TelegramBotManager
from .chat_binding import ChatBindingManager
from .chat_destination_cache import ChatDestinationCache
from .chat_object_cache import ChatObjectCacheManager
from .commands import CommandsManager
from .custom_emoji import CustomEmojiConfig, CustomEmojiStore, UserEmojiCreator
from .qq_sticker import QQStickers
from .shop_sticker import ShopStickerPacks
from .db import DatabaseManager
from .master_message import MasterMessageProcessor
from .message import ETMMsg
from .paths import LOCALE_DIR, get_config_path
from .ptb_compat import Filters, get_forwarded_chat, sync_reply_html, sync_reply_text
from .rpc_utils import RPCUtilities
from .slave_message import SlaveMessageProcessor
from .utils import ExperimentalFlagsManager, EFBChannelChatIDStr, TelegramChatID, TelegramMessageID


class TelegramChannel(MasterChannel):
    """
    EFB Channel - Telegram (Master)
    Based on python-telegram-bot, Telegram Bot API

    Author: Eana Hufwe <https://github.com/blueset>

    Configuration file example:
        .. code-block:: yaml

            token: "12345678:1a2b3c4d5e6g7h8i9j"
            admins:
            - 102938475
            - 91827364
            flags:
                join_msg_threshold_secs: 10
                multiple_slave_chats: false
    """

    # Meta Info
    channel_name = "Telegram Master"
    channel_emoji = "✈"
    channel_id = ModuleID("blueset.telegram")
    supported_message_types = {MsgType.Text, MsgType.File, MsgType.Voice,
                               MsgType.Image, MsgType.Link, MsgType.Location,
                               MsgType.Sticker, MsgType.Video, MsgType.Animation,
                               MsgType.Status}
    __version__ = __version__

    # Data
    _stop_polling = False
    timeout_count = 0
    last_poll_confliction_time = 0.0
    CONFLICTION_TIMEOUT = 60  # seconds since last confliction warnings received
    START_WAIT = 30  # seconds that a slave's message waits at most for the bot manager to start

    # Constants
    config: dict[str, Any]  # read from YAML

    # Translator
    translator: NullTranslations = translation("efb_telegram_master",
                                               os.fspath(LOCALE_DIR),
                                               fallback=True)
    locale: Optional[str] = None

    # RPC server
    rpc_server: Optional[SimpleXMLRPCServer] = None

    def __init__(self, instance_id: Optional[InstanceID] = None) -> None:
        """
        Initialization.
        """
        super().__init__(instance_id)  # type: ignore[arg-type]  # upstream Channel.__init__ accepts None but isn't annotated as Optional

        # Check PIL support for WebP
        Image.init()
        if 'WEBP' not in Image.ID or not getattr(WebPImagePlugin, "SUPPORTED", None):
            raise EFBException(self._("WebP support of Pillow is required.\n"
                                      "Please refer to Pillow Documentation for instructions.\n"
                                      "https://pillow.readthedocs.io/"))

        # Suppress debug logs from dependencies
        # logging.getLogger('requests').setLevel(logging.CRITICAL)
        # logging.getLogger('urllib3').setLevel(logging.CRITICAL)
        # logging.getLogger('telegram.bot').setLevel(logging.CRITICAL)
        # logging.getLogger('telegram.vendor.ptb_urllib3.urllib3.connectionpool').setLevel(logging.CRITICAL)

        # Set up logger
        self.logger: logging.Logger = logging.getLogger(__name__)

        # Load configs
        self.load_config()

        # Load predefined MIME types
        mimetypes.init(files=["mimetypes"])

        # Initialize managers
        self.flag: ExperimentalFlagsManager = ExperimentalFlagsManager(self)
        self.db: DatabaseManager = DatabaseManager(self)
        self.custom_emoji: CustomEmojiStore = CustomEmojiStore(self.db, CustomEmojiConfig.from_channel_config(self.config))
        self.custom_emoji.load()
        self.chat_manager: ChatObjectCacheManager = ChatObjectCacheManager(self)
        self.chat_dest_cache: ChatDestinationCache = ChatDestinationCache(self.flag("send_to_last_chat"))
        self.bot_manager: TelegramBotManager = TelegramBotManager(self)
        self.custom_emoji_creator: UserEmojiCreator = UserEmojiCreator(
            self.custom_emoji, self.bot_manager.build_standalone_bot,
            self.bot_manager.me.username if self.bot_manager.me else None, self._("ETM user avatars"))
        self.qq_stickers: QQStickers = QQStickers(
            self.db, self.bot_manager.build_standalone_bot,
            self.bot_manager.me.username if self.bot_manager.me else None, self.config['admins'][0],
            self.bot_manager._outbound_scheduler.wake_event.set)
        shop_bots = {self.bot_manager.me.username if self.bot_manager.me else None: self.bot_manager.build_standalone_bot()}
        if self.bot_manager.bot_pool:
            shop_bots |= {bot.username: bot._create_bot() for bot in self.bot_manager.bot_pool.bots}
        self.shop_sticker_packs: ShopStickerPacks = ShopStickerPacks(
            self.db, shop_bots, self.config['admins'][0], self.config.get('qq_shop_series') or [])
        self.commands: CommandsManager = CommandsManager(self)
        self.aggregation_settings = AggregationSettings(self)
        self.chat_binding: ChatBindingManager = ChatBindingManager(self)
        self.slave_messages: SlaveMessageProcessor = SlaveMessageProcessor(self)
        # topic_group is either one chat ID or a mapping of chat type to chat ID
        self.topic_group: etm_utils.TopicGroup = self.flag('topic_group')

        if not self.flag('auto_locale'):
            self.translator = translation("efb_telegram_master",
                                          os.fspath(LOCALE_DIR),
                                          fallback=True)

        # Observe new messages before commands or the incoming message worker.
        self.bot_manager.dispatcher.add_handler(
            TypeHandler(Update, self.bot_manager.as_async_callback(self.observe_aggregation_boundary)), group=-2)

        # Basic message handlers
        non_edit_filter = Filters.update.message | Filters.update.channel_post
        self.bot_manager.dispatcher.add_handler(
            CommandHandler("start", self.bot_manager.as_async_callback(self.start), filters=non_edit_filter))
        self.bot_manager.dispatcher.add_handler(
            CommandHandler("help", self.bot_manager.as_async_callback(self.help), filters=non_edit_filter))
        self.bot_manager.dispatcher.add_handler(
            CommandHandler("info", self.bot_manager.as_async_callback(self.info), filters=non_edit_filter))
        self.bot_manager.dispatcher.add_handler(
            CallbackQueryHandler(self.bot_manager.as_async_callback(self.void_callback_handler), pattern="void"))
        self.bot_manager.dispatcher.add_handler(
            CommandHandler("react", self.bot_manager.as_async_callback(self.react), filters=non_edit_filter)
        )

        self.bot_manager.dispatcher.add_handler(
            CommandHandler("confirm_send", self.bot_manager.as_async_callback(self.confirm_send), filters=non_edit_filter)
        )

        # Register master message handlers after commands to prevent commands
        # commands to be delivered as messages
        self.master_messages: MasterMessageProcessor = MasterMessageProcessor(self)
        self.bot_manager.dispatcher.add_handler(
            CallbackQueryHandler(self.bot_manager.as_async_callback(self.bot_manager.session_expired)))

        self.bot_manager.dispatcher.add_error_handler(self.bot_manager.as_async_callback(self.error))

        self.rpc_utilities = RPCUtilities(self)

    def observe_aggregation_boundary(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Close text append eligibility when a new Telegram message arrives."""
        message = update.message or update.channel_post
        if message is None:
            return
        manager = self.bot_manager
        author = message.from_user
        own_ids = {manager.me.id} if manager.me is not None else set()
        if manager.bot_pool:
            own_ids.update(bot.bot_id for bot in manager.bot_pool.bots)
        if author is not None and author.id in own_ids:
            return
        # In an ordinary group a reply carries the first message of its reply chain here, not a topic.
        topic = str(message.message_thread_id) if message.is_topic_message else None
        replied_to = getattr(message, "reply_to_message", None)
        manager.live_aggregation.close_destination(message.chat_id, topic,
                                                   replied_to.message_id if replied_to else None)

    @property
    def _(self) -> Callable[[str], str]:
        return self.translator.gettext

    @property
    def ngettext(self) -> Callable[[str, str, int], str]:
        return self.translator.ngettext

    def load_config(self) -> None:
        """
        Load configuration from path specified by the framework.

        Configuration file is in YAML format.
        """
        config_path = get_config_path(self.channel_id)
        if not config_path.exists():
            raise FileNotFoundError(self._("Config File does not exist. ({path})").format(path=config_path))
        with config_path.open() as f:
            data = YAML().load(f)

            # Verify configuration
            if not isinstance(data.get('token', None), str):
                raise ValueError(self._('Telegram bot token must be a string'))
            if isinstance(data.get('admins', None), int):
                data['admins'] = [data['admins']]
            if isinstance(data.get('admins', None), str) and data['admins'].isdigit():
                data['admins'] = [int(data['admins'])]
            if not isinstance(data.get('admins', None), list) or not data['admins']:
                raise ValueError(self._("Admins' user IDs must be a list of one number or more."))
            for i in range(len(data['admins'])):
                if isinstance(data['admins'][i], str) and data['admins'][i].isdigit():
                    data['admins'][i] = int(data['admins'][i])
                if not isinstance(data['admins'][i], int):
                    raise ValueError(self._('Admin ID is expected to be an int, but {data} is found.')
                                     .format(data=data['admins'][i]))

            # Validate auxiliary_bots config
            aux_bots = data.get('auxiliary_bots', [])
            if aux_bots:
                if not isinstance(aux_bots, list):
                    raise ValueError(self._('auxiliary_bots must be a list.'))
                main_token = data['token']
                seen_tokens = {main_token}
                for idx, entry in enumerate(aux_bots):
                    if not isinstance(entry, dict) or not isinstance(entry.get('token'), str):
                        raise ValueError(
                            self._('auxiliary_bots[{idx}] must have a "token" string.').format(idx=idx))
                    if entry['token'] in seen_tokens:
                        raise ValueError(
                            self._('Duplicate token found in auxiliary_bots[{idx}].').format(idx=idx))
                    seen_tokens.add(entry['token'])

            self.config = data.copy()

    def info(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """
        Show info of the current telegram conversation.
        Triggered by `/info`.
        """
        assert isinstance(update, Update)
        assert isinstance(update.effective_message, Message)
        if update.effective_message.chat.type != ChatType.PRIVATE:  # Group message
            if update.effective_chat and update.effective_chat.is_forum:
                msg = self.info_topic(update)
            else:
                msg = self.info_group(update)
        elif (forwarded_chat := get_forwarded_chat(update.effective_message)) and \
                forwarded_chat.type == ChatType.CHANNEL:  # Forwarded channel command.
            msg = self.info_channel(update)
        else:  # Talking to the bot.
            msg = self.info_general()

        if len(msg) > 4095:
            for x in range(0, len(msg), 4095):
                sync_reply_text(self.bot_manager, update.effective_message, msg[x:x + 4095])
        else:
            sync_reply_text(self.bot_manager, update.effective_message, msg)

    def info_topic(self, update: Update) -> str:
        """Generate string for chat linking info of a topic."""
        assert isinstance(update, Update)
        assert isinstance(update.effective_message, Message)

        topic_links = self.db.get_topic_slaves(topic_chat_id=TelegramChatID(update.effective_message.chat_id))
        thread_id = update.effective_message.message_thread_id
        chat_ids: List[EFBChannelChatIDStr] = []
        if thread_id:
            if topic_links:
                for (dest, topic_id) in topic_links:
                    if topic_id == thread_id:
                        chat_ids = [dest]
                        break
            if not chat_ids:
                return "This chat is not managed by this bot"
        else:
            if topic_links:
                chat_ids = [c for c, t in topic_links]

        msg = self._("The topic {topic_name} ({topic_id}) is linked to:").format(
            topic_name=update.effective_message.chat.title,
            topic_id=update.effective_message.chat_id)
        msg += self.build_link_chats_info_str(chat_ids)
        return msg

    def info_general(self) -> str:
        """Generate string for information of the current running EFB instance."""
        if self.instance_id:
            if coordinator.profile != "default":
                msg = self._(
                    "This is EFB Telegram Master Channel {version}, running on profile “{profile}”, "
                    "instance “{instance}”, on EFB {fw_version}.")
            else:  # Default profile
                msg = self._(
                    "This is EFB Telegram Master Channel {version}, running on default profile, "
                    "instance “{instance}”, on EFB {fw_version}.")
        else:  # Default instance
            if coordinator.profile != "default":
                msg = self._(
                    "This is EFB Telegram Master Channel {version}, running on profile “{profile}”, "
                    "default instance, on EFB {fw_version}.")
            else:  # Default profile
                msg = self._(
                    "This is EFB Telegram Master Channel {version}, running on default profile and instance, "
                    "on EFB {fw_version}.")
        msg = msg.format(version=self.__version__, fw_version=ehforwarderbot.__version__,
                         profile=coordinator.profile, instance=self.instance_id)
        msg += "\n" + self.ngettext("{count} slave channel activated:",
                                    "{count} slave channels activated:",
                                    len(coordinator.slaves)).format(count=len(coordinator.slaves))
        for i in coordinator.slaves:
            msg += "\n- %s %s (%s, %s)" % (coordinator.slaves[i].channel_emoji,
                                           coordinator.slaves[i].channel_name,
                                           i, coordinator.slaves[i].__version__)
        if coordinator.middlewares:
            msg += self.ngettext("\n\n{count} middleware activated:", "\n\n{count} middlewares activated:",
                                 len(coordinator.middlewares)).format(count=len(coordinator.middlewares))
            for i in coordinator.middlewares:
                msg += "\n- %s (%s, %s)" % (i.middleware_name, i.middleware_id, i.__version__)
        return msg

    def info_channel(self, update: Update) -> str:
        """Generate string for chat linking info of a channel."""
        assert update.effective_message
        chat = get_forwarded_chat(update.effective_message)
        assert chat is not None
        links = self.db.get_chat_assoc(master_uid=etm_utils.chat_id_to_str(self.channel_id, ChatID(str(chat.id))))
        if links:  # Linked chat
            # TRANSLATORS: ‘channel’ here refers to a Telegram channel.
            msg = self._("The channel {group_name} ({group_id}) is linked to:") \
                .format(group_name=chat.title,
                        group_id=chat.id)
            msg += self.build_link_chats_info_str(links)
        else:
            # TRANSLATORS: ‘channel’ here means an EFB channel.
            msg = self._("The channel {group_name} ({group_id}) is "
                         "not linked to any remote chat. "
                         "To link one, use /link.").format(group_name=chat.title,
                                                           group_id=chat.id)
        return msg

    def info_group(self, update: Update) -> str:
        """Generate string for chat linking info of a group."""
        assert update.message  # channel posts stop at the handler for non-admins
        links = self.db.get_chat_assoc(
            master_uid=etm_utils.chat_id_to_str(self.channel_id, ChatID(str(update.message.chat_id))))
        if links:  # Linked chat
            msg = self._("The group {group_name} ({group_id}) is linked to:").format(
                group_name=update.message.chat.title,
                group_id=update.message.chat_id)
            msg += self.build_link_chats_info_str(links)
        else:
            msg = self._("The group {group_name} ({group_id}) is not linked to any remote chat. "
                         "To link one, use /link.").format(group_name=update.message.chat.title,
                                                           group_id=update.message.chat_id)
        return msg

    def build_link_chats_info_str(self, links: List[EFBChannelChatIDStr]) -> str:
        """Build a string indicating all linked chats in argument.

        Returns:
            String that starts with a line break.
        """
        msg = ""
        for i in links:
            channel_id, chat_id, _ = etm_utils.chat_id_str_to_id(i)
            chat_object = self.chat_manager.get_chat(channel_id, chat_id)
            if chat_object:
                msg += "\n- %s (%s:%s)" % (chat_object.full_name,
                                           channel_id, chat_id)
            else:
                try:
                    module = coordinator.get_module_by_id(channel_id)
                    if isinstance(module, Channel):
                        channel_name = f"{module.channel_emoji} {module.channel_name}"
                    else:  # module is Middleware
                        channel_name = module.middleware_name
                    msg += self._("\n- {channel_name}: Unknown chat ({channel_id}:{chat_id})").format(
                        channel_name=channel_name,
                        channel_id=channel_id,
                        chat_id=chat_id
                    )
                except NameError:
                    # TRANSLATORS: ‘channel’ here means an EFB channel.
                    msg += self._("\n- Unknown channel {channel_id}: ({chat_id})").format(
                        channel_id=channel_id,
                        chat_id=chat_id
                    )
        return msg

    def update_locale(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.flag('auto_locale'):
            return
        if not update.effective_user or not update.effective_user.language_code:
            return

        language_code = update.effective_user.language_code
        if language_code == self.locale:
            return

        self.locale = language_code
        tag = tags.tag(language_code)
        if tag.language:
            locale = tag.language.format
            if tag.region:
                locale += "_" + tag.region.format
        else:
            locale = language_code.replace('-', '_')
        self.logger.info("Updating locale to %s", locale)
        self.translator = gettext.translation(
            "efb_telegram_master",
            os.fspath(LOCALE_DIR),
            languages=[locale, 'C'],
            fallback=True,
        )

    def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """
        Process bot command `/start`.
        """
        assert isinstance(update, Update)
        assert isinstance(update.effective_message, telegram.Message)
        assert isinstance(update.effective_chat, telegram.Chat)
        command_args = self._resolve_command_args(update.effective_message.text, context.args)
        if command_args:  # Group binding command
            forwarded_chat = get_forwarded_chat(update.effective_message)
            topic_groups = etm_utils.topic_forum_ids(self.topic_group)
            if (update.effective_message.chat.type != ChatType.PRIVATE and
                update.effective_chat.id not in topic_groups) or \
                    (forwarded_chat and
                     forwarded_chat.type == ChatType.CHANNEL and
                     forwarded_chat.id not in topic_groups):
                self.chat_binding.link_chat(update, command_args)
            else:
                self.bot_manager.send_message(update.effective_chat.id,
                                              self._('You cannot link remote chats to here. Please try again.'))
        else:
            txt = self._("This is EFB Telegram Master Channel.\n\n"
                         "To learn more, please visit https://etm.1a23.studio .")
            self.bot_manager.send_message(update.effective_chat.id, txt)

    @staticmethod
    def _resolve_command_args(message_text: Optional[str], parsed_args: Optional[List[str]]) -> List[str]:
        args = list(parsed_args or [])
        if not message_text:
            return args
        try:
            raw_args = shlex.split(message_text)[1:]
        except ValueError:
            raw_args = message_text.split()[1:]
        if len(raw_args) > len(args):
            return raw_args
        return args

    def confirm_send(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """An admin may confirm a held send by replying to its actual Telegram message."""
        user, message = update.effective_user, update.effective_message
        if user is None or user.id not in self.config["admins"] or message is None:
            return
        args = context.args or []
        if len(args) != 1 or not args[0].isdigit() or message.reply_to_message is None:
            sync_reply_text(self.bot_manager, message,
                            "Reply to the already delivered bot message with /confirm_send <queue-row-id>. This does not resend it.")
            return
        try:
            # Nested reply file IDs belong to this main bot receiving the update.
            complete = self.bot_manager.confirm_queued_delivery(
                int(args[0]), message.reply_to_message, file_bot_id="__main__",
            )
        except ValueError as error:
            sync_reply_text(self.bot_manager, message, str(error))
            return
        sync_reply_text(self.bot_manager, message,
                        "Delivery confirmed; stored message log retained. No resend was made." if complete else
                        "Telegram receipt saved; MsgLog reconciliation remains pending. No resend will be made.")

    def react(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """React to a message."""
        assert isinstance(update, Update)
        assert isinstance(update.effective_message, Message)
        message: Message = update.effective_message

        reaction = None
        args = message.text and message.text.split(' ', 1)
        if args and len(args) > 1:
            reaction = ReactionName(args[1])

        if not message.reply_to_message:
            sync_reply_html(self.bot_manager, message,
                            self._("Reply to a message with this command and an emoji "
                                   "to send a reaction. "
                                   "Ex.: <code>/react 👍</code>.\n"
                                   "Send <code>/react -</code> to remove your reaction "
                                   "from a message."))
            return

        target: Message = message.reply_to_message
        msg_log = self.db.get_msg_log(master_msg_id=etm_utils.message_id_to_str(chat_id=TelegramChatID(target.chat_id),
                                                                                message_id=TelegramMessageID(target.message_id)),
                                     include_managed_alt=True)
        if msg_log is None:
            sync_reply_text(self.bot_manager, message,
                            self._("The message you replied to is not recorded in ETM database. "
                                   "You cannot react to this message."))
            return

        if msg_log.aggregate:
            sync_reply_text(self.bot_manager, message,
                            self._("Reactions to aggregated messages are not supported yet."))
            return

        if not reaction:
            msg_log_obj: ETMMsg = msg_log.build_etm_msg(self.chat_manager)
            reactors = msg_log_obj.reactions
            if not reactors:
                sync_reply_html(self.bot_manager, message,
                                self._("This message has no reactions yet. "
                                       "Reply to a message with this command and "
                                       "an emoji to send a reaction. "
                                       "Ex.: <code>/react 👍</code>."))
                return
            else:
                text = ""
                for key, values in reactors.items():
                    if not values:
                        continue
                    text += f"{key}:\n"
                    for j in values:
                        text += f"    {j.display_name}\n"
                text = text.strip()
                sync_reply_text(self.bot_manager, message, text)
                return

        message_id = msg_log.slave_message_id
        channel_id, chat_uid, _ = etm_utils.chat_id_str_to_id(EFBChannelChatIDStr(msg_log.slave_origin_uid))

        if channel_id not in coordinator.slaves:
            sync_reply_text(self.bot_manager, message,
                            self._("The slave channel involved in this message ({}) is not available. "
                                   "You cannot react to this message.").format(channel_id))
            return

        channel = coordinator.slaves[channel_id]

        if channel.suggested_reactions is None:
            sync_reply_text(self.bot_manager, message,
                            self._("The channel involved in this message ({}) does not accept reactions. "
                                   "You cannot react to this message.").format(channel_id))
            return

        try:
            chat_obj = channel.get_chat(chat_uid)
        except EFBChatNotFound:
            sync_reply_text(self.bot_manager, message,
                            self._("The chat involved in this message ({}) is not found. "
                                   "You cannot react to this message.").format(chat_uid))
            return

        if reaction == ReactionName("-"):
            reaction = None

        try:
            coordinator.send_status(ReactToMessage(chat=chat_obj, msg_id=message_id, reaction=reaction))
        except EFBOperationNotSupported:
            sync_reply_text(self.bot_manager, message, self._("You cannot react anything to this message."))
            return
        except EFBMessageReactionNotPossible:
            prompt = self._("{} is not accepted as a reaction to this message.").format(reaction)
            if channel.suggested_reactions:
                # TRANSLATORS: {} is a list of names of possible reactions, separated with comma.
                prompt += "\n" + self._("You may want to try: {}").format(", ".join(channel.suggested_reactions[:10]))
            sync_reply_text(self.bot_manager, message, prompt)
            return

    def help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        assert isinstance(update, Update)
        assert isinstance(update.message, Message)
        txt = self._("EFB Telegram Master Channel\n"
                     "/link\n"
                     "    Link a remote chat to an empty Telegram group.\n"
                     "    Followed by a regular expression to filter results.\n"
                     "/chat\n"
                     "    Generate a chat head to start a conversation.\n"
                     "    Followed by a regular expression to filter results.\n"
                     "/extra\n"
                     "    List all additional features from slave channels.\n"
                     "/unlink_all\n"
                     "    Unlink all remote chats in this chat.\n"
                     "/relink <old_forum_id>\n"
                     "    Move linked remote chats from an old forum without copying history.\n"
                     "/relink repair\n"
                     "    Restore cached titles and add available previous-message links to current forum topics.\n"
                     "/info\n"
                     "    Show information of the current Telegram chat.\n"
                     "/aggregation [on|off|reset]\n"
                     "    Show or set text aggregation for a linked source chat.\n"
                     "/react [emoji]\n"
                     "    React to a message with an emoji, or show a list of members reacted.\n"
                     "/update_info\n"
                     "    Update info of linked Telegram group.\n"
                     "    Only works in singly linked group where the bot is an admin.\n"
                     "/rm\n"
                     "    Remove the quoted message from its remote chat.\n"
                     "/confirm_send <queue-row-id>\n"
                     "    Confirm that a held message was delivered, by quoting it. Nothing is sent again.\n"
                     "/help\n"
                     "    Print this command list.")
        sync_reply_text(self.bot_manager, update.message, txt)

    def poll(self) -> None:
        """
        Message polling process.
        """
        self.custom_emoji_creator.start()
        self.qq_stickers.start()
        self.shop_sticker_packs.start()
        self.chat_binding.start_chat_sweep()
        self.bot_manager.polling()

    def error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        """
        Print error to console, and send error message to first admin.
        Triggered by python-telegram-bot error callback.
        """
        assert context.error
        error: Exception = context.error
        if "make sure that only one bot instance is running" in str(error):
            now = time.time()
            # Warn the user only from the second time within ``CONFLICTION_TIMEOUT``
            # seconds to suppress isolated warnings.
            # https://github.com/ehForwarderBot/efb-telegram-master/issues/103
            if now - self.last_poll_confliction_time < self.CONFLICTION_TIMEOUT:
                msg = self._('Conflicted polling detected. If this error persists, '
                             'please ensure you are running only one instance of this Telegram bot.')
                self.logger.critical(msg)
                self.bot_manager.send_message(self.config['admins'][0], msg)
            self.last_poll_confliction_time = now
            return
        if "Invalid server response" in str(error) and not update:
            self.logger.error("Boom! Telegram API is no good. (Invalid server response.)")
            return
        # noinspection PyBroadException
        try:
            raise error
        except telegram.error.Forbidden:
            self.logger.error("The bot is not authorised to send update:\n%s\n%s", str(update), str(error))
        except telegram.error.BadRequest as e:
            assert isinstance(update, Update)
            if e.message == "Message is not modified" and update.callback_query:
                self.logger.error("Chill bro, don't click that fast.")
            else:
                self.logger.exception("Message request is invalid.\n%s\n%s", str(update), str(error))
                self.bot_manager.send_message(self.config['admins'][0],
                                              self._("Message request is invalid.\n{error}\n"
                                                     "<code>{update}</code>").format(
                                                  error=html.escape(str(error)), update=html.escape(str(update))),
                                              parse_mode="HTML")
        except (telegram.error.TimedOut, telegram.error.NetworkError):
            self.timeout_count += 1
            self.logger.error("Poor internet connection detected.\n"
                              "Number of network error occurred since last startup: %s\n%s\nUpdate: %s",
                              self.timeout_count, str(error), str(update))
            if isinstance(update, Update) and isinstance(update.message, Message):
                sync_reply_html(
                    self.bot_manager,
                    update.message,
                    self._("This message is not processed due to poor internet environment "
                           "of the server.\n"
                           "<code>{code}</code>").format(code=html.escape(str(error))),
                    quote=True,
                )

            timeout_interval = self.flag('network_error_prompt_interval')
            if timeout_interval > 0 and self.timeout_count % timeout_interval == 0:
                self.bot_manager.send_message(self.config['admins'][0],
                                              self.ngettext("<b>EFB Telegram Master channel</b>\n"
                                                            "You may have a poor internet connection on your server. "
                                                            "Currently {count} network error is detected.\n"
                                                            "For more details, please refer to the log.",
                                                            "<b>EFB Telegram Master channel</b>\n"
                                                            "You may have a poor internet connection on your server. "
                                                            "Currently {count} network errors are detected.\n"
                                                            "For more details, please refer to the log.",
                                                            self.timeout_count).format(
                                                  count=self.timeout_count),
                                              parse_mode="HTML")
        except telegram.error.ChatMigrated as e:
            assert isinstance(update, Update)
            new_id = e.new_chat_id
            assert isinstance(update.message, Message)
            old_id = ChatID(str(update.message.chat_id))
            count = len(self.db.get_chat_assoc(master_uid=etm_utils.chat_id_to_str(self.channel_id, old_id)))
            self.chat_binding.chat_migration_by_id(old_id, new_id)
            self.bot_manager.send_message(
                new_id, self.ngettext("Chat migration detected.\n"
                                      "All {count} remote chat are now linked to this new group.",
                                      "Chat migration detected.\n"
                                      "All {count} remote chats are now linked to this new group.",
                                      count).format(count=count))
        except Exception:
            try:
                self.bot_manager.send_message(
                    self.config['admins'][0],
                    self._(
                        "EFB Telegram Master channel encountered error <code>{error}</code> "
                        "caused by update <code>{update}</code>. See log for details.").format(
                        error=html.escape(str(error)),
                        update=html.escape(
                            str(update))),
                    parse_mode="HTML")
            except Exception as ex:
                self.logger.exception("Failed to send error message through Telegram: %s", ex)

            finally:
                self.logger.exception('Unhandled telegram bot error!\n'
                                      'Update %s caused error %s. Exception', update, error)

    def _is_stopping(self) -> bool:
        bot_manager = getattr(self, "bot_manager", None)
        manager_stopping = getattr(bot_manager, "_stopping", False)
        if hasattr(manager_stopping, "is_set"):
            manager_stopping = manager_stopping.is_set()
        return bool(
            getattr(self, "_stop_polling_called", False)
            or manager_stopping
        )

    def send_message(self, msg: EFBMessage) -> EFBMessage:
        self.bot_manager.started.wait(self.START_WAIT)
        if self._is_stopping():
            self.logger.debug("Dropping slave message during Telegram Master shutdown: %s", msg)
            return msg
        return self.slave_messages.send_message(msg)

    def send_status(self, status: Status) -> None:
        self.bot_manager.started.wait(self.START_WAIT)
        if self._is_stopping():
            self.logger.debug("Dropping slave status during Telegram Master shutdown: %s", status)
            return None
        return self.slave_messages.send_status(status)

    @override
    def get_message_by_id(self, chat: Chat,
                          msg_id: MessageID) -> Optional[EFBMessage]:
        from .member_selection import current_source_route

        origin_uid = etm_utils.chat_id_to_str(chat=chat)
        target_chat, topic = current_source_route(self, str(origin_uid))
        try:
            resolved = self.db.resolve_source_member(str(origin_uid), str(msg_id), str(target_chat), topic)
        except ValueError:
            return None
        if resolved:
            msg_log, member = resolved
            if member is not None:
                return msg_log.build_source_member(member, self.chat_manager)
            return msg_log.build_etm_msg(self.chat_manager)
        # Preserve legacy independent lookups when their original target was
        # changed; indexed members require an effective current association.
        msg_log = self.db.get_msg_log(slave_origin_uid=origin_uid, slave_msg_id=msg_id)
        if msg_log is not None and not msg_log.aggregate and not msg_log.source_member:
            return msg_log.build_etm_msg(self.chat_manager)
        return None

    def void_callback_handler(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        assert isinstance(update, Update)
        assert update.effective_message
        assert update.effective_chat
        assert update.callback_query
        self.bot_manager.answer_callback_query(update.callback_query.id,
                                               text=self._("This button does nothing."),
                                               chat_id=update.effective_chat.id,
                                               message_id=update.effective_message.message_id,
                                               cache_time=180)

    @override
    def stop_polling(self) -> None:
        if getattr(self, "_stop_polling_called", False):
            return
        self.logger.debug("Gracefully stopping %s (%s).", self.channel_name, self.channel_id)
        # This can take minutes, so messages from the slaves are still taken and sent meanwhile.
        self.bot_manager.stop_updates()
        self.master_messages.stop_worker()
        self.bot_manager.finish_sends()
        if getattr(self, "_stop_polling_called", False):
            return  # Another stop signal came meanwhile and did the rest.
        self._stop_polling_called = True
        self.rpc_utilities.shutdown()
        self.custom_emoji_creator.stop()
        self.qq_stickers.stop()
        self.shop_sticker_packs.stop()
        self.chat_binding.chat_sweep_stopped.set()
        self.chat_binding.title_sync_worker.shutdown(wait=False, cancel_futures=True)
        self.slave_messages.send_all_parts()
        self.bot_manager.graceful_stop()
        self.db.stop_worker()
        self.logger.debug("%s (%s) gracefully stopped.", self.channel_name, self.channel_id)

    def get_chats(self) -> List[Chat]:
        raise EFBOperationNotSupported()
