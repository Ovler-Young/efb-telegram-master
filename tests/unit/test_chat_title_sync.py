import io
import threading
from types import MethodType, SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from ehforwarderbot import Channel
from ehforwarderbot.chat import GroupChat
from ehforwarderbot.exceptions import EFBChatNotFound
from ehforwarderbot.status import MessageRemoval
from PIL import Image
from telegram import Update
from telegram.error import BadRequest

from efb_telegram_master import utils
from efb_telegram_master.bot_manager import TelegramBotManager
from efb_telegram_master.utils import TelegramChatID, TelegramTopicID
from .test_live_aggregate_runtime import runtime  # noqa: F401
from .test_live_aggregate_source import drain, processor, queue_worker
from .test_message_parts import change, message_of, shown  # noqa: F401

FULL = "北京化工大学2023迎新交流大群"
CUT = "北京化工大学2023迎新"
FORUM = TelegramChatID(-100500010)
THREAD = TelegramTopicID(61010)
GROUP = TelegramChatID(-100500011)
UPDATE_INFO = Update.de_json({"update_id": 1, "message": {
    "message_id": 10, "date": 1, "text": "/update_info", "chat": {"id": GROUP, "type": "supergroup"}}}, None)


@pytest.fixture
def remote(channel, slave):
    """Build the remote group as a channel would report it, and forget it afterwards."""
    uid = "title_sync_group"
    slave_uid = utils.chat_id_to_str(slave.channel_id, uid)

    def forget():
        channel.chat_manager.delete_chat_object(slave.channel_id, uid)
        channel.db.delete_slave_chat_info(slave.channel_id, uid)
        channel.db.remove_chat_assoc(slave_uid=slave_uid)
        channel.db.remove_topic_assoc(slave_uid=slave_uid)
        channel.chat_binding._synced_titles.clear()
        channel.chat_binding._photo_checked_at.clear()

    forget()
    yield lambda name: GroupChat(channel=slave, uid=uid, name=name)
    forget()


def link_group(channel, chat):
    channel.db.add_chat_assoc(utils.chat_id_to_str(channel.channel_id, str(GROUP)), utils.chat_id_to_str(chat=chat))


def link_topic(channel, chat):
    channel.db.add_topic_assoc(FORUM, THREAD, utils.chat_id_to_str(chat=chat))


def join_photo_checks():
    for thread in threading.enumerate():
        if thread.name == "ETM photo check":
            thread.join(10)
            assert not thread.is_alive()


def sync(channel, chat):
    channel.chat_binding.sync_chat_title(chat)
    channel.chat_binding.title_sync_worker.submit(lambda: None).result(timeout=10)


def test_title_follows_a_rename(channel, remote):
    chat = channel.chat_manager.update_chat_obj(remote("旧群名"))
    link_group(channel, chat)  # linking a group drops topic links, so it goes first
    link_topic(channel, chat)
    tg_chat = SimpleNamespace(title=chat.chat_title, is_forum=False)

    with patch.object(channel.bot_manager, "get_chat_info", return_value=tg_chat), \
            patch.object(channel.bot_manager, "set_chat_title") as set_title, \
            patch.object(channel.bot_manager, "set_chat_description"), \
            patch.object(channel.bot_manager, "edit_forum_topic") as edit:
        chat = channel.chat_manager.update_chat_obj(remote(FULL))
        sync(channel, chat)
        join_photo_checks()

    set_title.assert_called_once_with(GROUP, chat.chat_title)
    edit.assert_called_once_with(chat_id=FORUM, message_thread_id=THREAD, name=channel.chat_binding._topic_title(chat))


def test_topic_name_is_not_sent_again_after_a_restart(channel, remote):
    chat = channel.chat_manager.update_chat_obj(remote(FULL))
    link_topic(channel, chat)

    with patch.object(channel.bot_manager, "edit_forum_topic") as edit:
        sync(channel, chat)
        channel.chat_binding._synced_titles.clear()  # all a restart leaves is the database
        channel.chat_manager.delete_chat_object(chat.module_id, chat.uid)
        sync(channel, channel.chat_manager.update_chat_obj(remote(FULL)))
        edit.assert_called_once()
        sync(channel, channel.chat_manager.update_chat_obj(remote("新群名")))

    assert edit.call_count == 2


