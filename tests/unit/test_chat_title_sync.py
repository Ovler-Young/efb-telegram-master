import io
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from ehforwarderbot.chat import GroupChat
from ehforwarderbot.status import ChatUpdates
from PIL import Image
from telegram.error import BadRequest

from efb_telegram_master import utils
from efb_telegram_master.chat_object_cache import ChatObjectCacheManager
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
        channel.chat_binding._photo_hashes.clear()

    forget()
    yield lambda name: GroupChat(channel=slave, uid=uid, name=name)
    forget()


def sync(channel, chat):
    channel.chat_binding.sync_chat_title(chat)
    channel.chat_binding.title_sync_worker.submit(lambda: None).result(timeout=10)


@pytest.mark.parametrize("reported", [CUT, "", " \u3000"])
@pytest.mark.parametrize("full_update", [False, True])
def test_cut_short_or_blank_name_never_replaces_the_full_one(channel, remote, full_update, reported):
    manager = channel.chat_manager
    manager.update_chat_obj(remote(CUT))

    assert manager.update_chat_obj(remote(FULL), full_update=full_update).name == FULL
    cached = manager.update_chat_obj(remote(reported), full_update=full_update)

    assert cached.name == FULL
    assert channel.db.get_slave_chat_info(cached.module_id, cached.uid).slave_chat_name == FULL
    assert manager.update_chat_obj(remote("新群名"), full_update=full_update).name == "新群名"


@pytest.mark.parametrize("reported", [CUT, ""])
def test_pushed_name_survives_restart_with_a_cut_short_or_blank_name(channel, remote, reported):
    slave_uid = utils.chat_id_to_str(chat=remote(FULL))
    channel.db.add_topic_assoc(FORUM, THREAD, slave_uid)
    with patch.object(channel.bot_manager, "edit_forum_topic"):
        sync(channel, channel.chat_manager.update_chat_obj(remote(FULL)))

    with patch.dict("ehforwarderbot.coordinator.slaves", {}, clear=True):
        restarted = ChatObjectCacheManager(channel)

    assert restarted.update_chat_obj(remote(reported)).name == FULL


@pytest.mark.parametrize("name", ["", " "])
def test_blank_name_is_never_pushed(channel, remote, name):
    manager = channel.chat_manager
    chat = manager.update_chat_obj(remote(FULL))
    channel.db.add_topic_assoc(FORUM, THREAD, utils.chat_id_to_str(chat=chat))
    blank = remote(name)

    with patch.object(channel.bot_manager, "edit_forum_topic") as edit:
        sync(channel, chat)
        sync(channel, manager.update_chat_obj(blank))

    edit.assert_called_once()
    assert channel.db.get_slave_chat_info(chat.module_id, chat.uid).slave_chat_name == FULL


@pytest.mark.parametrize("full_update", [False, True])
def test_empty_alias_clears_the_stored_one(channel, remote, full_update):
    manager = channel.chat_manager

    def report(alias):
        chat = remote(FULL)
        chat.alias = alias
        return chat

    chat = manager.update_chat_obj(report("备注"))
    chat.update_to_db()
    manager.delete_chat_object(chat.module_id, chat.uid)
    assert manager.update_chat_obj(report("")).alias is None  # first sight in a new run

    manager.update_chat_obj(report("备注"))
    cached = manager.update_chat_obj(report(""), full_update=full_update)

    assert cached.display_name == FULL
    assert channel.db.get_slave_chat_info(cached.module_id, cached.uid).slave_chat_alias is None


