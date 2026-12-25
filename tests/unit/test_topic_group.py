import datetime
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from telegram import Chat, Message as TelegramMessage, Update
from telegram.error import BadRequest

from ehforwarderbot import Message
from ehforwarderbot.types import ChatID

from efb_telegram_master import utils
from efb_telegram_master.chat_binding import ChatListStorage
from efb_telegram_master.ptb_compat import sync_reply_text
from efb_telegram_master.utils import TelegramChatID, TelegramTopicID, TelegramMessageID


class _ReadOnlyReplyMessage:
    def __init__(self, reply_to_message):
        self.chat = SimpleNamespace(id=0, is_forum=True)
        self.message_id = reply_to_message.message_thread_id + 1
        self.message_thread_id = reply_to_message.message_thread_id
        self._reply_to_message = reply_to_message
        self.to_dict = Mock(return_value={})

    @property
    def reply_to_message(self):
        return self._reply_to_message


def _build_slave_message(slave, chat=None, author=None):
    chat = chat or slave.chat_with_alias
    author = author or chat.self
    msg = Message()
    msg.uid = "topic-group-test"
    msg.chat = chat
    msg.author = author
    msg.text = "topic group text"
    return msg


def _receive(channel, update, while_waiting=lambda: None):
    """Put a message from Telegram into the queue and hand it on, as the worker does."""
    with patch.object(channel.master_messages, "message_queue", Queue()) as waiting:
        channel.master_messages.enqueue_message(update, None)
        while_waiting()
        channel.master_messages.msg(*waiting.get_nowait())


def test_topic_assoc_crud(channel, slave):
    slave_uid = utils.chat_id_to_str(chat=slave.chat_with_alias)
    topic_chat_id = TelegramChatID(10001)
    thread_id = TelegramTopicID(20002)

    channel.db.remove_topic_assoc(slave_uid=slave_uid)
    channel.db.add_topic_assoc(topic_chat_id, thread_id, slave_uid)

    assert channel.db.get_topic_thread_id(slave_uid, topic_chat_id) == thread_id
    assert channel.db.get_topic_slaves(topic_chat_id) == [(slave_uid, thread_id)]
    assert channel.db.get_topic_slave(topic_chat_id, thread_id) == slave_uid

    channel.db.remove_topic_assoc(topic_chat_id=topic_chat_id, message_thread_id=thread_id)
    assert channel.db.get_topic_thread_id(slave_uid, topic_chat_id) is None


def test_get_slave_msg_dest_uses_topic_group(channel, slave):
    topic_group = TelegramChatID(30003)
    msg = _build_slave_message(slave)

    with patch.object(channel.bot_manager, "get_chat_info", return_value=SimpleNamespace(is_forum=True)), \
         patch.object(channel.chat_binding, "create_topic", return_value=TelegramTopicID(40004)) as create_topic, \
         patch.object(channel, "topic_group", topic_group):
        _, (tg_dest, thread_id) = channel.slave_messages.get_slave_msg_dest(msg)

    assert tg_dest == topic_group
    assert thread_id == TelegramTopicID(40004)
    create_topic.assert_called_once_with(
        slave_uid=utils.chat_id_to_str(chat=slave.chat_with_alias),
        telegram_chat_id=topic_group,
    )


@pytest.mark.parametrize("reason,logged", [("Chat not found", ["first"]), ("Not enough rights", ["first", "second"])])
def test_refused_messages_are_logged_once_for_a_missing_chat_and_keep_the_link(channel, slave, caplog, reason, logged):
    slave_uid = utils.chat_id_to_str(chat=slave.chat_with_alias)
    master_uid = utils.chat_id_to_str(channel.channel_id, ChatID("-100500005"))
    channel.db.add_chat_assoc(master_uid, slave_uid)

    try:
        with patch.object(channel.bot_manager, "get_chat_info", side_effect=BadRequest(reason)), \
             patch.object(channel, "topic_group", TelegramChatID(30003)):
            for uid in ("first", "second"):
                msg = _build_slave_message(slave)
                msg.uid = uid
                channel.slave_messages.send_message(msg)
        assert channel.db.get_chat_assoc(slave_uid=slave_uid) == [master_uid]
    finally:
        channel.db.remove_chat_assoc(slave_uid=slave_uid)

    lines = [record.getMessage() for record in caplog.records
             if record.name == "efb_telegram_master.slave_message" and record.levelname == "ERROR"]
    assert lines == [f"[{uid}] Message from {slave_uid} was not delivered to Telegram chat {master_uid}: {reason}"
                     for uid in logged]


