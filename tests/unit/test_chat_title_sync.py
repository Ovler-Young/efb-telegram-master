import io
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from ehforwarderbot.chat import GroupChat
from PIL import Image

from efb_telegram_master import utils
from efb_telegram_master.utils import TelegramChatID, TelegramTopicID

FULL = "北京化工大学2023迎新交流大群"
CUT = "北京化工大学2023迎新"
FORUM = TelegramChatID(-100500010)
THREAD = TelegramTopicID(61010)
GROUP = TelegramChatID(-100500011)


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
            patch.object(channel.bot_manager, "edit_forum_topic") as edit:
        chat = channel.chat_manager.update_chat_obj(remote(FULL))
        sync(channel, chat)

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


def test_cut_short_or_blank_name_never_replaces_a_full_one(channel, remote):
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
            patch.object(channel.bot_manager, "edit_forum_topic") as edit:
        sync(channel, chat)  # the topic may already show the full name, as the group does
        edit.assert_not_called()
        sync(channel, manager.update_chat_obj(remote(FULL)))
        for reported in (CUT, ""):
            for chat in (manager.update_chat_obj(remote(reported)), restart_and_see(reported)):
                sync(channel, chat)
                assert chat.name == FULL

    assert channel.db.get_slave_chat_info(chat.module_id, chat.uid).slave_chat_name == FULL
    set_title.assert_not_called()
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


def test_group_photo_is_set_only_when_the_picture_changes(channel, slave, remote):
    chat = channel.chat_manager.update_chat_obj(remote(FULL))
    link_group(channel, chat)
    tg_chat = SimpleNamespace(title=chat.chat_title, is_forum=False)
    uploads = []

    def check(colour, image_format="PNG"):
        channel.chat_binding._photo_checked_at.clear()  # all a restart, or a day, leaves to do
        with patch.object(slave, "get_chat_picture", return_value=io.BytesIO(png(colour, image_format))):
            channel.chat_binding.sync_chat_photo(chat)
            join_photo_checks()

    with patch.object(channel.bot_manager, "get_chat_info", return_value=tg_chat), \
            patch.object(channel.bot_manager, "set_chat_photo",
                         side_effect=lambda chat_id, photo: uploads.append((chat_id, photo.read()))):
        check("red")
        check("red", "JPEG")  # the same picture, downloaded again in other bytes
        assert uploads == [(GROUP, png("red"))]
        check("blue")

    assert uploads == [(GROUP, png("red")), (GROUP, png("blue"))]


def test_sweep_reaches_a_quiet_linked_chat(channel, slave, remote):
    chat = channel.chat_manager.update_chat_obj(remote("旧群名"))
    link_group(channel, chat)
    tg_chat = SimpleNamespace(title=chat.chat_title, is_forum=False)

    with patch.object(channel.bot_manager, "get_chat_info", return_value=tg_chat), \
            patch.object(channel.bot_manager, "set_chat_title") as set_title, \
            patch.object(channel.bot_manager, "set_chat_photo") as set_photo, \
            patch.object(slave, "get_chats", return_value=[remote(FULL)]), \
            patch.object(slave, "get_chat_picture", return_value=io.BytesIO(png("red"))):
        channel.chat_binding.sweep_chats()
        join_photo_checks()

    set_title.assert_called_once()
    assert set_title.call_args.args[1].endswith(FULL)
    set_photo.assert_called_once()