def test_cut_short_or_blank_name_never_replaces_a_full_one(channel, remote, qq_cut_names):
    manager = channel.chat_manager

    def restart_and_see(name):
        manager.delete_chat_object(remote(name).module_id, remote(name).uid)  # leaves what the database knows
        return manager.update_chat_obj(remote(name))

    manager.update_chat_obj(remote(CUT)).update_to_db()
    chat = restart_and_see(CUT)
    link_group(channel, chat)
    link_topic(channel, chat)
    full_title = SimpleNamespace(title=chat.chat_title.replace(CUT, FULL), is_forum=False)

    with patch.object(channel.bot_manager, "get_chat_info", return_value=full_title), \
            patch.object(channel.bot_manager, "set_chat_title") as set_title, \
            patch.object(channel.bot_manager, "edit_forum_topic") as edit, \
            patch.object(channel.bot_manager, "send_photo") as send:
        sync(channel, chat)  # the topic may already show the full name, as the group does
        edit.assert_not_called()
        sync(channel, manager.update_chat_obj(remote(FULL)))
        for reported in (CUT, ""):
            for chat in (manager.update_chat_obj(remote(reported)), restart_and_see(reported)):
                sync(channel, chat)
                assert chat.name == FULL
        join_photo_checks()

    assert channel.db.get_slave_chat_info(chat.module_id, chat.uid).slave_chat_name == FULL
    set_title.assert_not_called()
    send.assert_not_called()
    edit.assert_called_once()
    assert edit.call_args.kwargs["name"] == channel.chat_binding._topic_title(chat)


def test_hand_titled_group_is_left_alone(channel, slave, remote):
    chat = channel.chat_manager.update_chat_obj(remote(FULL))
    link_group(channel, chat)
    tg_chat = SimpleNamespace(title="319 WAH 远程指挥部 | Telegram分部", is_forum=False)

    with patch.object(channel.bot_manager, "get_chat_info", return_value=tg_chat), \
            patch.object(channel.bot_manager, "set_chat_title") as set_title, \
            patch.object(channel.bot_manager, "set_chat_photo") as set_photo, \
            patch.object(slave, "get_chat_picture") as fetch:
        sync(channel, chat)
        channel.chat_binding.sync_chat_photo(chat)
        join_photo_checks()

    set_title.assert_not_called()
    fetch.assert_not_called()
    set_photo.assert_not_called()


def png(colour, image_format="PNG"):
    out = io.BytesIO()
    Image.new("RGB", (256, 256), colour).save(out, image_format)
    return out.getvalue()


def check_photo(channel, slave, chat, colour, image_format="PNG", with_message=True):
    channel.chat_binding._photo_checked_at.clear()  # all a restart, or a day, leaves to do
    with patch.object(slave, "get_chat_picture", side_effect=lambda _: io.BytesIO(png(colour, image_format))):
        channel.chat_binding.sync_chat_photo(chat, with_message=with_message)
        join_photo_checks()


def test_group_photo_is_set_only_when_the_picture_changes(channel, slave, remote):
    chat = channel.chat_manager.update_chat_obj(remote(FULL))
    link_group(channel, chat)
    tg_chat = SimpleNamespace(title=chat.chat_title, is_forum=False)
    uploads = []

    with patch.object(channel.bot_manager, "get_chat_info", return_value=tg_chat), \
            patch.object(channel.bot_manager, "set_chat_photo",
                         side_effect=lambda chat_id, photo: uploads.append((chat_id, photo.read()))):
        check_photo(channel, slave, chat, "red")  # first sight: the group may show it already
        check_photo(channel, slave, chat, "red", "JPEG")  # the same picture, downloaded again in other bytes
        assert uploads == []
        check_photo(channel, slave, chat, "blue")

    assert uploads == [(GROUP, png("blue"))]