def test_topic_is_renamed_once_per_name_and_keeps_its_icon(channel, remote):
    chat = channel.chat_manager.update_chat_obj(remote("旧群名"))
    channel.db.add_topic_assoc(FORUM, THREAD, utils.chat_id_to_str(chat=chat))

    with patch.object(channel.bot_manager, "edit_forum_topic",
                      side_effect=BadRequest("Topic_not_modified")) as edit, \
            patch.object(channel.chat_binding.logger, "warning") as warning:
        sync(channel, chat)
        sync(channel, chat)
        first = channel.chat_binding._topic_title(chat)
        sync(channel, channel.chat_manager.update_chat_obj(remote(FULL)))

    assert [call.kwargs for call in edit.call_args_list] == [
        {"chat_id": FORUM, "message_thread_id": THREAD, "name": name}
        for name in (first, channel.chat_binding._topic_title(chat))
    ]
    warning.assert_not_called()


@pytest.mark.parametrize(("stored", "reported", "renamed"), [
    pytest.param(None, ["a" * 27], True, id="catch-up-27-bytes"),
    pytest.param(None, ["a" * 28], False, id="catch-up-28-bytes"),
    pytest.param(CUT, [CUT], False, id="catch-up-stored-name"),
    pytest.param(None, ["a" * 31], False, id="catch-up-31-bytes"),
    pytest.param(None, ["a" * 32], True, id="catch-up-32-bytes"),
    pytest.param("旧群名", [CUT], True, id="renamed-while-stopped"),
    pytest.param(None, ["旧群名", CUT], True, id="renamed-before-first-push"),
])
def test_catch_up_leaves_a_topic_alone_when_the_name_may_be_cut_short(channel, remote, stored, reported, renamed):
    manager = channel.chat_manager
    if stored:  # known from an earlier run
        chat = manager.update_chat_obj(remote(stored))
        chat.update_to_db()
        del manager.cache[manager.get_cache_key(chat)]
    for name in reported:
        chat = manager.update_chat_obj(remote(name))
    channel.db.add_topic_assoc(FORUM, THREAD, utils.chat_id_to_str(chat=chat))

    with patch.object(channel.bot_manager, "edit_forum_topic") as edit:
        sync(channel, chat)

    assert edit.call_count == int(renamed)


def test_rename_seen_after_the_catch_up_reaches_the_topic(channel, remote):
    manager = channel.chat_manager
    chat = manager.update_chat_obj(remote(CUT))
    channel.db.add_topic_assoc(FORUM, THREAD, utils.chat_id_to_str(chat=chat))

    with patch.object(channel.bot_manager, "edit_forum_topic") as edit:
        for name in (CUT, "旧群名", CUT):
            sync(channel, manager.update_chat_obj(remote(name)))

    assert [call.kwargs["name"].split(" ", 1)[1] for call in edit.call_args_list] == ["旧群名", CUT]


@pytest.mark.parametrize(("name", "current", "linked_chats", "renamed"), [
    pytest.param(FULL, "{prefix}旧群名", 1, True, id="title-set-by-etm"),
    pytest.param(CUT, "{prefix}" + FULL, 1, False, id="name-stored-and-reported-cut-short"),
    pytest.param(FULL, "319 WAH 远程指挥部 | Telegram分部", 1, False, id="hand-made-title"),
    pytest.param(FULL, "{prefix}旧群名", 2, False, id="several-linked-chats"),
])
def test_only_a_singly_linked_group_titled_by_etm_is_renamed(channel, remote, name, current, linked_chats, renamed):
    chat = channel.chat_manager.update_chat_obj(remote(name))
    master_uid = utils.chat_id_to_str(channel.channel_id, str(GROUP))
    others = [utils.chat_id_to_str(chat.module_id, f"title_sync_other_{i}") for i in range(linked_chats - 1)]
    for slave_uid in [utils.chat_id_to_str(chat=chat), *others]:
        channel.db.add_chat_assoc(master_uid, slave_uid, multiple_slave=True)
    prefix = f"{chat.channel_emoji}{chat.chat_type_emoji} "
    tg_chat = SimpleNamespace(title=current.format(prefix=prefix), is_forum=False)

    try:
        with patch.object(channel.bot_manager, "get_chat_info", return_value=tg_chat), \
                patch.object(channel.bot_manager, "set_chat_title") as set_title:
            sync(channel, chat)
    finally:
        channel.db.remove_chat_assoc(master_uid=master_uid)

    if renamed:
        set_title.assert_called_once_with(GROUP, prefix + name)
    else:
        set_title.assert_not_called()


