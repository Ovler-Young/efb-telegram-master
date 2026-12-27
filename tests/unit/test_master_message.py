import asyncio
import datetime
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from ehforwarderbot import MsgType, coordinator
from ehforwarderbot.exceptions import EFBMessageError
from telegram import Animation, Chat, Message, PhotoSize, Sticker, Update, User
from telegram.error import RetryAfter
from telegram.ext import Application, TypeHandler
from telegram.request import BaseRequest

from efb_telegram_master import TelegramChannel
from efb_telegram_master.bot_manager import AsyncTelegramRuntime
from efb_telegram_master.live_aggregate import LiveTextAggregation
from efb_telegram_master.master_message import MasterMessageProcessor
from efb_telegram_master.message import ETMMsg
from efb_telegram_master.msg_type import TGMsgType
from efb_telegram_master.outbound import (
    OutboundQueueScheduler,
    QueueRequest,
    WorkerSlots,
)
from efb_telegram_master.utils import chat_id_to_str
from tests.unit.test_live_aggregate_members import handler  # noqa: F401
from tests.unit.test_live_aggregate_runtime import complete, runtime  # noqa: F401


def sticker(is_animated=False, is_video=False):
    return {"sticker": Sticker("id", "unique", 512, 512, is_animated, is_video, Sticker.REGULAR)}


@pytest.mark.parametrize("attachment, slave_type, vendor_specific", [
    (sticker(is_animated=True), MsgType.Animation, {"blueset.telegram.sticker": True}),
    (sticker(is_video=True), MsgType.Animation, {"blueset.telegram.sticker": True}),
    (sticker(), MsgType.Sticker, {}),
    ({"animation": Animation("id", "unique", 1, 1, 1)}, MsgType.Animation, {}),
    ({"photo": [PhotoSize("id", "unique", 1, 1)]}, MsgType.Image, {}),
])
def test_only_moving_stickers_are_marked(handler, monkeypatch, attachment, slave_type, vendor_specific):  # noqa: F811
    monkeypatch.setitem(handler.TYPE_DICT, TGMsgType.AnimatedSticker, MsgType.Animation)
    monkeypatch.setattr(ETMMsg, "_load_file", lambda self: None)
    coordinator.slaves["tests.source"].supported_message_types = set(MsgType)
    message = Message(500, datetime.datetime.now().astimezone(), Chat(-100, "supergroup"), **attachment)
    handler.process_telegram_message(Update(1, message=message), None, chat_id_to_str("tests.source", "group"))
    sent, = handler.sent
    assert (sent.type, sent.vendor_specific) == (slave_type, vendor_specific)


@pytest.mark.parametrize("answer", [EFBMessageError("refused"), None], ids=["refused", "no ID given"])
def test_message_that_was_not_delivered_is_neither_edited_nor_removed(handler, monkeypatch, answer):  # noqa: F811
    slave, status = Mock(side_effect=[answer, EFBMessageError("no such message")]), Mock(side_effect=EFBMessageError)
    monkeypatch.setattr(coordinator, "send_message", slave)
    monkeypatch.setattr(coordinator, "send_status", status)

    def message(number, text, **kwargs):
        return Message(number, datetime.datetime.now().astimezone(), Chat(-100, "supergroup"),
                       from_user=User(1, "Admin", False), text=text, **kwargs)

    handler.msg(Update(1, message=message(500, "hello")), None)
    handler.msg(Update(2, edited_message=message(500, "hello again")), None)
    handler.delete_message(Update(3, message=message(501, "/rm", reply_to_message=message(500, "hello"))), None)

    slave.assert_called_once()
    status.assert_not_called()
    assert [notice.text for notice in handler.notices[-2:]] == [
        "Error: This message cannot be edited, and thus is not sent. (ME01)",
        "This message is not found in ETM database. You cannot remove it from its remote chat."]