def test_flag_manager_reads_top_level_topic_group(channel):
    channel.config["topic_group"] = 34567
    channel.config["flags"] = {}

    flag = utils.ExperimentalFlagsManager(channel)

    assert flag("topic_group") == 34567


def test_create_topic_creates_once_and_reuses_cached_assoc(channel, slave):
    slave_uid = utils.chat_id_to_str(chat=slave.chat_with_alias)
    topic_chat_id = TelegramChatID(50005)
    channel.db.remove_topic_assoc(slave_uid=slave_uid)

    forum_topic = SimpleNamespace(message_thread_id=TelegramTopicID(60006))
    with patch.object(channel.bot_manager, "create_forum_topic", return_value=forum_topic) as create_forum_topic:
        first = channel.chat_binding.create_topic(slave_uid, topic_chat_id)
        second = channel.chat_binding.create_topic(slave_uid, topic_chat_id)

    assert first == TelegramTopicID(60006)
    assert second == TelegramTopicID(60006)
    assert create_forum_topic.call_count == 1
    assert channel.db.get_topic_thread_id(slave_uid, topic_chat_id) == TelegramTopicID(60006)

    channel.db.remove_topic_assoc(slave_uid=slave_uid)


def test_master_message_routes_forum_thread_to_slave(channel, slave):
    topic_chat_id = TelegramChatID(70007)
    thread_id = TelegramTopicID(80008)
    slave_uid = utils.chat_id_to_str(chat=slave.chat_with_alias)
    channel.db.remove_topic_assoc(slave_uid=slave_uid)
    channel.db.add_topic_assoc(topic_chat_id, thread_id, slave_uid)

    message = Mock()
    message.chat = SimpleNamespace(id=int(topic_chat_id), is_forum=True)
    message.message_thread_id = int(thread_id)
    message.reply_to_message = Mock(message_id=int(thread_id) + 1, message_thread_id=int(thread_id))
    message.to_dict.return_value = {}

    update = Update(update_id=1, message=message)

    with patch.object(channel.master_messages, "process_telegram_message") as process_telegram_message:
        _receive(channel, update)

    process_telegram_message.assert_called_once()
    args = process_telegram_message.call_args.args
    kwargs = process_telegram_message.call_args.kwargs
    assert args[2] == slave_uid
    assert kwargs["quote"] is True

    channel.db.remove_topic_assoc(slave_uid=slave_uid)


def test_master_message_ignores_forum_topic_auto_reply_without_mutating_message(channel, slave):
    topic_chat_id = TelegramChatID(80009)
    thread_id = TelegramTopicID(80010)
    slave_uid = utils.chat_id_to_str(chat=slave.chat_with_alias)
    channel.db.remove_topic_assoc(slave_uid=slave_uid)
    channel.db.add_topic_assoc(topic_chat_id, thread_id, slave_uid)

    reply_to_topic_starter = Mock(message_id=int(thread_id), message_thread_id=int(thread_id))
    message = _ReadOnlyReplyMessage(reply_to_topic_starter)
    message.chat.id = int(topic_chat_id)

    update = Update(update_id=3, message=message)

    with patch.object(channel.master_messages, "process_telegram_message") as process_telegram_message:
        _receive(channel, update)

    process_telegram_message.assert_called_once()
    kwargs = process_telegram_message.call_args.kwargs
    assert kwargs["quote"] is False

    channel.db.remove_topic_assoc(slave_uid=slave_uid)


def test_sync_reply_text_keeps_forum_topic_thread():
    bot = Mock()
    bot.send_message.return_value = Mock(message_id=2)
    message = Mock()
    message.chat.id = -100123
    message.message_id = 1
    message.message_thread_id = 456

    sync_reply_text(bot, message, "Processing...")

    bot.send_message.assert_called_once_with(-100123, text="Processing...", message_thread_id=456)


def test_master_message_ignores_unknown_forum_thread(channel, slave):
    topic_chat_id = TelegramChatID(90009)
    thread_id = TelegramTopicID(90010)
    other_slave_uid = utils.chat_id_to_str(chat=slave.chat_with_alias)
    channel.db.remove_topic_assoc(slave_uid=other_slave_uid)
    channel.db.add_topic_assoc(topic_chat_id, TelegramTopicID(42), other_slave_uid)

    message = Mock()
    message.chat = SimpleNamespace(id=int(topic_chat_id), is_forum=True)
    message.message_thread_id = int(thread_id)
    message.reply_to_message = None
    message.to_dict.return_value = {}

    update = Update(update_id=2, message=message)

    with patch.object(channel.master_messages, "process_telegram_message") as process_telegram_message:
        _receive(channel, update)

    process_telegram_message.assert_not_called()
    channel.db.remove_topic_assoc(slave_uid=other_slave_uid)