def test_group_rename_runs_update_info_but_keeps_an_unchanged_photo(channel, slave, remote):
    chat = channel.chat_manager.update_chat_obj(remote("旧群名"))
    link_group(channel, chat)
    bot = channel.bot_manager

    with patch.object(bot, "get_chat_info", return_value=SimpleNamespace(title=chat.chat_title, is_forum=False)), \
            patch.object(bot, "set_chat_title") as set_title, \
            patch.object(bot, "set_chat_description") as set_description, \
            patch.object(bot, "set_chat_photo") as set_photo:
        check_photo(channel, slave, chat, "red")
        with patch.object(slave, "get_chat_picture", side_effect=lambda _: io.BytesIO(png("red", "JPEG"))):
            chat = channel.chat_manager.update_chat_obj(remote(FULL))
            sync(channel, chat)
            join_photo_checks()

    set_title.assert_called_once_with(GROUP, chat.chat_title)
    set_description.assert_called_once()
    assert set_description.call_args.args[0] == GROUP
    set_photo.assert_not_called()


@pytest.fixture
def topic_bot(channel, slave, remote):
    """Link a remote chat to a topic and record what the bot posts there."""
    chat = channel.chat_manager.update_chat_obj(remote(FULL))
    link_topic(channel, chat)
    bot = channel.bot_manager
    with patch.object(channel.chat_binding, "PIN_INTERVAL", 0), \
            patch.object(slave, "get_chat", return_value=remote(FULL)), \
            patch.object(bot, "edit_forum_topic") as edit, \
            patch.object(bot, "send_photo", return_value=SimpleNamespace(message_id=7)) as send, \
            patch.object(bot, "send_message", return_value=SimpleNamespace(message_id=8)), \
            patch.object(bot, "pin_chat_message") as pin, \
            patch.object(bot, "unpin_chat_message") as unpin:
        yield chat, SimpleNamespace(edit=edit, send=send, pin=pin, unpin=unpin)


def test_topic_gets_a_pinned_picture_only_when_the_picture_changes(channel, slave, topic_bot):
    chat, bot = topic_bot

    check_photo(channel, slave, chat, "red")  # first sight: the topic may show it already
    check_photo(channel, slave, chat, "red", "JPEG")
    bot.send.assert_not_called()
    check_photo(channel, slave, chat, "blue")

    bot.send.assert_called_once()
    assert bot.send.call_args.kwargs["chat_id"] == FORUM
    assert bot.send.call_args.kwargs["message_thread_id"] == THREAD
    bot.pin.assert_called_once_with(chat_id=FORUM, message_id=7, disable_notification=True)
    bot.edit.assert_not_called()  # the name, and the topic's icon, are left as they are


def test_quiet_topic_gets_its_new_picture_with_the_next_message(channel, slave, topic_bot):
    chat, bot = topic_bot
    check_photo(channel, slave, chat, "red")

    check_photo(channel, slave, chat, "blue", with_message=False)  # the daily sweep
    bot.send.assert_not_called()  # any new message would notify
    with patch.object(slave, "get_chat_picture", side_effect=lambda _: io.BytesIO(png("blue"))):
        channel.chat_binding.new_message_sent(utils.chat_id_to_str(chat=chat))  # well within a day
        join_photo_checks()

    bot.send.assert_called_once()
    bot.pin.assert_called_once()


def test_topic_rename_posts_a_pinned_picture_as_update_info_does(channel, slave, remote, topic_bot):
    chat, bot = topic_bot
    channel.db.set_applied(chat, applied_topic_name=f"{FORUM} {THREAD} {channel.chat_binding._topic_title(chat)}")
    check_photo(channel, slave, chat, "red")

    with patch.object(slave, "get_chat", return_value=remote("新群名")), \
            patch.object(slave, "get_chat_picture", side_effect=lambda _: io.BytesIO(png("red"))):
        sync(channel, channel.chat_manager.update_chat_obj(remote("新群名")))
        join_photo_checks()
    bot.send.assert_not_called()  # a rename seen without a message: the post waits for one
    check_photo(channel, slave, chat, "red", "JPEG")  # the next message, the same picture
    check_photo(channel, slave, chat, "red")

    bot.edit.assert_called_once()
    assert "icon_custom_emoji_id" not in bot.edit.call_args.kwargs
    assert bot.edit.call_args.kwargs["name"].endswith("新群名")
    bot.send.assert_called_once()
    assert bot.send.call_args.kwargs["message_thread_id"] == THREAD
    bot.pin.assert_called_once_with(chat_id=FORUM, message_id=7, disable_notification=True)