class Telegram(BaseRequest):
    """Has three messages for the bot, and nothing after them."""

    read_timeout = 5
    updates = [{"update_id": number, "message": {
        "message_id": number, "date": 0, "chat": {"id": -100, "type": "supergroup"}, "text": text}}
        for number, text in enumerate(("one", "two", "three"), start=1)]

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **timeouts):
        result = {"id": 9, "is_bot": True, "first_name": "Bot", "username": "bot"}
        if url.endswith("/getUpdates"):
            offset = request_data.parameters.get("offset", 0)
            result = [update for update in self.updates if update["update_id"] >= offset]
            await asyncio.sleep(0.01)
        return 200, json.dumps({"ok": True, "result": result}).encode()


@pytest.fixture
def polling(handler):  # noqa: F811
    """A channel that polls. Telegram and the slave are stand-ins; the workers, the send queue and the stop are not."""
    manager, parts = handler.bot, handler.channel
    del manager.send_message, manager.reply_error
    manager._stopping, manager._send_worker_stop = threading.Event(), threading.Event()
    manager._shutdown_complete_event = threading.Event()
    manager.started = threading.Event()
    manager._send_executor = manager._outbound_scheduler.executor
    manager._outbound_finalization_lock, manager._outbound_resources_finalized = threading.Lock(), False
    manager._runtime = AsyncTelegramRuntime(manager.logger)
    manager.application = manager.dispatcher = (
        Application.builder().token("1:token").request(Telegram()).get_updates_request(Telegram())
        .post_init(manager._post_init).post_shutdown(manager._post_shutdown).build())
    parts.bot_manager, parts.chat_dest_cache, parts.chat_manager = manager, handler.chat_dest_cache, handler.chat_manager

    channel = TelegramChannel.__new__(TelegramChannel)
    vars(channel).update({name: Mock() for name in (
        "logger", "rpc_utilities", "custom_emoji_creator", "qq_stickers", "shop_sticker_packs", "chat_binding",
        "slave_messages", "db")}, bot_manager=manager, master_messages=MasterMessageProcessor(parts))
    channel.poll = threading.Thread(target=manager.polling).start
    yield channel
    channel.stop_polling()


def test_stop_hands_waiting_messages_on_while_replies_still_go_out(polling, monkeypatch):
    manager, reached, first = polling.bot_manager, [], threading.Event()

    def wait_for_the_stop():
        while manager.application.updater.running:
            time.sleep(0.01)
        time.sleep(0.1)

    def slave(message):
        reached.append(message.text)
        first.set()
        wait_for_the_stop()
        assert not polling._is_stopping(), "a message from a slave would be dropped"
        if message.text == "two":
            raise EFBMessageError("refused")

    # The last message is fetched, but not in the queue of the worker yet when the stop comes.
    manager.application.add_handler(TypeHandler(Update, manager.as_async_callback(
        lambda update, context: update.update_id == 3 and wait_for_the_stop())), group=-1)
    monkeypatch.setattr(coordinator, "send_message", slave)

    polling.poll()
    assert first.wait(10)
    polling.stop_polling()

    assert reached == ["one", "two", "three"]
    (operation, chat, text, _), = manager.transport.calls
    assert (operation, chat) == ("send_message", -100) and "refused" in text
    assert polling._is_stopping()