def sync_photo(channel, chat, *, a_day_later=False):
    if a_day_later:
        for slave_uid in channel.chat_binding._photo_checked_at:
            channel.chat_binding._photo_checked_at[slave_uid] -= channel.chat_binding.PHOTO_CHECK_INTERVAL
    channel.chat_binding.sync_chat_photo(chat)
    join_photo_checks()


def join_photo_checks():
    for thread in threading.enumerate():
        if thread.name == "ETM photo check":
            thread.join(10)
            assert not thread.is_alive()


def png(colour):
    out = io.BytesIO()
    Image.new("RGB", (256, 256), colour).save(out, "PNG")
    return out.getvalue()


@pytest.fixture
def linked_group(channel, remote):
    """The remote chat, singly linked to a group."""
    chat = channel.chat_manager.update_chat_obj(remote(FULL))
    master_uid = utils.chat_id_to_str(channel.channel_id, str(GROUP))
    channel.db.add_chat_assoc(master_uid, utils.chat_id_to_str(chat=chat))
    yield chat
    channel.db.remove_chat_assoc(master_uid=master_uid)


def test_group_photo_is_set_only_when_a_due_check_finds_a_new_picture(channel, slave, linked_group):
    tg_chat = SimpleNamespace(title=linked_group.chat_title, is_forum=False)
    picture = png("red")
    uploads = []

    with patch.object(channel.bot_manager, "get_chat_info", return_value=tg_chat), \
            patch.object(channel.bot_manager, "set_chat_photo",
                         side_effect=lambda chat_id, photo: uploads.append((chat_id, photo.read()))), \
            patch.object(slave, "get_chat_picture", side_effect=lambda _: io.BytesIO(picture)) as fetch:
        sync_photo(channel, linked_group)
        sync_photo(channel, linked_group)  # within the interval
        assert fetch.call_count == 1
        sync_photo(channel, linked_group, a_day_later=True)  # same picture
        assert fetch.call_count == 2
        assert uploads == [(GROUP, png("red"))]
        picture = png("blue")
        sync_photo(channel, linked_group, a_day_later=True)

    assert uploads == [(GROUP, png("red")), (GROUP, png("blue"))]


def test_photo_of_a_hand_titled_group_is_left_alone(channel, slave, linked_group):
    tg_chat = SimpleNamespace(title="319 WAH 远程指挥部 | Telegram分部", is_forum=False)

    with patch.object(channel.bot_manager, "get_chat_info", return_value=tg_chat), \
            patch.object(channel.bot_manager, "set_chat_photo") as set_photo, \
            patch.object(slave, "get_chat_picture") as fetch:
        sync_photo(channel, linked_group)

    fetch.assert_not_called()
    set_photo.assert_not_called()


def test_failed_picture_download_is_logged(channel, slave, linked_group):
    tg_chat = SimpleNamespace(title=linked_group.chat_title, is_forum=False)

    with patch.object(channel.bot_manager, "get_chat_info", return_value=tg_chat), \
            patch.object(channel.bot_manager, "set_chat_photo") as set_photo, \
            patch.object(slave, "get_chat_picture", side_effect=OSError("download failed")), \
            patch.object(channel.chat_binding.logger, "warning") as warning:
        sync_photo(channel, linked_group)

    set_photo.assert_not_called()
    assert "download failed" in str(warning.call_args)