def post_picture(channel, slave, bot, message_id):
    bot.send.return_value = SimpleNamespace(message_id=message_id)
    with patch.object(slave, "get_chat_picture", side_effect=lambda _: io.BytesIO(png("red"))):
        return channel.chat_binding._update_forum_group_info(FORUM, THREAD)[0]


def test_new_picture_unpins_the_previous_one_once_it_is_pinned(channel, slave, topic_bot):
    _, bot = topic_bot

    assert post_picture(channel, slave, bot, 7)
    bot.unpin.assert_not_called()  # nothing is known about older pins
    bot.pin.side_effect = BadRequest("Not enough rights to manage pinned messages in the chat")
    assert not post_picture(channel, slave, bot, 8)
    bot.unpin.assert_not_called()
    bot.pin.side_effect = None
    assert post_picture(channel, slave, bot, 9)

    bot.unpin.assert_called_once_with(FORUM, 7)


def test_pin_in_another_topic_is_left_alone(channel, slave, topic_bot):
    chat, bot = topic_bot
    channel.db.set_applied(chat, applied_topic_pin=f"{FORUM} {THREAD + 1} 5")

    assert post_picture(channel, slave, bot, 7)

    bot.unpin.assert_not_called()


def test_picture_stays_posted_when_the_previous_one_cannot_be_unpinned(channel, slave, topic_bot):
    _, bot = topic_bot
    bot.unpin.side_effect = BadRequest("Message to unpin not found")

    assert all(post_picture(channel, slave, bot, message_id) for message_id in (7, 8, 9))

    assert [call.args for call in bot.unpin.call_args_list] == [(FORUM, 7), (FORUM, 8)]


async def test_only_the_pin_line_of_the_main_bot_is_deleted(channel, bot_admin):
    bot = channel.bot_manager

    def pin_line(message_id, user_id):
        chat = {"id": FORUM, "type": "supergroup", "is_forum": True}
        return Update.de_json({"update_id": message_id, "message": {
            "message_id": message_id, "date": 1, "chat": chat, "message_thread_id": THREAD, "is_topic_message": True,
            "from": {"id": user_id, "first_name": "x", "is_bot": user_id != bot_admin},
            "pinned_message": {"message_id": 7, "date": 1, "chat": chat}}}, bot.application.bot)

    with patch.object(bot, "_enqueue_requests") as enqueue, patch.object(bot.application, "_initialized", True):
        for message_id, user_id in ((11, bot_admin), (12, bot.me.id + 1), (13, bot.me.id)):
            await bot.application.process_update(pin_line(message_id, user_id))

    enqueue.assert_called_once()
    (request,), = enqueue.call_args.args
    assert (request.operation, request.args) == ("delete_message", (FORUM, 13))


def test_caption_is_cut_as_telegram_counts_it(channel):
    caption = channel.chat_binding._cut_caption("😀" * 600)

    assert len(caption.encode("utf-16-le")) // 2 <= channel.chat_binding.MAX_LEN_CAPTION
    assert caption.endswith("😀…")


def test_update_info_in_a_topic_is_not_repeated_by_the_check(channel, slave, topic_bot):
    chat, bot = topic_bot
    channel.db.set_applied(chat, applied_topic_photo=f"{FORUM} {THREAD} {bytes(64).hex()}")  # an earlier, black picture

    with patch.object(slave, "get_chat_picture", side_effect=lambda _: io.BytesIO(png("red"))):
        assert channel.chat_binding._update_forum_group_info(FORUM, THREAD)[0]
    check_photo(channel, slave, chat, "red", "JPEG")

    assert bot.edit.call_args.kwargs["icon_custom_emoji_id"] == ""
    bot.send.assert_called_once()
    bot.pin.assert_called_once()


@pytest.mark.parametrize("answer", [None, BadRequest("Topic_not_modified")])
def test_topic_name_set_by_update_info_is_not_sent_again(channel, topic_bot, answer):
    chat, bot = topic_bot
    bot.edit.side_effect = answer

    assert channel.chat_binding._update_forum_group_info(FORUM, THREAD)[0]
    sync(channel, chat)

    bot.edit.assert_called_once()