def test_stop_lets_a_large_file_finish_while_messages_still_go_out(polling, monkeypatch, make_queue, tmp_path):
    manager, uploading, uploaded = polling.bot_manager, threading.Event(), threading.Event()
    scheduler = manager._outbound_scheduler
    manager._send_executor = scheduler.executor = ThreadPoolExecutor(2)
    scheduler.slots = WorkerSlots(2)
    monkeypatch.setattr(manager, "SHUTDOWN_DRAIN_TIMEOUT", 0.1)

    def send_document(chat_id, document):
        uploading.set()
        assert uploaded.wait(10)
        return Message(1, datetime.datetime.now().astimezone(), Chat(chat_id, "supergroup"))

    def enqueue(operation, chat, content):
        manager._outbound_queue.enqueue_many(
            [QueueRequest(operation, (chat, content), {})], lambda name: getattr(manager.transport, name))
        scheduler.wake_event.set()

    monkeypatch.setattr(manager.transport, "send_document", send_document, raising=False)
    enqueue("send_document", -1, b"large file")
    polling.poll()
    assert uploading.wait(10)
    stop = threading.Thread(target=polling.stop_polling)
    stop.start()
    while not scheduler.finishing:
        time.sleep(0.01)
    enqueue("send_document", -2, b"another large file")
    enqueue("send_message", -3, "text")
    stop.join(0.5)  # longer than the drain at the end of the stop
    assert not polling._is_stopping(), "a message from a slave would be dropped"
    assert [call[:3] for call in manager.transport.calls] == [("send_message", -3, "text")]
    uploaded.set()
    stop.join(10)

    assert polling._is_stopping()
    assert make_queue(tmp_path).connection.execute(
        "SELECT telegram_chat_id, delivery_hold FROM outbound_queue").fetchall() == [(-2, None)]


@pytest.mark.parametrize("flood_wait", [False, True], ids=["answers go out", "answers wait for the next start"])
def test_stop_does_not_wait_for_a_slave_that_hangs(polling, monkeypatch, caplog, make_queue, tmp_path, flood_wait):
    manager, reached, first, release = polling.bot_manager, [], threading.Event(), threading.Event()

    def slave(message):
        reached.append(message.text)
        first.set()
        release.wait(30)

    monkeypatch.setattr(coordinator, "send_message", slave)
    monkeypatch.setattr(MasterMessageProcessor, "STOP_TIMEOUT", 0.2)
    # A topic that has no remote chat, with a new message and an edit of one that was sent before.
    parts = polling.master_messages.channel
    parts.chat_binding._topic_mutex = threading.RLock()
    parts.db.add_topic_assoc(-100, 50, chat_id_to_str("tests.source", "group"))
    unlinked = {"date": 0, "chat": {"id": -100, "type": "supergroup", "is_forum": True}, "message_thread_id": 60}
    monkeypatch.setattr(Telegram, "updates", [
        *Telegram.updates, {"update_id": 4, "message": {**unlinked, "message_id": 4, "text": "for nobody"}},
        {"update_id": 5, "edited_message": {**unlinked, "message_id": 5, "edit_date": 1, "text": "changed"}}])
    if flood_wait:
        manager.transport.error = RetryAfter(600)
        monkeypatch.setattr(manager, "SHUTDOWN_DRAIN_TIMEOUT", 0.1)
    second_signal = iter([polling.stop_polling])
    monkeypatch.setattr(manager, "finish_sends", lambda: next(second_signal, lambda: None)())

    polling.poll()
    assert first.wait(10)
    started = time.monotonic()
    polling.stop_polling()
    assert time.monotonic() - started < 10

    warning, = (record.getMessage() for record in caplog.records if "waits no longer" in record.msg)
    assert warning.endswith(": -100.1, -100.2, -100.3, -100.5")
    if flood_wait:
        manager.transport.error = None
        manager.transport.calls.clear()
        manager._outbound_queue = make_queue(tmp_path)
        manager.live_aggregation = LiveTextAggregation(manager)
        with ThreadPoolExecutor(1) as executor:
            manager._outbound_scheduler = OutboundQueueScheduler(manager._outbound_queue, manager, executor, 1)
            while manager._outbound_queue.has_queued_calls():
                complete(manager)
    unknown = ("This message or its edit may not have been sent.\n\n"
               "ETM stopped before this was done. Please check the remote chat before you send it again.")
    unsent = "Message is not sent.\n\nETM stopped before it came to this message. Please send it again."
    assert [(chat, text, kwargs["reply_to_message_id"]) for _, chat, text, kwargs in manager.transport.calls] == [
        (-100, unknown, 1), (-100, unsent, 2), (-100, unsent, 3), (-100, unknown, 5)]
    worker = polling.master_messages.message_worker_thread
    assert worker.daemon  # So the process can end too.
    release.set()
    worker.join(10)
    assert not worker.is_alive() and reached == ["one"]