@pytest.mark.parametrize("topics, later, thread_id, kind, expected", [
    pytest.param([11, 12], None, None, "new", None, id="main-topic-all-chats-in-topics"),
    pytest.param([11], None, None, "new", None, id="main-topic-one-chat-in-its-topic"),
    pytest.param([None], None, None, "new", (0, False), id="main-topic-one-chat-without-topic"),
    pytest.param([11, 12], None, 12, "edit", (0, True), id="edit-goes-where-the-message-went"),
    pytest.param([11, 12], [12, 11], 11, "new", (0, False), id="topics-swapped-while-waiting"),
    pytest.param([None, None], [None, 12], 13, "reply", (0, False), id="first-topic-made-while-waiting"),
])
def test_forum_message_goes_to_the_chat_known_on_arrival(channel, slave, topics, later, thread_id, kind, expected):
    """``topics`` are those of the linked chats; the message replied to or edited is logged for the first of them."""
    forum_chat_id = TelegramChatID(-100500006)
    master_uid = utils.chat_id_to_str(channel.channel_id, ChatID(str(forum_chat_id)))
    slave_uids = [utils.chat_id_to_str(chat=chat) for chat in (slave.chat_with_alias, slave.chat_without_alias)]

    def link(threads):
        channel.db.remove_chat_assoc(master_uid=master_uid)
        for slave_uid, thread in zip(slave_uids, threads):
            channel.db.add_chat_assoc(master_uid, slave_uid, multiple_slave=True)
            if thread:
                channel.db.add_topic_assoc(forum_chat_id, TelegramTopicID(thread), slave_uid)

    def message(message_id, **kwargs):
        return TelegramMessage(message_id, datetime.datetime.now(datetime.timezone.utc),
                               Chat(forum_chat_id, "supergroup", is_forum=True), text="text",
                               message_thread_id=thread_id, **kwargs)

    received = message(2, reply_to_message=message(1) if kind == "reply" else None)
    update = Update(4, **{"edited_message" if kind == "edit" else "message": received})
    logged = Mock(slave_origin_uid=slave_uids[0], aggregate=None, source_member=None)
    link(topics)
    try:
        with patch.object(channel.db, "get_msg_log", return_value=logged), \
             patch.object(channel.master_messages, "process_telegram_message") as process_telegram_message:
            _receive(channel, update, while_waiting=lambda: later and link(later))
    finally:
        channel.db.remove_chat_assoc(master_uid=master_uid)

    handed_on = [(slave_uids.index(call.args[2]), call.kwargs["quote"])
                 for call in process_telegram_message.call_args_list]
    assert handed_on == ([expected] if expected else [])


TOPIC_EMOJI_CASES = [
    pytest.param(True, True, "{channel}{kind} {name}", id="defaults"),
    pytest.param(False, True, "{kind} {name}", id="channel-emoji-off"),
    pytest.param(True, False, "{channel} {name}", id="chat-type-emoji-off"),
    pytest.param(False, False, "{name}", id="both-off"),
]


@pytest.fixture
def topic_names(channel, slave, monkeypatch):
    """Set the topic emoji flags and compute the expected name for the aliased chat."""
    chat = channel.chat_binding.chat_manager.get_chat(slave.channel_id, slave.chat_with_alias.uid, build_dummy=True)

    def configure(channel_emoji, chat_type_emoji, template):
        monkeypatch.setitem(channel.flag.config, "topic_channel_emoji", channel_emoji)
        monkeypatch.setitem(channel.flag.config, "topic_chat_type_emoji", chat_type_emoji)
        return template.format(channel=slave.channel_emoji, kind=chat.chat_type_emoji, name=chat.display_name)

    return configure


@pytest.mark.parametrize(("channel_emoji", "chat_type_emoji", "template"), TOPIC_EMOJI_CASES)
def test_create_topic_names_topic_by_emoji_flags(channel, slave, topic_names, channel_emoji, chat_type_emoji, template):
    expected = topic_names(channel_emoji, chat_type_emoji, template)
    slave_uid = utils.chat_id_to_str(chat=slave.chat_with_alias)
    channel.db.remove_topic_assoc(slave_uid=slave_uid)

    forum_topic = SimpleNamespace(message_thread_id=TelegramTopicID(61001))
    try:
        with patch.object(channel.bot_manager, "create_forum_topic", return_value=forum_topic) as create_forum_topic:
            channel.chat_binding.create_topic(slave_uid, TelegramChatID(-100500001))
    finally:
        channel.db.remove_topic_assoc(slave_uid=slave_uid)

    create_forum_topic.assert_called_once_with(chat_id=TelegramChatID(-100500001), name=expected)