def test_topic_gets_an_earlier_name_back_after_update_info_changed_it(channel, slave, remote, topic_bot):
    chat, bot = topic_bot
    sync(channel, chat)
    with patch.object(slave, "get_chat", return_value=remote("新群名")):
        assert channel.chat_binding._update_forum_group_info(FORUM, THREAD)[0]
    channel.chat_binding._synced_titles.clear()  # all a restart leaves is the database
    sync(channel, channel.chat_manager.update_chat_obj(remote(FULL)))
    join_photo_checks()

    assert [call.kwargs["name"].split()[-1] for call in bot.edit.call_args_list] == [FULL, "新群名", FULL]


def test_topic_that_already_has_the_new_name_gets_no_picture(channel, remote, topic_bot):
    chat, bot = topic_bot
    sync(channel, chat)
    bot.edit.side_effect = BadRequest("Topic_not_modified")
    sync(channel, channel.chat_manager.update_chat_obj(remote("新群名")))
    join_photo_checks()

    assert bot.edit.call_count == 2
    bot.pin.assert_not_called()


def test_name_refused_for_a_deleted_topic_is_not_remembered(channel, topic_bot):
    chat, bot = topic_bot
    bot.edit.side_effect = BadRequest("Topic_id_invalid")

    assert not channel.chat_binding._update_forum_group_info(FORUM, THREAD)[0]
    sync(channel, chat)

    bot.pin.assert_not_called()
    assert channel.db.get_slave_chat_info(chat.module_id, chat.uid).applied_topic_name is None


def test_long_name_is_cut_the_same_wherever_a_topic_is_named(channel, slave, remote):
    chat = channel.chat_manager.update_chat_obj(remote("长" * 300))
    slave_uid = utils.chat_id_to_str(chat=chat)

    with patch.object(channel.bot_manager, "create_forum_topic",
                      return_value=SimpleNamespace(message_thread_id=THREAD)) as create, \
            patch.object(channel.bot_manager, "edit_forum_topic") as edit, \
            patch.object(slave, "get_chat", return_value=remote("长" * 300)), \
            patch.object(channel.chat_binding, "_get_chat_info_and_picture", return_value=(None, None, None)):
        channel.chat_binding.create_topic(slave_uid, FORUM)
        sync(channel, chat)
        assert channel.chat_binding._update_single_topic_info(FORUM, THREAD, slave_uid)

    names = [call.kwargs["name"] for call in create.call_args_list + edit.call_args_list]
    assert len(names) == 3
    assert len(set(names)) == 1
    assert len(names[0]) == 128


def test_update_info_in_a_group_is_not_repeated_by_the_check(channel, slave, remote):
    chat = channel.chat_manager.update_chat_obj(remote(FULL))
    link_group(channel, chat)
    channel.db.set_applied(chat, applied_group_photo=f"{GROUP} {bytes(64).hex()}")
    bot = channel.bot_manager

    with patch.object(bot, "get_chat_info", return_value=SimpleNamespace(title=chat.chat_title, is_forum=False)), \
            patch.object(slave, "get_chat", return_value=remote(FULL)), \
            patch.object(slave, "get_chat_picture", side_effect=lambda _: io.BytesIO(png("red"))), \
            patch.object(bot, "set_chat_title"), patch.object(bot, "set_chat_description"), \
            patch.object(bot, "set_chat_photo") as set_photo, \
            patch("efb_telegram_master.chat_binding.sync_reply_text") as reply:
        channel.chat_binding.update_group_info(UPDATE_INFO, None)
        check_photo(channel, slave, chat, "red", "JPEG")

    reply.assert_called_once()
    set_photo.assert_called_once()


def test_update_info_cuts_a_long_group_title_at_the_limit_of_telegram(channel, slave, remote):
    link_group(channel, channel.chat_manager.update_chat_obj(remote("长" * 300)))

    with patch.object(slave, "get_chat", return_value=remote("长" * 300)), \
            patch.object(slave, "get_chat_picture", return_value=None), \
            patch.object(channel.bot_manager, "set_chat_description"), \
            patch.object(channel.bot_manager, "reply_error"), \
            patch.object(channel.bot_manager, "set_chat_title") as set_title:
        channel.chat_binding.update_group_info(UPDATE_INFO, None)

    set_title.assert_called_once()
    assert len(set_title.call_args.args[1]) == 128


