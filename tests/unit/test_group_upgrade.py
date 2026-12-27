"""A Telegram group becomes a supergroup with a new chat ID: its links follow, and a message arrives there once."""
import datetime
import logging
import threading
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from telegram import Chat, Message, Update
from telegram.error import ChatMigrated

from efb_telegram_master import TelegramChannel
from efb_telegram_master.chat_binding import ChatBindingManager
from efb_telegram_master.rate_limiter import SlidingWindowRateLimiter
from efb_telegram_master.utils import chat_id_to_str
from tests.unit.test_live_aggregate_runtime import Transport, runtime  # noqa: F401  (runtime is a fixture)

OLD, NEW = -4001, -1001000004001
OLD_UID, NEW_UID = (chat_id_to_str("tests.master", str(chat)) for chat in (OLD, NEW))
CHATS = ["tests.slave alice", "tests.slave bob"]


class UpgradedGroup(Transport):
    """Telegram, which refuses each call to the old group and names the new one."""

    def send_message(self, chat_id, text, **kwargs):
        self.get_chat(chat_id)
        return super().send_message(chat_id, text, **kwargs)

    def send_chat_action(self, chat_id, action):
        self.get_chat(chat_id)

    def get_chat(self, chat_id):
        if int(chat_id) == OLD:
            raise ChatMigrated(NEW)
        return SimpleNamespace(is_forum=True)

    def create_forum_topic(self, chat_id, name):
        self.get_chat(chat_id)
        self.calls.append(("create_forum_topic", chat_id, name))
        return SimpleNamespace(message_thread_id=len(self.calls))


@pytest.fixture
def manager(runtime):  # noqa: F811
    """The real queue and database, with both chats linked to the old group."""
    channel = runtime.channel
    channel.channel_id, channel.bot_manager, channel.logger = "tests.master", runtime, logging.getLogger(__name__)
    channel.ngettext = lambda one, many, count: one if count == 1 else many
    channel.chat_binding = object.__new__(ChatBindingManager)
    channel.chat_binding.channel, channel.chat_binding.db = channel, channel.db
    runtime._bot = runtime.transport = UpgradedGroup()
    runtime._rate_limiter = SlidingWindowRateLimiter()
    for chat in CHATS:
        channel.db.add_chat_assoc(OLD_UID, chat, multiple_slave=True)
    return runtime


@contextmanager
def queue_running(manager):
    """Run the queue meanwhile, and until it is empty."""
    scheduler, done = manager._outbound_scheduler, threading.Event()

    def work():
        while not done.is_set() or manager._outbound_queue.has_queued_calls():
            scheduler.dispatch_once()
            scheduler.harvest_completed()
            done.wait(0.01)

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    try:
        yield
    finally:
        done.set()
        worker.join(10)
    assert not worker.is_alive() and scheduler.failure is None


def failed_update(manager):
    message = Message(5, datetime.datetime.now().astimezone(), Chat(OLD, "group"), text="hello")
    TelegramChannel.error(manager.channel, Update(1, message=message), SimpleNamespace(error=ChatMigrated(NEW)))


@pytest.mark.parametrize("use_old_group, text", [
    (lambda manager: manager.send_message(OLD, "text"), "text"),
    (lambda manager: manager.send_message(chat_id=OLD, text="text", _send_mode="eventual", _slave_id=CHATS[0]), "text"),
    (lambda manager: manager.get_chat_info(OLD), None),
    (lambda manager: manager.send_chat_action(OLD, "typing"), None),
    (failed_update, "Chat migration detected.\nAll 2 remote chats are now linked to this new group."),
], ids=["blocking send", "queued send", "chat info", "chat action", "failed update"])
def test_all_links_move_once_and_the_message_arrives_once(manager, use_old_group, text):
    db = manager.channel.db
    with queue_running(manager):
        use_old_group(manager)
    assert sorted(db.get_chat_assoc(master_uid=NEW_UID)) == CHATS
    assert [call[1:3] for call in manager.transport.calls] == ([(NEW, text)] if text else [])

    # The new group can have topics by the time something else still names the old one.
    db.add_topic_assoc(NEW, 7, CHATS[1])
    with queue_running(manager):
        use_old_group(manager)
    assert sorted(db.get_chat_assoc(master_uid=NEW_UID)) == CHATS
    assert db.get_chat_assoc(master_uid=OLD_UID) == []
    assert db.get_topic_slaves(NEW) == [(CHATS[1], 7)]


@pytest.mark.parametrize("first, second", [("to", "from"), ("from", "to")])
def test_new_group_with_topics_gets_one_for_each_chat(manager, first, second):
    binding, db = manager.channel.chat_binding, manager.channel.db
    binding.bot, binding._topic_mutex = manager, threading.RLock()
    binding.chat_manager = SimpleNamespace(get_chat=lambda channel, chat, **kwargs: chat)
    binding._ask_full_name = binding._topic_title = lambda chat: chat
    # Telegram tells it in both groups.
    messages = {"to": (Chat(OLD, "group"), {"migrate_to_chat_id": NEW}),
                "from": (Chat(NEW, "supergroup"), {"migrate_from_chat_id": OLD})}
    with queue_running(manager):
        for chat, ids in (messages[first], messages[second]):
            message = Message(5, datetime.datetime.now().astimezone(), chat, **ids)
            binding.chat_migration(Update(1, message=message), None)

    assert [call[1:] for call in manager.transport.calls] == [(NEW, "alice"), (NEW, "bob")]
    assert sorted(db.get_topic_slaves(NEW)) == [(CHATS[0], 1), (CHATS[1], 2)]