@pytest.mark.parametrize(("channel_emoji", "chat_type_emoji", "template"), TOPIC_EMOJI_CASES)
def test_topic_refresh_paths_name_topic_by_emoji_flags(
        channel, slave, topic_names, channel_emoji, chat_type_emoji, template):
    expected = topic_names(channel_emoji, chat_type_emoji, template)
    slave_uid = utils.chat_id_to_str(chat=slave.chat_with_alias)
    forum_chat_id = TelegramChatID(-100500002)
    thread_id = TelegramTopicID(61002)
    channel.db.remove_topic_assoc(slave_uid=slave_uid)
    channel.db.add_topic_assoc(forum_chat_id, thread_id, slave_uid)
    expected_call = {"chat_id": forum_chat_id, "message_thread_id": thread_id, "name": expected,
                     "icon_custom_emoji_id": ""}

    message = Mock(chat_id=int(forum_chat_id), message_thread_id=int(thread_id))
    message.chat = SimpleNamespace(id=int(forum_chat_id), is_forum=True)
    update = Update(update_id=2, message=message)
    try:
        with patch.object(channel.bot_manager, "edit_forum_topic") as edit_forum_topic, \
             patch.object(channel.chat_binding, "_get_chat_info_and_picture", return_value=(None, None, None)):
            assert channel.chat_binding._update_single_topic_info(forum_chat_id, thread_id, slave_uid)
            edit_forum_topic.assert_called_once_with(**expected_call)

            edit_forum_topic.reset_mock()
            with patch("efb_telegram_master.chat_binding.sync_reply_text"):
                channel.chat_binding.update_thread_info(update, Mock())
            edit_forum_topic.assert_called_once_with(**expected_call)
    finally:
        channel.db.remove_topic_assoc(slave_uid=slave_uid)


@pytest.mark.parametrize(("channel_emoji", "chat_type_emoji", "template"), TOPIC_EMOJI_CASES)
def test_relink_and_repair_name_topic_by_emoji_flags(
        channel, slave, topic_names, channel_emoji, chat_type_emoji, template):
    expected = topic_names(channel_emoji, chat_type_emoji, template)
    slave_uid = utils.chat_id_to_str(chat=slave.chat_with_alias)
    old_forum_id = TelegramChatID(-100500003)
    new_forum_id = TelegramChatID(-100500004)
    old_master_uid = utils.chat_id_to_str(channel.channel_id, ChatID(str(old_forum_id)))
    channel.db.remove_topic_assoc(slave_uid=slave_uid)
    channel.db.add_chat_assoc(old_master_uid, slave_uid, multiple_slave=True)
    message = Mock()
    message.chat = SimpleNamespace(id=int(new_forum_id), is_forum=True)
    update = Update(update_id=3, message=message)

    try:
        with patch.object(channel.bot_manager, "get_chat_info", return_value=SimpleNamespace(is_forum=True)), \
             patch.object(channel.bot_manager, "create_forum_topic",
                          return_value=SimpleNamespace(message_thread_id=TelegramTopicID(61003))) as create_forum_topic, \
             patch.object(channel.bot_manager, "send_message"), \
             patch.object(channel.chat_binding, "_update_single_topic_info"), \
             patch("efb_telegram_master.chat_binding.sync_reply_text"):
            channel.chat_binding.relink_forum(update, SimpleNamespace(args=[str(old_forum_id)]))
        create_forum_topic.assert_called_once_with(chat_id=new_forum_id, name=expected)

        # Repair restores the same name when the chat is only known from its stored row.
        channel.chat_binding.chat_manager.cache.pop((slave.channel_id, slave.chat_with_alias.uid), None)
        stored = channel.db.get_slave_chat_info(slave.channel_id, slave.chat_with_alias.uid)
        assert stored is not None
        stored.pickle = None
        stored.save()
        with patch.object(channel.bot_manager, "edit_forum_topic") as edit_forum_topic, \
             patch("efb_telegram_master.chat_binding.sync_reply_text"):
            channel.chat_binding.relink_forum(update, SimpleNamespace(args=["repair"]))
        edit_forum_topic.assert_called_once_with(
            chat_id=new_forum_id, message_thread_id=TelegramTopicID(61003), name=expected)
        remembered = channel.db.get_slave_chat_info(slave.channel_id, slave.chat_with_alias.uid)
        assert remembered.applied_topic_name == f"{new_forum_id} 61003 {expected}"
        assert remembered.slave_chat_name == stored.slave_chat_name
    finally:
        channel.db.remove_topic_assoc(slave_uid=slave_uid)
        channel.db.remove_chat_assoc(slave_uid=slave_uid)