def test_update_info_for_a_chat_that_is_gone_says_so(channel, slave, remote):
    link_group(channel, channel.chat_manager.update_chat_obj(remote(FULL)))

    with patch.object(slave, "get_chat", side_effect=EFBChatNotFound()), \
            patch.object(channel.bot_manager, "reply_error") as reply:
        channel.chat_binding.update_group_info(UPDATE_INFO, None)

    reply.assert_called_once()
    assert "is not found in the slave channel" in reply.call_args.args[1]


def test_sweep_reaches_a_quiet_linked_chat(channel, slave, remote):
    chat = channel.chat_manager.update_chat_obj(remote("旧群名"))
    link_group(channel, chat)
    tg_chat = SimpleNamespace(title=chat.chat_title, is_forum=False)

    with patch.object(channel.bot_manager, "get_chat_info", return_value=tg_chat), \
            patch.object(channel.bot_manager, "set_chat_title") as set_title, \
            patch.object(channel.bot_manager, "set_chat_description"), \
            patch.object(channel.bot_manager, "set_chat_photo") as set_photo, \
            patch.object(slave, "get_chats", return_value=[remote(FULL)]), \
            patch.object(slave, "get_chat_picture", return_value=io.BytesIO(png("red"))):
        channel.chat_binding.sweep_chats()
        join_photo_checks()

    set_title.assert_called_once()
    assert set_title.call_args.args[1].endswith(FULL)
    set_photo.assert_not_called()  # first sight only records the picture
    assert channel.db.get_slave_chat_info(chat.module_id, chat.uid).applied_group_photo.startswith(f"{GROUP} ")


def test_sweep_checks_one_picture_at_a_time(channel, slave, remote):
    other = GroupChat(channel=slave, uid="title_sync_group_2", name="另一个群")
    chats = [remote(FULL), other]
    for number, chat in enumerate(chats):
        channel.db.add_topic_assoc(FORUM, TelegramTopicID(THREAD + number), utils.chat_id_to_str(chat=chat))
    running = []
    most_at_once = 0

    def download(_):
        nonlocal most_at_once
        running.append(None)
        most_at_once = max(most_at_once, len(running))
        threading.Event().wait(0.2)
        running.pop()
        return io.BytesIO(png("red"))

    try:
        with patch.object(channel.bot_manager, "edit_forum_topic"), \
                patch.object(slave, "get_chats", return_value=chats), \
                patch.object(slave, "get_chat_picture", side_effect=download):
            channel.chat_binding.sweep_chats()
            join_photo_checks()
    finally:
        channel.chat_manager.delete_chat_object(slave.channel_id, other.uid)
        channel.db.delete_slave_chat_info(slave.channel_id, other.uid)
        channel.db.remove_topic_assoc(slave_uid=utils.chat_id_to_str(chat=other))

    assert most_at_once == 1


@pytest.fixture
def qq_cut_names(channel, slave):
    """Treat the mock channel as the one whose group names may be cut to 30 bytes."""
    with patch.object(channel.chat_binding, "CUT_NAME_MODULE", slave.channel_id):
        yield


def test_name_that_may_be_cut_is_asked_for_again_before_a_topic_follows_it(channel, slave, remote, qq_cut_names):
    chat = channel.chat_manager.update_chat_obj(remote(CUT))  # 28 bytes
    link_topic(channel, chat)

    with patch.object(slave, "get_chat", return_value=remote(FULL)), \
            patch.object(channel.bot_manager, "edit_forum_topic") as edit:
        sync(channel, chat)

    assert chat.name == FULL
    edit.assert_called_once_with(chat_id=FORUM, message_thread_id=THREAD, name=channel.chat_binding._topic_title(chat))