def test_title_push_does_not_wait_behind_a_stalled_picture_download(channel, slave, linked_group):
    tg_chat = SimpleNamespace(title=linked_group.chat_title.replace(FULL, "旧群名"), is_forum=False)
    downloading, release = threading.Event(), threading.Event()
    daemon = []

    def stalled(_):
        daemon.append(threading.current_thread().daemon)
        downloading.set()
        release.wait(30)

    with patch.object(channel.bot_manager, "get_chat_info", return_value=tg_chat), \
            patch.object(channel.bot_manager, "set_chat_title") as set_title, \
            patch.object(slave, "get_chat_picture", side_effect=stalled):
        try:
            channel.chat_binding.sync_chat_photo(linked_group)
            assert downloading.wait(10)
            sync(channel, linked_group)
            set_title.assert_called_once_with(GROUP, linked_group.chat_title)
        finally:
            release.set()
            join_photo_checks()

    assert daemon == [True]


def sweep(channel):
    channel.chat_binding.sweep_chats()
    join_photo_checks()


@pytest.mark.parametrize(("listed", "pushed"), [
    pytest.param("新群名", ["新群名"], id="renamed"),
    pytest.param(CUT, [], id="cut-short"),
    pytest.param("", [], id="empty"),
])
def test_sweep_pushes_the_listed_name_of_a_quiet_linked_chat(channel, slave, remote, listed, pushed):
    chat = channel.chat_manager.update_chat_obj(remote(FULL))
    channel.db.add_topic_assoc(FORUM, THREAD, utils.chat_id_to_str(chat=chat))

    with patch.object(channel.bot_manager, "edit_forum_topic") as edit:
        sync(channel, chat)
        edit.reset_mock()
        with patch.object(slave, "get_chats", return_value=[remote(listed)]):
            sweep(channel)

    assert [call.kwargs["name"].split(" ", 1)[1] for call in edit.call_args_list] == pushed


def test_sweep_checks_the_photo_of_a_quiet_singly_linked_group(channel, slave, linked_group):
    tg_chat = SimpleNamespace(title=linked_group.chat_title, is_forum=False)

    with patch.object(channel.bot_manager, "get_chat_info", return_value=tg_chat), \
            patch.object(channel.bot_manager, "set_chat_title"), \
            patch.object(channel.bot_manager, "set_chat_photo") as set_photo, \
            patch.object(slave, "get_chats", return_value=[linked_group]), \
            patch.object(slave, "get_chat_picture", return_value=io.BytesIO(png("red"))):
        sweep(channel)

    set_photo.assert_called_once()


def test_sweeps_go_on_after_one_fails(channel, slave):
    binding = channel.chat_binding
    listed_twice = threading.Event()
    calls = []

    def broken():
        calls.append(None)
        if len(calls) == 2:
            listed_twice.set()
        raise OSError("not connected")

    with patch.object(slave, "get_chats", side_effect=broken), \
            patch.object(binding, "SWEEP_START_DELAY", 0), patch.object(binding, "SWEEP_INTERVAL", 0.01):
        binding.start_chat_sweep()
        try:
            assert listed_twice.wait(10)
        finally:
            binding.chat_sweep_stopped.set()
            for thread in threading.enumerate():
                if thread.name == "ETM chat sweep":
                    thread.join(10)
                    assert not thread.is_alive()
            binding.chat_sweep_stopped.clear()


def test_messages_and_chat_updates_sync_the_title(channel, slave):
    chat = slave.chat_with_alias
    status = ChatUpdates(channel=slave, modified_chats=[chat.uid])
    message = SimpleNamespace(uid="title-sync", chat=chat, author=chat.other, vendor_specific={})

    with patch.object(channel.chat_binding, "sync_chat_title") as sync_title, \
            patch.object(channel.chat_binding, "sync_chat_photo") as sync_photo_mock, \
            patch.object(channel.slave_messages, "generate_message_template", return_value=""):
        channel.slave_messages.get_slave_msg_dest(message)
        channel.slave_messages.send_status(status)

    assert [call.args[0].uid for call in sync_title.call_args_list] == [chat.uid, chat.uid]
    assert [call.args[0].uid for call in sync_photo_mock.call_args_list] == [chat.uid]