def test_name_that_is_still_cut_renames_neither_topic_nor_group(channel, slave, remote, qq_cut_names):
    chat = channel.chat_manager.update_chat_obj(remote(CUT))
    link_group(channel, chat)
    link_topic(channel, chat)
    shown = SimpleNamespace(title=chat.chat_title.replace(CUT, FULL), is_forum=False)

    with patch.object(slave, "get_chat", return_value=remote(CUT)) as ask, \
            patch.object(channel.bot_manager, "get_chat_info", return_value=shown), \
            patch.object(channel.bot_manager, "set_chat_title") as set_title, \
            patch.object(channel.bot_manager, "edit_forum_topic") as edit:
        sync(channel, chat)

    ask.assert_called_once()
    set_title.assert_not_called()
    edit.assert_not_called()


def test_cut_like_name_given_back_in_the_same_run_renames_topic_and_group_back(channel, slave, remote, qq_cut_names):
    chat = channel.chat_manager.update_chat_obj(remote(CUT))
    link_group(channel, chat)
    link_topic(channel, chat)
    first_title, first_topic = chat.chat_title, channel.chat_binding._topic_title(chat)
    shown = SimpleNamespace(title=first_title, is_forum=False)
    reported = CUT

    with patch.object(slave, "get_chat", side_effect=lambda uid: remote(reported)), \
            patch.object(channel.bot_manager, "get_chat_info", return_value=shown), \
            patch.object(channel.bot_manager, "set_chat_title", side_effect=lambda _, t: setattr(shown, "title", t)), \
            patch.object(channel.chat_binding, "sync_chat_photo"), \
            patch.object(channel.bot_manager, "edit_forum_topic") as edit:
        for reported in (CUT, "新群名", CUT):
            sync(channel, channel.chat_manager.update_chat_obj(remote(reported)))

    assert shown.title == first_title
    assert edit.call_args.kwargs["name"] == first_topic


def test_new_topic_is_named_with_the_name_asked_for_again(channel, slave, remote, qq_cut_names):
    chat = channel.chat_manager.update_chat_obj(remote(CUT))

    with patch.object(slave, "get_chat", return_value=remote(FULL)), \
            patch.object(channel.bot_manager, "create_forum_topic",
                         return_value=SimpleNamespace(message_thread_id=THREAD)) as create:
        channel.chat_binding.create_topic(utils.chat_id_to_str(chat=chat), FORUM)

    assert create.call_args.kwargs["name"] == channel.chat_binding._topic_title(chat)
    assert chat.name == FULL


def test_only_a_message_that_really_goes_out_brings_a_topic_its_picture(runtime, shown):  # noqa: F811
    chat_binding = runtime.channel.chat_binding = Mock()
    runtime.record_queued_success = MethodType(TelegramBotManager.record_queued_success, runtime)
    slave_messages = processor(runtime)
    edits, edit = [], runtime.transport.edit_message_text

    def edit_message_text(chat_id, message_id, text, **kwargs):
        edits.append(message_id)
        return edit(chat_id, message_id, text, **kwargs)

    runtime.transport.edit_message_text = edit_message_text

    def asked(act, waits=False):  # an edit waits for its result, so it needs the queue's worker
        chat_binding.new_message_sent.reset_mock()
        if waits:
            with queue_worker(runtime):
                act()
        else:
            act()
            drain(runtime)
        return chat_binding.new_message_sent.call_count

    first = message_of("1", "hello")
    origin = utils.chat_id_to_str(chat=first.chat)
    assert asked(lambda: slave_messages.send_message(first)) == 1
    chat_binding.new_message_sent.assert_called_with(origin)
    assert asked(lambda: slave_messages.send_message(message_of("1", "hello"))) == 0  # delivered before
    assert asked(lambda: change(slave_messages, "1", "bye"), waits=True) == 0

    recall = message_of("1", "")  # as WeChat builds it: no edit, and with an author
    assert asked(lambda: slave_messages.send_status(
        MessageRemoval(Mock(spec=Channel), Mock(spec=Channel), recall)), waits=True) == 0
    assert len(shown) == 1 and edits == [1, 1]  # the edit and the recall changed the one message

    runtime.channel.flag.config["text_aggregation"] = True
    assert asked(lambda: slave_messages.send_message(message_of("2", "text"))) == 1
    assert asked(lambda: slave_messages.send_message(message_of("3", "more"))) == 0  # joins the message before it
    assert len(shown) == 2 and edits == [1, 1, 2]
