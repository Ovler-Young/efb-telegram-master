import copy
import os
import pickle
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch, Mock
import datetime
from pathlib import Path

import pytest
from PIL import Image
from telegram.constants import FileSizeLimit
from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut
from telegram import Animation, Document, InputMediaAnimation, InputMediaDocument, Message, Chat, MessageEntity, PhotoSize, Sticker
from ehforwarderbot import MsgType, Channel
from ehforwarderbot.chat import ChatMember, GroupChat, PrivateChat, SystemChat
from ehforwarderbot.status import MessageRemoval
from ehforwarderbot.message import LinkAttribute, MessageCommand, MessageCommands

from efb_telegram_master.aggregate import MemberStatus, make_aggregate, make_source_member, member_message, utf16_length
from efb_telegram_master.bot_manager import SendReceipt, TelegramBotManager
from efb_telegram_master.custom_emoji import AuthorEmojiHeader, UserEmoji
from efb_telegram_master.db import MsgLog
from efb_telegram_master.live_aggregate import LiveTextAggregation
from efb_telegram_master.msg_type import TGMsgType
from efb_telegram_master.outbound import (
    MissingQueuedExternalMediaError, OutboundQueueScheduler, QueueRequest, RequiredSenderUnavailableError,
)
from efb_telegram_master.qq_sticker import VENDOR_KEY
from efb_telegram_master.queued_log import decode_aggregation
from efb_telegram_master.slave_message import PictureFillError, SlaveMessageProcessor
from efb_telegram_master.utils import chat_id_to_str
from tests.unit.test_live_aggregate import source, SourceCache
from tests.unit.test_live_aggregate_runtime import runtime, append, complete
from tests.unit.test_delivery_uncertainty import tried_once
from tests.unit.test_sender_selection import Limiter


def restart(manager, make_queue):
    queue_path = manager._outbound_queue.path.parent
    executor = manager._outbound_scheduler.executor
    manager._outbound_queue.close()
    manager._outbound_queue = make_queue(queue_path)
    manager._outbound_scheduler = OutboundQueueScheduler(manager._outbound_queue, manager, executor, 1)
    manager.live_aggregation = LiveTextAggregation(manager)


def processor(manager):
    manager.channel.bot_manager = manager
    manager.channel._ = lambda text: text
    manager.channel.chat_dest_cache = None
    manager.channel.chat_manager = SourceCache()
    manager.channel.chat_manager.update_chat_obj = lambda chat: chat
    result = SlaveMessageProcessor(manager.channel)
    result.get_slave_msg_dest = lambda msg: ("Alice:", (-100, None))
    result.is_silent = lambda msg: False
    manager.send_chat_action = lambda *a, **kw: None
    manager._cleanup_tls = threading.local()
    return result


def remove(handler, uid, *, names_author=False):
    message = source(uid)
    if not names_author:
        message.author = None
    handler.send_status(MessageRemoval(Mock(spec=Channel), Mock(spec=Channel), message))


def edit(processor, uid, text):
    message = source(uid, text)
    message.chat.members.append(message.author)
    message.edit = True
    processor.send_message(message)


def test_pending_and_inflight_source_edit_removal_recover(runtime, make_queue):
    manager = runtime
    handler = processor(manager)
    key, first = append(manager, "one", 1)
    append(manager, "two", 1.1, "second")
    edit(handler, "one", "pending edited")
    remove(handler, "two")
    scheduler = manager._outbound_scheduler
    scheduler.dispatch_once()
    next(iter(scheduler.in_flight.values())).future.result(timeout=2)
    edit(handler, "one", "edited during first send")
    scheduler.harvest_completed()
    restart(manager, make_queue=make_queue)
    complete(manager)
    row = MsgLog.get()
    assert len(row.aggregate["children"]) == 1
    assert row.text == "Alice: 08:00:01\nedited during first send"
    assert row.aggregate["children"][0]["received_time"] == first["received_time"]
    assert row.aggregate["children"][0]["source_time"] == first["source_time"]
    assert row.aggregate["children"][0]["source_revision"] == 3
    remove(handler, "one")
    complete(manager)
    removed = MsgLog.get().aggregate["children"][0]
    assert removed["status"] == "removed"
    assert MsgLog.get().text == "Alice: 08:00:01\nedited during first send"
    assert manager.transport.calls[-1][2] == "Alice: <code>08:00:01</code>\n<s>edited during first send</s>"
    assert member_message(removed).text == "edited during first send"
    append(manager, "empty", 10)
    assert manager.live_aggregation.remove_source_member(key, (key[0], "empty"))
    scheduler = manager._outbound_scheduler
    scheduler.dispatch_once()
    assert not scheduler.in_flight
    assert len(manager.transport.calls) == 3


def test_independent_boundary_survives_restart(runtime, make_queue):
    manager = runtime
    key, _ = append(manager, "one", 1)
    with manager.live_aggregation.independent(key):
        manager._enqueue_requests([QueueRequest("send_message", (), {"chat_id": -100, "text": "media"})])
    restart(manager, make_queue=make_queue)
    append(manager, "three", 1.2)
    complete(manager)
    complete(manager)
    complete(manager)
    assert [call[2] for call in manager.transport.calls] == ["Alice: <code>08:00:01</code>\nbody", "media", "Alice: <code>08:00:01</code>\nbody"]
    assert [row.aggregate["children"][0]["source_id"] for row in MsgLog.select().order_by(MsgLog.master_msg_id)] == ["one", "three"]


@pytest.mark.parametrize("photo", [False, True])
def test_legacy_source_removal_edits_original_text_or_caption(runtime, photo):
    manager = runtime
    handler = processor(manager)
    original = source("legacy", "saved <body> & caption")
    content = dict(text="Alice:\n" + original.text)
    if photo:
        original.type, original.type_telegram = MsgType.Image, TGMsgType.Photo
        original.file_id, original.file_unique_id = "photo-file", "photo-unique"
        content = dict(caption="Alice:\n" + original.text,
                       photo=[PhotoSize("photo-file", "photo-unique", 100, 100)])
    receipt = Message(88, datetime.datetime.now(datetime.timezone.utc), Chat(-100, "supergroup"), **content)
    manager.transport.messages[88] = receipt
    manager.channel.db.add_or_update_message_log(original, receipt)
    manager.edit_message_text = manager.transport.edit_message_text
    manager.edit_message_caption = manager.transport.edit_message_caption
    remove(handler, "legacy")
    retained = manager.transport.messages[88]
    assert (retained.caption if photo else retained.text) == "Alice:\n" + original.text
    assert manager.transport.calls[-1][2] == "Alice:\nsaved <body> & caption"
    entities = retained.caption_entities if photo else retained.entities
    assert entities == (MessageEntity(MessageEntity.STRIKETHROUGH, 0, utf16_length("Alice:\n" + original.text)),)
    assert MsgLog.get().text == original.text
    if photo:
        assert retained.photo == receipt.photo


def test_persisted_photo_removal_edits_caption_and_preserves_alternate_route(runtime, make_queue):
    manager = runtime
    original = source("photo", "saved <caption>")
    original.type, original.type_telegram = MsgType.Image, TGMsgType.Photo
    original.file_id, original.file_unique_id = "photo-file", "photo-unique"
    original.mime, original.file_bot_id = "image/jpeg", "900"
    photo = PhotoSize("photo-file", "photo-unique", 100, 100)
    receipt = Message(88, datetime.datetime.now(datetime.timezone.utc), Chat(-100, "supergroup"),
                      caption="Alice:\n" + original.text, photo=[photo], message_thread_id=7,
                      is_topic_message=True)
    member = make_source_member(original, display_prefix="Alice")
    manager.channel.db.finalize_source_message(original, receipt, member, "700")
    alternate = Message(89, receipt.date, receipt.chat, caption=receipt.caption, photo=[photo], message_thread_id=7,
                        is_topic_message=True)
    member["source_revision"] = 2
    manager.channel.db.finalize_source_message(original, alternate, member, "700", old_message_id=(-100, 88))
    manager.transport.messages[89] = alternate
    key = (member["origin_uid"], -100, "7")
    assert manager.live_aggregation.remove_source_member(key, (key[0], "photo"))
    row = manager._outbound_queue.aggregation_rows()[0]
    # Upgrade an already frozen removal from the former media-deletion format.
    payload = manager._outbound_queue.encode_payload((), dict(chat_id=-100, message_id=89))
    manager._outbound_queue.connection.execute("UPDATE outbound_queue SET operation=?, payload=? WHERE id=?",
                                               ("delete_message", payload, row.id))
    manager._outbound_queue.connection.commit()
    restart(manager, make_queue=make_queue)
    complete(manager)
    assert manager.transport.calls == [("edit_message_caption", -100, "Alice:\nsaved <caption>", {"message_id": 89})]
    assert manager.transport.messages[89].photo == alternate.photo
    assert manager.transport.messages[89].caption == alternate.caption
    assert manager.transport.messages[89].caption_entities == (
        MessageEntity(MessageEntity.STRIKETHROUGH, 0, utf16_length(alternate.caption)),)
    saved, removed = manager.channel.db.resolve_source_member(key[0], "photo", "-100", "7")
    assert (saved.master_msg_id, saved.master_msg_id_alt, saved.sender_bot_id, saved.media_type,
            saved.file_id, saved.file_unique_id, saved.file_bot_id) == (
        "-100.88", "-100.89", "700", "Photo", "photo-file", "photo-unique", "900")
    assert removed["status"] == "removed" and removed["snapshot"] == member["snapshot"]
    assert not manager._outbound_queue.aggregation_rows()


def test_uneditable_source_removal_keeps_media_and_notifies(runtime):
    manager = runtime
    manager.channel._ = lambda text: text
    original = source("sticker", "")
    original.type, original.type_telegram = MsgType.Sticker, TGMsgType.Sticker
    original.file_id, original.file_unique_id = "sticker-file", "sticker-unique"
    receipt = Message(1, datetime.datetime.now(datetime.timezone.utc), Chat(-100, "supergroup"),
                      sticker=Sticker("sticker-file", "sticker-unique", "regular", 100, 100, False, False))
    member = make_source_member(original)
    manager.channel.db.finalize_source_message(original, receipt, member)
    manager.transport.messages[1] = receipt
    def reject_edit(chat_id, message_id, **kwargs):
        raise BadRequest("Message can't be edited")
    manager.transport.edit_message_reply_markup = reject_edit
    key = (member["origin_uid"], -100, None)
    manager.live_aggregation.remove_source_member(key, (key[0], "sticker"))
    manager._outbound_scheduler.dispatch_once()
    submitted = next(iter(manager._outbound_scheduler.in_flight.values()))
    with pytest.raises(BadRequest):
        submitted.future.result(timeout=2)
    manager._outbound_scheduler.harvest_completed()
    assert manager._outbound_scheduler.failure is None
    complete(manager)
    assert manager.transport.messages[1] == receipt
    assert manager.transport.calls[-1][2] == "Message is removed in remote chat."
    saved, removed = manager.channel.db.resolve_source_member(key[0], "sticker", "-100")
    assert saved.master_msg_id == "-100.1" and saved.media_type == "Sticker"
    assert removed["status"] == "removed" and removed["snapshot"] == member["snapshot"]


def test_removal_keeps_confirmed_legacy_marker_without_restoring_old_body(runtime, make_queue):
    manager = runtime
    first = make_source_member(source("old", "A" * 3500), received_time=datetime.datetime.fromtimestamp(1))
    first.update(status="removed", source_revision=2)
    second = make_source_member(source("current", "B" * 3500), received_time=datetime.datetime.fromtimestamp(2))
    aggregate = make_aggregate([first, second], 3)
    old_display = "Alice: 08:00:01\n[message removed]"
    current_display = "Alice: 08:00:02\n" + "B" * 3500
    aggregate["confirmed_text"] = old_display + "\n\n" + current_display
    aggregate["confirmed_ranges"] = [
        dict(origin_uid=first["origin_uid"], source_id="old", start=0, end=utf16_length(old_display)),
        dict(origin_uid=second["origin_uid"], source_id="current", start=utf16_length(old_display) + 2,
             end=utf16_length(aggregate["confirmed_text"])),
    ]
    receipt = manager.transport._save(-100, 1, aggregate["confirmed_text"], None, parse_mode=None)
    manager.channel.db.finalize_aggregate_message(receipt, aggregate)
    key = (first["origin_uid"], -100, None)
    manager.live_aggregation.remove_source_member(key, (key[0], "current"))
    restart(manager, make_queue=make_queue)
    complete(manager)
    saved = manager.channel.db.get_msg_log(master_msg_id="-100.1")
    assert saved.text == aggregate["confirmed_text"]
    assert manager.transport.calls[-1][2].startswith(old_display + "\n\n")
    assert manager.transport.calls[-1][2].endswith("<s>" + "B" * 3500 + "</s>")
    assert [child["status"] for child in saved.aggregate["children"]] == ["removed", "removed"]
    append(manager, "next", 10, "delivery continues", topic=7)
    complete(manager)
    assert manager.transport.messages[2].text.endswith("delivery continues")


def test_link_removal_preserves_title_description_note_and_url(runtime, make_queue):
    manager = runtime
    handler = processor(manager)
    original = source("link", "optional 😀 note")
    original.type = MsgType.Link
    original.attributes = LinkAttribute("Link title", description="Link description", url="https://example.com/link")
    visible = "Alice:\n🔗 Link title\nLink description\n\noptional 😀 note"
    receipt = manager.transport._save(-100, 88, visible, None, parse_mode=None)
    manager.channel.db.add_or_update_message_log(original, receipt)
    manager.edit_message_text = manager.transport.edit_message_text
    remove(handler, "link")
    assert manager.transport.messages[88].text == visible
    assert manager.transport.messages[88].entities[1].url == original.attributes.url
    # Managed outputs use the same link presentation after queue recovery.
    member = make_source_member(original, display_prefix="Alice")
    manager.channel.db.finalize_source_message(original, receipt, member)
    key = (member["origin_uid"], -100, None)
    manager.live_aggregation.remove_source_member(key, (key[0], "link"))
    restart(manager, make_queue=make_queue)
    complete(manager)
    retained = manager.transport.messages[88]
    assert retained.text == visible
    assert retained.entities[0] == MessageEntity(MessageEntity.STRIKETHROUGH, 0, utf16_length(visible))
    assert retained.parse_entity(retained.entities[1]) == "Link title"
    assert retained.entities[1].url == original.attributes.url
    assert member_message(manager.channel.db.get_msg_log(master_msg_id="-100.88").source_member).text == original.text


@pytest.mark.parametrize("middle_type", [MsgType.Text, MsgType.Link])
def test_topic_association_change_closes_the_former_source_stream(runtime, monkeypatch, middle_type):
    manager = runtime
    manager.channel.flag.config["text_aggregation"] = True
    handler = processor(manager)
    handler.get_slave_msg_dest = lambda msg: ("Alice:", (-100, manager.channel.db.get_topic_thread_id(
        chat_id_to_str(chat=msg.chat), -100)))
    arrivals = {"one": 1, "other": 2, "one-follow": 3, "two": 5, "three": 9}
    monkeypatch.setattr("efb_telegram_master.aggregate.make_source_member", lambda msg, **kwargs:
                        make_source_member(msg, received_time=datetime.datetime.fromtimestamp(arrivals[str(msg.uid)]),
                                           **kwargs))
    for uid, topic in (("one", 7), ("other", 9), ("one-follow", 7), ("two", 8), ("three", 7)):
        message = source(uid)
        if uid == "other":
            message.chat.uid = "other-group"
        if uid == "two" and middle_type == MsgType.Link:
            message.type = MsgType.Link
            message.attributes = LinkAttribute("Link", url="https://example.com/")
        message.chat.members.append(message.author)
        manager.channel.db.add_topic_assoc(-100, topic, chat_id_to_str(chat=message.chat))
        handler.send_message(message)
        complete(manager)

    rows = list(MsgLog.select().order_by(MsgLog.master_msg_id))
    expected = [("7", ["one", "one-follow"]), ("9", ["other"])]
    if middle_type == MsgType.Text:
        expected.append(("8", ["two"]))
    expected.append(("7", ["three"]))
    assert [
        (row.master_message_thread_id, [member["source_id"] for member in row.aggregate["children"]])
        for row in rows if row.aggregate
    ] == expected
    assert manager.transport.messages[3].message_thread_id == 8


def test_fixed_owner_update_uncertainty_survives_restart(runtime, make_queue):
    manager = runtime
    key, member = append(manager, "one", 1)
    complete(manager)
    member = copy.deepcopy(member)
    member["source_revision"] = 2
    parent = manager.live_aggregation.queue_container_update("-100.1", [member], key=key)
    manager.transport.error = NetworkError("response lost")
    manager._outbound_scheduler.dispatch_once()
    submitted = next(iter(manager._outbound_scheduler.in_flight.values()))
    with pytest.raises(NetworkError):
        submitted.future.result(timeout=2)
    manager._outbound_scheduler.harvest_completed()
    restart(manager, make_queue=make_queue)
    member["source_revision"] = 3
    child = manager.live_aggregation.queue_container_update("-100.1", [member], key=key)
    # An unconfirmed container update is not held: it keeps its one more try,
    # across the restart, ahead of the newer update.
    assert child not in [row.id for row in manager._outbound_queue.heads(ready_only=True)]
    calls = len(manager.transport.calls)
    manager._outbound_scheduler.dispatch_once()
    submitted = next(iter(manager._outbound_scheduler.in_flight.values()))
    assert submitted.row.id == parent
    with pytest.raises(NetworkError):
        submitted.future.result(timeout=2)
    manager._outbound_scheduler.harvest_completed()
    # Unconfirmed again, it is dropped and delivery continues with the newer update.
    assert not manager._outbound_queue.contains(parent)
    assert child in [row.id for row in manager._outbound_queue.heads(ready_only=True)]
    manager.transport.error = None
    complete(manager)
    # The second try and the newer update; nothing else was sent.
    assert [call[0] for call in manager.transport.calls[calls:]] == ["edit_message_text", "edit_message_text"]
    assert not manager._outbound_queue.contains(child)


def test_redirect_confirmation_survives_hint_failure_and_newer_edit(runtime, make_queue):
    manager = runtime
    handler = processor(manager)
    key, _ = append(manager, "one", 1)
    append(manager, "two", 1.1, "other saved source")
    complete(manager)
    registered = {}
    manager.channel.commands = SimpleNamespace(register_command=lambda receipt, context: registered.setdefault(receipt.message_id, context))
    message = source("one", "new body and action")
    message.chat.members.append(message.author)
    message.edit = True
    message.commands = MessageCommands([MessageCommand(name="Action", callable_name="action")])
    handler.send_message(message)
    # A subsequent plain-text edit retains the pending independent route.
    edit(handler, "one", "latest independent version")
    module = SimpleNamespace(action=lambda: "executed")
    with patch("ehforwarderbot.coordinator.get_module_by_id", return_value=module):
        complete(manager)
    assert manager.transport.calls[-1][3]["reply_markup"].inline_keyboard[0][0].text == "Action"
    assert registered[2].body == "new body and action"
    old = manager.channel.db.get_msg_log(master_msg_id="-100.1")
    assert old.aggregate["children"][0]["status"] == "redirected"
    assert old.text.endswith("other saved source")
    # Make the original owner's hint fail after the new output was finalized.
    original_edit = manager.transport.edit_message_text
    def fail_hint(text, chat_id, message_id, parse_mode=None, **kwargs):
        if message_id == 1:
            raise NetworkError("hint response lost")
        return original_edit(text, chat_id, message_id, parse_mode, **kwargs)
    manager.transport.edit_message_text = fail_hint
    manager._outbound_scheduler.dispatch_once()
    submitted = next(iter(manager._outbound_scheduler.in_flight.values()))
    # The newer standalone edit was queued first; it serializes behind the replacement receipt.
    submitted.future.result(timeout=2)
    manager._outbound_scheduler.harvest_completed()
    resolved, member = manager.channel.db.resolve_source_member(key[0], "one", "-100")
    assert resolved.master_msg_id == "-100.2"
    assert member["source_revision"] == 3
    assert member_message(member).text == "latest independent version"
    manager._outbound_scheduler.dispatch_once()
    submitted = next(iter(manager._outbound_scheduler.in_flight.values()))
    with pytest.raises(NetworkError):
        submitted.future.result(timeout=2)
    manager._outbound_scheduler.harvest_completed()
    assert manager.channel.db.resolve_source_member(key[0], "one", "-100")[0].master_msg_id == "-100.2"
    assert manager.channel.db.get_msg_log(master_msg_id="-100.1").aggregate["confirmed_text"] == old.text
    restart(manager, make_queue=make_queue)
    edit(handler, "one", "editable after failed hint")
    # The unconfirmed hint gets its one more try first; unconfirmed again, it is dropped.
    manager._outbound_scheduler.dispatch_once()
    submitted = next(iter(manager._outbound_scheduler.in_flight.values()))
    with pytest.raises(NetworkError):
        submitted.future.result(timeout=2)
    manager._outbound_scheduler.harvest_completed()
    assert not manager._outbound_queue.contains(submitted.row.id)
    complete(manager)
    assert member_message(manager.channel.db.resolve_source_member(key[0], "one", "-100")[1]).text == "editable after failed hint"


NOT_MODIFIED = ("Bad Request: message is not modified: specified new message content and reply markup "
                "are exactly the same as a current content and reply markup of the message")


def standalone(manager, handler, *, old_message_updated=True):
    """Source "one" leaves its combined message for its own message 2."""
    key, _ = append(manager, "one", 1)
    append(manager, "two", 1.1, "other saved source")
    complete(manager)
    manager.channel.commands = SimpleNamespace(register_command=lambda receipt, context: None)
    message = source("one", "body with action")
    message.chat.members.append(message.author)
    message.edit = True
    message.commands = MessageCommands([MessageCommand(name="Action", callable_name="action")])
    handler.send_message(message)
    with patch("ehforwarderbot.coordinator.get_module_by_id", return_value=SimpleNamespace(action=lambda: "x")):
        complete(manager)
        if old_message_updated:
            complete(manager)
    assert manager.transport.messages[2].text.endswith("body with action")
    return key


def applied_then_not_modified(manager):
    """Telegram applies the first edit but its answer is lost; the next try changes nothing."""
    original = manager.transport.edit_message_text
    tries = []

    def edit_message_text(text, chat_id, message_id, parse_mode=None, **kwargs):
        tries.append(message_id)
        if len(tries) == 1:
            original(text, chat_id, message_id, parse_mode, **kwargs)
            raise NetworkError("response lost")
        raise BadRequest(NOT_MODIFIED)

    manager.transport.edit_message_text = edit_message_text
    return tries


def run(manager, passes=2):
    scheduler = manager._outbound_scheduler
    for _ in range(passes):
        scheduler.dispatch_once()
        for submitted in tuple(scheduler.in_flight.values()):
            submitted.future.exception(timeout=2)
        scheduler.harvest_completed()


@pytest.mark.parametrize("error", [NetworkError("response lost"), BadRequest("Message is too long")])
def test_an_edit_waiting_for_a_first_send_that_ended_held_is_held_and_sending_goes_on(runtime, make_queue, error):
    manager = runtime
    manager.TRANSPORT_RETRY_SECONDS = 0
    queue, scheduler = manager._outbound_queue, manager._outbound_scheduler
    append(manager, "one", 1, "original")
    tried_once(queue)
    manager.transport.error = error
    scheduler.dispatch_once()
    (_, submitted), = scheduler.in_flight.items()
    submitted.future.exception(timeout=2)
    edit(processor(manager), "one", "edited during first send")
    update_id, = [row.id for row in queue.aggregation_rows() if decode_aggregation(row.log_context)["kind"] == "member_update"]
    unrelated, _ = queue.enqueue_many(
        [QueueRequest("send_message", (), {"chat_id": -200, "text": "unrelated chat"})], manager._queue_operation)
    manager.transport.error = None
    scheduler.harvest_completed()
    for _ in range(2):
        run(manager, passes=3)
        assert scheduler.failure is None and not scheduler.stopping
        hold, = queue.connection.execute("SELECT delivery_hold FROM outbound_queue WHERE id=?", (update_id,)).fetchone()
        assert hold.startswith("aggregation_failed:")
        assert not queue.contains(unrelated)
        restart(manager, make_queue=make_queue)
        queue, scheduler = manager._outbound_queue, manager._outbound_scheduler
    assert queue.contains(update_id)
    assert "edit_message_text" not in [call[0] for call in manager.transport.calls]


@pytest.mark.parametrize("error", [NetworkError("response lost"), BadRequest("Message is too long")])
def test_a_removal_behind_a_standalone_send_that_ended_held_is_held_and_sending_goes_on(runtime, make_queue, error):
    manager = runtime
    manager.TRANSPORT_RETRY_SECONDS = 0
    handler = processor(manager)
    queue, scheduler = manager._outbound_queue, manager._outbound_scheduler
    manager.channel.commands = SimpleNamespace(register_command=lambda receipt, context: None)
    append(manager, "solo", 1)
    message = source("solo", "body with action")
    message.chat.members.append(message.author)
    message.edit = True
    message.commands = MessageCommands([MessageCommand(name="Action", callable_name="action")])
    with patch("ehforwarderbot.coordinator.get_module_by_id", return_value=SimpleNamespace(action=lambda: "x")):
        handler.send_message(message)
        tried_once(queue)
        manager.transport.error = error
        scheduler.dispatch_once()
        for submitted in tuple(scheduler.in_flight.values()):
            submitted.future.exception(timeout=2)
    remove(handler, "solo")
    unrelated, _ = queue.enqueue_many(
        [QueueRequest("send_message", (), {"chat_id": -200, "text": "unrelated chat"})], manager._queue_operation)
    manager.transport.error = None
    scheduler.harvest_completed()
    for _ in range(2):
        run(manager, passes=3)
        assert scheduler.failure is None and not scheduler.stopping
        assert not queue.contains(unrelated)
        holds = [hold for hold, in queue.connection.execute("SELECT delivery_hold FROM outbound_queue")]
        assert "aggregation_failed:IllegalAggregationTransitionError" in holds
        restart(manager, make_queue=make_queue)
        queue, scheduler = manager._outbound_queue, manager._outbound_scheduler


@pytest.mark.parametrize("change", [lambda handler: edit(handler, "one", "newest text"), lambda handler: remove(handler, "one")])
def test_a_moved_message_takes_a_change_while_the_edit_of_the_old_one_waits(runtime, change):
    manager, handler = runtime, processor(runtime)
    standalone(manager, handler, old_message_updated=False)
    change(handler)
    run(manager)
    assert not manager._outbound_queue.has_waiting_rows()
    assert manager.transport.calls[-1][3]["message_id"] == 2


def test_edits_that_no_longer_fit_their_combined_message_are_held_and_sending_goes_on(runtime, make_queue):
    manager = runtime
    handler = processor(manager)
    append(manager, "one", 1, "first")
    append(manager, "two", 1.1, "second")
    manager._outbound_scheduler.dispatch_once()
    for submitted in tuple(manager._outbound_scheduler.in_flight.values()):
        submitted.future.result(timeout=2)
    edit(handler, "one", "a" * 2500)
    edit(handler, "two", "b" * 2500)
    manager._outbound_scheduler.harvest_completed()
    for _ in range(2):
        run(manager, passes=4)
        queue, scheduler = manager._outbound_queue, manager._outbound_scheduler
        unrelated, _ = queue.enqueue_many(
            [QueueRequest("send_message", (), {"chat_id": -200, "text": "unrelated chat"})], manager._queue_operation)
        run(manager)
        assert scheduler.failure is None and not scheduler.stopping
        assert not queue.contains(unrelated)
        holds = [hold for hold, in queue.connection.execute("SELECT delivery_hold FROM outbound_queue")]
        assert holds == ["aggregation_failed:IllegalAggregationTransitionError"]
        restart(manager, make_queue=make_queue)


@pytest.mark.parametrize("new_message_arrives", ["after the edit is confirmed", "while the edit is queued",
                                                 "after the first send is confirmed"])
def test_an_edit_made_during_the_first_send_survives_the_next_new_message(runtime, new_message_arrives):
    manager = runtime
    manager.TRANSPORT_RETRY_SECONDS = 0
    handler = processor(manager)
    append(manager, "one", 1, "first")
    append(manager, "two", 1.1, "second")
    scheduler = manager._outbound_scheduler
    scheduler.dispatch_once()
    for submitted in tuple(scheduler.in_flight.values()):
        submitted.future.result(timeout=2)
    edit(handler, "one", "edited one")
    if new_message_arrives == "after the first send is confirmed":
        scheduler.harvest_completed()
    if new_message_arrives != "after the edit is confirmed":
        append(manager, "three", 2, "third")
    scheduler.harvest_completed()
    run(manager, passes=6)
    if new_message_arrives == "after the edit is confirmed":
        append(manager, "three", 2, "third")
        run(manager, passes=4)
    children = lambda: [(child["source_id"], child["source_revision"]) for child in MsgLog.get().aggregate["children"]]
    assert all(word in manager.transport.messages[1].text for word in ("edited one", "second", "third"))
    assert children() == [("one", 2), ("two", 1), ("three", 1)]
    assert MsgLog.get().aggregate["revision"] == 3
    edit(handler, "two", "short two")
    run(manager, passes=4)
    assert all(word in manager.transport.messages[1].text for word in ("edited one", "short two", "third"))
    assert children() == [("one", 2), ("two", 2), ("three", 1)]
    assert MsgLog.select().count() == 1


def test_new_messages_appended_by_an_unanswered_edit_stay_held(runtime):
    """The edit is the only copy of the appended messages, so it is held like a send."""
    manager = runtime
    manager.TRANSPORT_RETRY_SECONDS = 0
    append(manager, "one", 1, "first message")
    complete(manager)
    append(manager, "two", 5, "second message")
    manager.transport.error = NetworkError("response lost")
    run(manager)
    queue = manager._outbound_queue
    rows = queue.connection.execute("SELECT operation, delivery_hold, payload FROM outbound_queue").fetchall()
    assert [(operation, hold) for operation, hold, _payload in rows] == [("edit_message_text", "uncertain:NetworkError")]
    assert "second message" in queue.decode_payload_raw(bytes(rows[0][2]))[1]["text"]
    assert [call[0] for call in manager.transport.calls] == ["send_message", "edit_message_text"]


def test_an_applied_edit_whose_answer_was_lost_is_finished_by_its_next_try(runtime):
    manager = runtime
    manager.TRANSPORT_RETRY_SECONDS = 0
    handler = processor(manager)
    key = standalone(manager, handler)
    edit(handler, "one", "edited text")
    tries = applied_then_not_modified(manager)
    run(manager)
    assert tries == [2, 2]
    assert not manager._outbound_queue.connection.execute("SELECT COUNT(*) FROM outbound_queue").fetchone()[0]
    assert member_message(manager.channel.db.resolve_source_member(key[0], "one", "-100")[1]).text == "edited text"


def test_an_applied_removal_whose_answer_was_lost_sends_no_notice(runtime):
    manager = runtime
    manager.TRANSPORT_RETRY_SECONDS = 0
    manager.channel._ = lambda text: text
    handler = processor(manager)
    key = standalone(manager, handler)
    calls = len(manager.transport.calls)
    remove(handler, "one")
    tries = applied_then_not_modified(manager)
    run(manager, passes=4)
    assert tries == [2, 2]
    assert [call[0] for call in manager.transport.calls[calls:]] == ["edit_message_text"]
    assert not manager._outbound_queue.connection.execute("SELECT COUNT(*) FROM outbound_queue").fetchone()[0]
    assert manager.channel.db.resolve_source_member(key[0], "one", "-100")[1]["status"] == MemberStatus.REMOVED


def test_an_unanswered_source_edit_is_dropped_for_a_newer_edit_of_its_message(runtime):
    manager = runtime
    manager.TRANSPORT_RETRY_SECONDS = 0
    handler = processor(manager)
    key = standalone(manager, handler)
    calls = len(manager.transport.calls)
    edit(handler, "one", "older edit")
    edit(handler, "one", "newer edit")
    manager.transport.error = NetworkError("response lost")
    run(manager, passes=1)
    manager.transport.error = None
    run(manager)
    assert [call[2].rsplit("\n", 1)[-1] for call in manager.transport.calls[calls:]] == ["older edit", "newer edit"]
    assert not manager._outbound_queue.connection.execute("SELECT COUNT(*) FROM outbound_queue").fetchone()[0]
    assert member_message(manager.channel.db.resolve_source_member(key[0], "one", "-100")[1]).text == "newer edit"


def test_pending_qualification_split_preserves_source_order(runtime, make_queue):
    manager = runtime
    handler = processor(manager)
    key, _ = append(manager, "before", 1)
    append(manager, "split", 1.1)
    append(manager, "after", 1.2, "after body")
    changed = source("split", "independent body")
    changed.chat.members.append(changed.author)
    changed.edit = True
    changed.commands = MessageCommands([MessageCommand(name="Action", callable_name="action")])
    handler.send_message(changed)
    restart(manager, make_queue=make_queue)
    manager.channel.commands = SimpleNamespace(register_command=lambda *a: None)
    with patch("ehforwarderbot.coordinator.get_module_by_id", return_value=SimpleNamespace()):
        complete(manager)
        complete(manager)
        complete(manager)
    assert [call[2] for call in manager.transport.calls] == ["Alice: <code>08:00:01</code>\nbody", "Alice:\nindependent body", "Alice: <code>08:00:01</code>\nafter body"]
    assert manager.channel.db.resolve_source_member(key[0], "split", "-100")[1]["source_revision"] == 2
    assert [child["source_id"] for row in MsgLog.select() if row.aggregate for child in row.aggregate["children"]] == ["before", "after"]


@pytest.mark.parametrize("late_after_confirmation", [False, True])
def test_split_recovery_keeps_preexisting_media_after_split_members(runtime, late_after_confirmation, make_queue):
    manager = runtime
    handler = processor(manager)
    append(manager, "before", 1)
    key, _ = append(manager, "split", 1.1)
    append(manager, "after", 1.2, "after body")
    with manager.live_aggregation.independent(key):
        manager._enqueue_requests([QueueRequest("send_message", (), {"chat_id": -100, "text": "media"})])
    changed = source("split", "independent body")
    changed.chat.members.append(changed.author)
    changed.edit = True
    changed.commands = MessageCommands([MessageCommand(name="Action", callable_name="action")])
    handler.send_message(changed)
    restart(manager, make_queue=make_queue)
    manager.channel.commands = SimpleNamespace(register_command=lambda *a: None)
    with patch("ehforwarderbot.coordinator.get_module_by_id", return_value=SimpleNamespace()):
        if late_after_confirmation:
            for _ in range(3):
                complete(manager)
        append(manager, "late", 1.3, "late text")
        for _ in range(2 if late_after_confirmation else 5):
            complete(manager)
    assert [call[2] for call in manager.transport.calls] == [
        "Alice: <code>08:00:01</code>\nbody", "Alice:\nindependent body", "Alice: <code>08:00:01</code>\nafter body", "media", "Alice: <code>08:00:01</code>\nlate text",
    ]


def test_minimum_removal_resolves_pending_independent_source(runtime, tmp_path, make_queue):
    manager = runtime
    handler = processor(manager)
    key, _ = append(manager, "split", 1)
    manager.transport.send_document = lambda chat_id, document, caption=None, **kwargs: None
    path = tmp_path / "source.txt"
    path.write_bytes(b"complete attachment content")
    changed = source("split", "independent body")
    changed.chat.members.append(changed.author)
    changed.edit = True
    changed.type = MsgType.File
    changed.file = path.open("rb")
    changed.path = path
    changed.filename = "source.txt"
    changed.mime = "text/plain"
    handler.send_message(changed)
    assert list(manager._outbound_queue.media_dir.iterdir())
    remove(handler, "split")
    assert not list(manager._outbound_queue.media_dir.iterdir())
    assert path.read_bytes() == b"complete attachment content"
    restart(manager, make_queue=make_queue)
    _, member, _ = manager.live_aggregation.source_state(key, (key[0], "split"))
    assert member["status"] == "removed"
    assert member_message(member).text == "independent body"
    manager._outbound_scheduler.dispatch_once()
    assert not manager.transport.calls


def test_pending_withdrawal_survives_restart_binding_change_and_explicit_edit(runtime, make_queue):
    manager = runtime
    manager.channel.flag.config["text_aggregation"] = True
    handler = processor(manager)
    key, _ = append(manager, "withdrawn", 1, "saved withdrawn body")
    remove(handler, "withdrawn")
    restart(manager, make_queue=make_queue)
    _, member, predecessor = manager.live_aggregation.source_state(key, (key[0], "withdrawn"))
    assert member["status"] == "removed" and member["source_revision"] == 2
    assert member_message(member).text == "saved withdrawn body" and predecessor is None
    append(manager, "withdrawn", 10, "stale duplicate")
    manager.channel.flag.config["text_aggregation"] = False
    handler.get_slave_msg_dest = lambda msg: ("Alice:", (-101, 4))
    handler.send_message(source("withdrawn", "redelivered after binding change"))
    manager._outbound_scheduler.dispatch_once()
    assert not manager.transport.calls and MsgLog.select().count() == 0
    # An explicit newer source update is accepted durably before publication.
    handler.get_slave_msg_dest = lambda msg: ("Alice:", (-100, None))
    edit(handler, "withdrawn", "explicitly restored body")
    restart(manager, make_queue=make_queue)
    _, newer, _ = manager.live_aggregation.source_state(key, (key[0], "withdrawn"))
    assert newer["status"] == "active" and newer["source_revision"] == 3
    complete(manager)
    assert manager.transport.calls[-1][2] == "Alice:\nexplicitly restored body"
    assert manager.channel.db.resolve_source_member(key[0], "withdrawn", "-100")[1]["source_revision"] == 3


def test_oversize_redirect_keeps_full_content_attachment_before_successor(runtime, make_queue):
    manager = runtime
    handler = processor(manager)
    key, _ = append(manager, "one", 1)
    append(manager, "two", 1.1, "other body")
    complete(manager)
    documents = []
    def send_document(chat_id, document, caption=None, **kwargs):
        content = document.read() if hasattr(document, "read") else document.input_file_content
        if hasattr(content, "read"):
            content = content.read()
        documents.append(content)
        manager.transport.calls.append(("send_document", chat_id, caption, kwargs))
        number = len(manager.transport.messages) + 1
        receipt = Message(number, datetime.datetime.now(datetime.timezone.utc), Chat(chat_id, "supergroup"),
                          document=Document("document-file", "document-unique", file_name="full.html", mime_type="text/html"))
        manager.transport.messages[number] = receipt
        return receipt
    manager.transport.send_document = send_document
    long_body = "x" * 270000
    edit(handler, "one", long_body)
    append(manager, "after", 10, "next text")
    complete(manager)
    resolved, member = manager.channel.db.resolve_source_member(key[0], "one", "-100")
    assert member_message(member).text == long_body
    restart(manager, make_queue=make_queue)
    # The full-content child remains the durable publication barrier after restart.
    complete(manager)
    assert manager.transport.calls[-1][0] == "send_document"
    assert long_body.encode() in documents[0]
    old = MsgLog.get_by_id("-100.1")
    assert member_message(old.aggregate["children"][0]).text == long_body
    assert old.text == "Alice: 08:00:01\nbody\n\nAlice: 08:00:01\nother body"
    assert any(decode_aggregation(row.log_context).get("routing_hint")
               for row in manager._outbound_queue.aggregation_rows())
    restart(manager, make_queue=make_queue)
    complete(manager)
    assert manager.transport.calls[-1][2] == "Alice: <code>08:00:10</code>\nnext text"
    complete(manager)
    old = MsgLog.get_by_id("-100.1")
    assert [child["status"] for child in old.aggregate["children"]] == ["redirected", "active"]
    assert old.text == "Alice: 08:00:01\n[message moved]\n\nAlice: 08:00:01\nother body"
    assert len(documents) == 1
    assert [call[0] for call in manager.transport.calls].count("send_message") == 3
    # Other members continue to update the original container.
    edit(handler, "two", "edited survivor")
    complete(manager)
    assert manager.channel.db.resolve_source_member(key[0], "two", "-100")[0].master_msg_id == "-100.1"
    assert MsgLog.get_by_id("-100.1").text == "Alice: 08:00:01\n[message moved]\n\nAlice: 08:00:01\nedited survivor"
    append(manager, "unrelated", 20, "other topic still schedules", topic=7)
    complete(manager)
    assert manager.transport.messages[5].text == "Alice: 08:00:20\nother topic still schedules"
    assert not manager._outbound_queue.aggregation_rows()


def test_file_redirect_persists_source_type_and_actual_file_owner(runtime, tmp_path, make_queue):
    manager = runtime
    handler = processor(manager)
    key, _ = append(manager, "one", 1)
    complete(manager)
    manager.sender_id = "700"
    uploaded = []
    def send_document(chat_id, document, caption=None, **kwargs):
        content = document.read() if hasattr(document, "read") else document.input_file_content
        uploaded.append(content.read() if hasattr(content, "read") else content)
        receipt = Message(2, datetime.datetime.now(datetime.timezone.utc), Chat(chat_id, "supergroup"), caption=caption,
                          document=Document("real-file", "real-unique", file_name="source.txt", mime_type="text/plain"))
        manager.transport.messages[2] = receipt
        manager.transport.calls.append(("send_document", chat_id, caption, kwargs))
        return receipt
    manager.transport.send_document = send_document
    path = tmp_path / "source.txt"
    path.write_bytes(b"complete attachment content")
    message = source("one", "file body")
    message.type = MsgType.File
    message.edit = True
    message.chat.members.append(message.author)
    message.file = path.open("rb")
    message.path = path
    message.filename = "source.txt"
    message.mime = "text/plain"
    handler.send_message(message)
    restart(manager, make_queue=make_queue)
    complete(manager)
    row, member = manager.channel.db.resolve_source_member(key[0], "one", "-100")
    assert uploaded == [b"complete attachment content"]
    assert (row.msg_type, row.media_type, row.file_id, row.file_unique_id, row.sender_bot_id) == (
        "File", "Document", "real-file", "real-unique", "700")
    restored = member_message(member)
    assert (restored.type, restored.text, restored.file_id, restored.file_bot_id) == (
        MsgType.File, "file body", "real-file", "700")


@pytest.mark.parametrize("origins, expected", [
    (None, ["included", "other-group", "other-module"]),
    ([], []),
    (["tests.source"], ["included", "other-group"]),
    (["tests.source group"], ["included"]),
])
def test_origin_allowlist_routes_new_messages(runtime, origins, expected):
    manager = runtime
    manager.channel.flag.config.update(text_aggregation=True, text_aggregation_origins=origins)
    handler = processor(manager)
    for uid in ("included", "other-group", "other-module"):
        message = source(uid)
        if uid == "other-group":
            message.chat.uid = "another-group"
        if uid == "other-module":
            message.chat.module_id = "tests.other"
        message.chat.members.append(message.author)
        handler.send_message(message)
        complete(manager)
    rows = list(MsgLog.select())
    assert len(manager.transport.calls) == 3
    assert sorted(member["source_id"] for row in rows if row.aggregate
                  for member in row.aggregate["children"]) == sorted(expected)
    assert sorted(row.slave_message_id for row in rows if not row.aggregate) == sorted(
        {"included", "other-group", "other-module"} - set(expected))


@pytest.mark.parametrize("filter_flag", ["text_aggregation_origins", "text_aggregation_chat_types"])
def test_excluding_source_closes_append_but_keeps_source_edit(runtime, filter_flag):
    manager = runtime
    manager.channel.flag.config["text_aggregation"] = True
    handler = processor(manager)
    for uid in ("one", "two"):
        message = source(uid)
        message.chat.members.append(message.author)
        handler.send_message(message)
        complete(manager)
        if uid == "one":
            manager.channel.flag.config[filter_flag] = []
    edit(handler, "one", "edited after exclusion")
    complete(manager)
    manager.channel.flag.config[filter_flag] = None
    message = source("three")
    message.chat.members.append(message.author)
    handler.send_message(message)
    complete(manager)
    rows = list(MsgLog.select().order_by(MsgLog.master_msg_id))
    assert len(rows) == 3
    assert member_message(rows[0].aggregate["children"][0]).text == "edited after exclusion"
    assert rows[1].slave_message_id == "two" and not rows[1].aggregate
    assert [member["source_id"] for member in rows[2].aggregate["children"]] == ["three"]


@pytest.mark.parametrize("chat_types, expected", [
    (None, {"group", "private", "system", "official_account"}),
    ([], set()),
    (["group"], {"group"}),
    (["private", "system"], {"private", "system"}),
    (["official_account"], {"official_account"}),
])
def test_origin_and_chat_type_intersection(runtime, chat_types, expected):
    manager = runtime
    manager.channel.flag.config.update(
        text_aggregation=True, text_aggregation_origins=["tests.source"],
        text_aggregation_chat_types=chat_types,
    )
    handler = processor(manager)
    for uid, chat_class, module_id in (
        ("group", GroupChat, "tests.source"),
        ("private", PrivateChat, "tests.source"),
        ("system", SystemChat, "tests.source"),
        ("official_account", PrivateChat, "tests.source"),
        ("other-origin", GroupChat, "tests.other"),
    ):
        message = source(uid)
        message.chat = chat_class(module_id=module_id, uid=uid, name=uid, with_self=True,
                                  vendor_specific={"is_mp": uid == "official_account"})
        message.author = ChatMember(message.chat, uid="alice", name="Alice")
        message.chat.members.append(message.author)
        handler.send_message(message)
        complete(manager)
    rows = list(MsgLog.select())
    assert {member["source_id"] for row in rows if row.aggregate
            for member in row.aggregate["children"]} == expected
    assert {row.slave_message_id for row in rows if not row.aggregate} == (
        {"group", "private", "system", "official_account", "other-origin"} - expected)


@pytest.mark.parametrize("rules, expected", [
    (None, {"qq-group"}),
    ([], set()),
    ([{"origins": ["tests.qq"], "chat_types": ["group"]},
      {"origins": ["tests.wechat", "tests.other"], "chat_types": ["official_account"]}],
     {"qq-group", "wechat-mp", "other-mp"}),
])
def test_combination_rules_route_platform_and_type_independently(runtime, rules, expected):
    manager = runtime
    manager.channel.flag.config.update(
        text_aggregation=True, text_aggregation_origins=["tests.qq"],
        text_aggregation_chat_types=["group"], text_aggregation_rules=rules,
    )
    handler = processor(manager)
    cases = (
        ("qq-group", GroupChat, "tests.qq", False),
        ("qq-private", PrivateChat, "tests.qq", False),
        ("wechat-mp", PrivateChat, "tests.wechat", True),
        ("wechat-private", PrivateChat, "tests.wechat", False),
        ("other-mp", PrivateChat, "tests.other", True),
        ("other-group", GroupChat, "tests.other", False),
        ("wechat-system", SystemChat, "tests.wechat", False),
    )
    for uid, chat_class, module_id, is_mp in cases:
        message = source(uid)
        message.chat = chat_class(module_id=module_id, uid=uid, name=uid, with_self=True,
                                  vendor_specific={"is_mp": is_mp})
        message.author = ChatMember(message.chat, uid="alice", name="Alice")
        message.chat.members.append(message.author)
        handler.send_message(message)
        complete(manager)
    rows = list(MsgLog.select())
    assert {member["source_id"] for row in rows if row.aggregate
            for member in row.aggregate["children"]} == expected
    assert {row.slave_message_id for row in rows if not row.aggregate} == {case[0] for case in cases} - expected


def test_chat_override_precedence_and_master_switch(runtime):
    from efb_telegram_master.chat import convert_chat

    manager = runtime
    handler = processor(manager)
    flags = manager.channel.flag.config
    flags.update(text_aggregation=True, text_aggregation_rules=[])
    chat = convert_chat(manager.channel.db, source().chat)
    for uid, override, global_enabled in (
        ('inherited-exclusion', None, True),
        ('explicit-on', True, True),
        ('explicit-off', False, True),
        ('reset', None, True),
        ('global-disabled', True, False),
    ):
        flags['text_aggregation'] = global_enabled
        manager.channel.db.set_text_aggregation_override(chat, override)
        message = source(uid)
        message.chat.members.append(message.author)
        handler.send_message(message)
        complete(manager)
    rows = list(MsgLog.select())
    assert {member['source_id'] for row in rows if row.aggregate
            for member in row.aggregate['children']} == {'explicit-on'}
    assert {row.slave_message_id for row in rows if not row.aggregate} == {
        'inherited-exclusion', 'explicit-off', 'reset', 'global-disabled',
    }


def photo_then_text(manager, handler, *, before_text=lambda: None):
    manager.channel.flag.config["text_aggregation"] = True
    image = source("photo", "photo caption")
    image.type, image.mime = MsgType.Image, "image/png"
    image.path = Path(__file__).parent.parent / "mocks" / "A.png"
    image.file = image.path.open("rb")
    image.chat.members.append(image.author)
    handler.send_message(image)
    before_text()
    message = source("text", "after the photo")
    message.chat.members.append(message.author)
    handler.send_message(message)
    while manager._outbound_queue.aggregation_rows() or manager._outbound_queue.sent_pending():
        complete(manager)
    return [call[0] for call in manager.transport.calls]


@pytest.mark.parametrize("photo_confirmed_first", [False, True])
def test_text_after_a_photo_joins_its_caption_and_follows_edits_and_removal(runtime, photo_confirmed_first):
    manager = runtime
    handler = processor(manager)
    calls = photo_then_text(manager, handler, before_text=(lambda: complete(manager)) if photo_confirmed_first
                            else (lambda: None))
    assert calls == ["send_photo", "edit_message_caption"]
    row = MsgLog.get()
    assert row.media_type == "Photo" and manager.transport.messages[1].caption == row.text
    assert [child["source_id"] for child in row.aggregate["children"]] == ["photo", "text"]
    edit(handler, "text", "edited text")
    complete(manager)
    remove(handler, "text")
    complete(manager)
    assert [call[0] for call in manager.transport.calls[2:]] == ["edit_message_caption"] * 2
    assert manager.transport.calls[2][2].endswith("\nedited text")
    assert manager.transport.calls[3][2].endswith("\n<s>edited text</s>")
    assert MsgLog.select().count() == 1


def fill(handler, uid, kind=MsgType.Image, path=Path(__file__).parent.parent / "mocks" / "A.png"):
    message = source(uid, "")
    message.chat.members.append(message.author)
    message.type, message.edit, message.edit_media = kind, True, True
    message.path = path
    message.file, message.filename = message.path.open("rb"), "picture.gif"
    message.vendor_specific = {SlaveMessageProcessor.PICTURE_FILL_VENDOR_KEY: True}
    handler.send_message(message)
    assert message.file.closed


def accept_media_edits(manager, error=None):
    """Let Telegram replace a text with a picture, or refuse it with ``error``."""
    transport = manager.transport

    def edit_message_media(media, chat_id, message_id, reply_markup, _sender_bot_id, _send_mode):
        transport.calls.append(("edit_message_media", chat_id, media.caption, _sender_bot_id))
        if error:
            raise error
        old = transport.messages[message_id]
        transport.messages[message_id] = Message(message_id, old.date, old.chat, **(
            {"document": Document("document-file", "document-unique")} if isinstance(media, InputMediaDocument)
            else {"animation": Animation("gif-file", "gif-unique", 10, 10, 1)} if isinstance(media, InputMediaAnimation)
            else {"photo": [PhotoSize("photo-file", "photo-unique", 100, 100)]}))
        return SendReceipt(transport.messages[message_id], sender_bot_id=_sender_bot_id)

    manager.edit_message_media = edit_message_media


def test_fill_turns_a_merged_text_into_a_picture_that_edits_and_removal_still_follow(runtime):
    manager = runtime
    handler = processor(manager)
    append(manager, "one", 1, "first <body>")
    append(manager, "two", 1.1, "[picture missing]")
    complete(manager)
    accept_media_edits(manager)
    before = MsgLog.get()
    fill(handler, "two")
    assert [call[0] for call in manager.transport.calls] == ["send_message", "edit_message_media"]
    assert manager.transport.calls[1][2] == manager.transport.calls[0][2]
    row = MsgLog.get()
    assert (row.msg_type, row.media_type, row.file_id, row.file_unique_id, row.mime) == (
        "Image", "Photo", "photo-file", "photo-unique", "image/jpeg")
    assert row.text == before.text and row.aggregate["children"] == before.aggregate["children"]
    # A second fill finds a picture and changes nothing.
    fill(handler, "two")
    assert len(manager.transport.calls) == 2
    remove(handler, "one")
    complete(manager)
    assert manager.transport.calls[2][0] == "edit_message_caption"
    assert "<s>first &lt;body&gt;</s>" in manager.transport.calls[2][2]
    assert manager.transport.calls[2][2].endswith("[picture missing]")


@pytest.mark.parametrize("sides, file_size, shown", [
    ((8, 8), FileSizeLimit.PHOTOSIZE_UPLOAD + 1, ("Photo", "photo-file")),
    ((100, 2100), None, ("Document", "document-file")),
    ((5100, 5100), None, ("Photo", "photo-file")),
    ((3000, 2000), None, ("Photo", "photo-file")),
])
def test_fill_with_a_picture_too_large_or_too_thin_for_a_photo(runtime, tmp_path, sides, file_size, shown):
    manager = runtime
    append(manager, "one", 1, "[picture missing]")
    complete(manager)
    accept_media_edits(manager)
    path = tmp_path / "picture.png"
    Image.new("1", sides).save(path)
    if file_size:
        os.truncate(path, file_size)
    fill(processor(manager), "one", path=path)
    sent, filled = manager.transport.calls
    assert (filled[0], filled[2]) == ("edit_message_media", sent[2])
    row = MsgLog.get()
    assert (row.msg_type, row.media_type, row.file_id) == ("Image", *shown)


@pytest.mark.parametrize("part", [False, True])
@pytest.mark.parametrize("frames, shown", [(1, "Photo"), (2, "Animation")])
def test_fill_with_a_gif_of_one_frame_makes_the_text_a_photo(runtime, tmp_path, frames, shown, part):
    manager = runtime
    if part:
        append(manager, "before", 1, "text of another message")
    append(manager, "one", 1, "[picture missing]")
    complete(manager)
    accept_media_edits(manager)
    path = tmp_path / "picture.gif"
    first, *others = (Image.new("L", (8, 8), shade) for shade in range(frames))
    first.save(path, save_all=True, append_images=others)
    fill(processor(manager), "one", MsgType.Animation, path)
    assert MsgLog.get().media_type == shown


@pytest.mark.parametrize("posted, caption", [
    ("Alice: 01:00:00\na < b\n\nAlice: 01:00:01\n[message removed]",
     "Alice: <code>01:00:00</code>\na &lt; b\n\nAlice: <code>01:00:01</code>\n[message removed]"),
    ("Alice 1970-01-01 05:00:00:\na < b\n\nAlice 1970-01-01 05:00:01:\n[message removed]",
     "Alice 1970-01-01 05:00:00:\na &lt; b\n\nAlice 1970-01-01 05:00:01:\n[message removed]"),
])
def test_fill_keeps_the_time_layout_a_merged_text_was_posted_with(runtime, posted, caption):
    manager = runtime
    append(manager, "one", 5 * 3600, "a < b")
    append(manager, "two", 5 * 3600 + 1, "recalled")
    complete(manager)
    assert manager.transport.calls[-1][2].startswith("Alice: <code>13:00:00</code>\na &lt; b")
    row = MsgLog.get()
    aggregate = row.aggregate
    aggregate["confirmed_text"] = posted
    aggregate["children"][1]["status"] = MemberStatus.REMOVED
    aggregate["confirmed_ranges"][1].update(start=posted.index("\n\n") + 2, end=len(posted))
    row.pickle = pickle.dumps({"aggregate": aggregate})
    row.save()
    accept_media_edits(manager)
    fill(processor(manager), "one")
    assert manager.transport.calls[-1][:3] == ("edit_message_media", -100, caption)


def test_fill_of_a_single_text_finds_its_bot_and_keeps_text_and_buttons(runtime):
    manager = runtime
    handler = processor(manager)
    # The header the author has now; the text was posted without the emoji.
    header = AuthorEmojiHeader("👥 😀 Alice [Group]:", UserEmoji("5", "😀"), 2)
    handler.get_slave_msg_dest = lambda msg: (header, (-100, None))
    original = source("single", "saved <body>")
    original.commands = MessageCommands([MessageCommand("Retry", "retry")])
    receipt = Message(88, datetime.datetime.now(datetime.timezone.utc), Chat(-100, "supergroup"), text="saved")
    manager.channel.db.add_or_update_message_log(original, receipt)
    manager.bot_pool = SimpleNamespace(bots=[SimpleNamespace(bot_id=1), SimpleNamespace(bot_id=2)])
    attempts = []

    def edit_message_media(media, _sender_bot_id=None, **kwargs):
        # Telegram shows a GIF as an animation only if its name says so.
        assert media.media.filename == "picture.gif"
        attempts.append((_sender_bot_id, media.caption, kwargs["reply_markup"].inline_keyboard[0][0].text))
        if _sender_bot_id == "1":
            raise RequiredSenderUnavailableError("required_sender_unavailable")
        if _sender_bot_id is None:
            raise BadRequest("Message to edit not found")
        animation = Animation("gif-file", "gif-unique", 10, 10, 1, mime_type="video/mp4")
        return SendReceipt(Message(88, receipt.date, receipt.chat, animation=animation), sender_bot_id="2")

    manager.edit_message_media = edit_message_media
    gif = Path(__file__).parent.parent / "mocks" / "animation_0.gif"
    fill(handler, "single", MsgType.Animation, gif)
    fill(handler, "single", MsgType.Animation, gif)
    assert attempts == [(sender, "👥 Alice [Group]:\nsaved &lt;body&gt;", "Retry") for sender in (None, "1", "2")]
    row = MsgLog.get()
    assert (row.msg_type, row.media_type, row.file_id, row.sender_bot_id, row.text) == (
        "Animation", "Animation", "gif-file", "2", "saved <body>")
    assert row.build_etm_msg(manager.channel.chat_manager).commands[0].name == "Retry"
    assert not manager.transport.calls


def test_refused_fill_leaves_the_text_message_and_sends_nothing(runtime, caplog):
    manager = runtime
    append(manager, "one", 1)
    complete(manager)
    before = MsgLog.get()
    accept_media_edits(manager, BadRequest("Message caption is too long"))
    fill(processor(manager), "one")
    assert [call[0] for call in manager.transport.calls] == ["send_message", "edit_message_media"]
    row = MsgLog.get()
    assert (row.msg_type, row.file_id, bytes(row.pickle)) == ("Text", None, bytes(before.pickle))
    assert "stays as it is: Message caption is too long" in caplog.text


def post(manager, uid, kind):
    """Log a message that waits for its picture: a text, or a grey picture in its place."""
    message = source(uid, "[picture missing]" if kind == MsgType.Text else "")
    content = {"text": message.text}
    if kind == MsgType.Image:
        message.type, message.type_telegram, message.file_id = kind, TGMsgType.Photo, "grey-file"
        content = {"photo": [PhotoSize("grey-file", "grey-unique", 200, 30)]}
    receipt = Message(88, datetime.datetime.now(datetime.timezone.utc), Chat(-100, "supergroup"), **content)
    manager.channel.db.add_or_update_message_log(message, receipt)


@contextmanager
def queue_worker(manager, *answers, rows=1):
    """Send what is queued as soon as it is ``rows``. Telegram takes a media edit, or answers it with an error."""
    transport, scheduler, stop = manager.transport, manager._outbound_scheduler, threading.Event()
    remaining = list(answers)

    def edit_message_media(media, chat_id, message_id, **_):
        transport.calls.append(("edit_message_media", chat_id, media.caption))
        error = remaining.pop(0)
        if error:
            raise error
        file = {"photo": [PhotoSize("new-file", "new-unique", 100, 100)]} if media.type == "photo" else {
            "animation": Animation("new-file", "new-unique", 10, 10, 1)} if media.type == "animation" else {
            "document": Document("new-file", "new-unique")}
        transport.messages[message_id] = Message(
            message_id, datetime.datetime.now(datetime.timezone.utc), Chat(chat_id, "supergroup"), **file)
        return transport.messages[message_id]

    def queued():
        queue = manager._outbound_queue
        with queue._lock:
            return queue.connection.execute("SELECT COUNT(*) FROM outbound_queue").fetchone()[0]

    def work():
        while not stop.is_set() and queued() < rows:
            time.sleep(0.01)
        while not stop.is_set():
            scheduler.dispatch_once()
            scheduler.harvest_completed()
            time.sleep(0.01)

    transport.edit_message_media = edit_message_media
    manager._rate_limiter = Limiter()
    manager.select_sender = lambda row, now: TelegramBotManager.select_sender(manager, row, now)
    worker = threading.Thread(target=work)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join()


def test_login_picture_refused_for_a_moment_changes_in_place(runtime):
    """WeChat shows each new login code in the message of the first one."""
    manager = runtime
    handler = processor(manager)
    post(manager, "login", MsgType.Image)
    message = source("login", "QR code expired, please scan the new one.")
    message.chat.members.append(message.author)
    message.type, message.mime, message.edit, message.edit_media = MsgType.Image, "image/png", True, True
    message.path = Path(__file__).parent.parent / "mocks" / "A.png"
    message.file = message.path.open("rb")
    with queue_worker(manager, RetryAfter(1), None):
        handler.send_message(message)
    assert [call[0] for call in manager.transport.calls] == ["edit_message_media"] * 2 + ["edit_message_caption"]
    assert manager.transport.messages[88].caption.endswith(message.text)
    row = MsgLog.get()
    assert (row.master_msg_id, row.media_type, row.file_id) == ("-100.88", "Photo", "new-file")
    assert MsgLog.select().count() == 1 and not manager._outbound_queue.has_queued_calls()


@pytest.mark.parametrize("kind, as_file, shown", [
    (MsgType.Image, False, "Photo"), (MsgType.Image, True, "Document"), (MsgType.Animation, False, "Animation"),
])
def test_fill_of_a_picture_edits_its_file_and_its_header_in_one_call(runtime, kind, as_file, shown):
    manager = runtime
    handler = processor(manager)
    manager.channel.flag.config["send_image_as_file"] = as_file
    manager.send_chat_action = Mock(side_effect=TimedOut())  # must not cost the picture
    post(manager, "one", MsgType.Image)
    with queue_worker(manager, None):
        fill(handler, "one", kind)
    (call,) = manager.transport.calls
    assert call[:2] == ("edit_message_media", -100) and call[2].startswith("Alice:\n")
    row = MsgLog.get()
    assert (row.msg_type, row.media_type, row.file_id) == (kind.name, shown, "new-file")


@pytest.mark.parametrize("posted, error", [(MsgType.Text, RetryAfter(1000)), (MsgType.Image, TimedOut())])
def test_fill_that_telegram_does_not_take_in_time_is_an_error_and_is_not_sent_later(runtime, posted, error):
    manager = runtime
    handler = processor(manager)
    manager.BLOCKING_SEND_TIMEOUT, manager.TRANSPORT_RETRY_SECONDS = 2, 1000
    post(manager, "one", posted)
    before = MsgLog.get()
    with queue_worker(manager, error), pytest.raises(PictureFillError):
        fill(handler, "one")
    assert [call[0] for call in manager.transport.calls] == ["edit_message_media"]
    assert not manager._outbound_queue.has_queued_calls()
    assert MsgLog.get().__data__ == before.__data__


def test_fill_whose_wait_ends_while_it_is_sent_does_not_stop_other_messages(runtime):
    manager = runtime
    handler = processor(manager)
    manager.BLOCKING_SEND_TIMEOUT = 2
    post(manager, "one", MsgType.Image)
    wait_ended = threading.Event()
    with queue_worker(manager, None, BadRequest("Message is not modified: specified new message content")):
        edit = manager.transport.edit_message_media

        def slow_edit(media, chat_id, message_id, **_):
            wait_ended.wait(10)
            return edit(media, chat_id, message_id)

        manager.transport.edit_message_media = slow_edit
        with pytest.raises(PictureFillError, match="timed out"):
            fill(handler, "one")
        wait_ended.set()
        _, live = manager._enqueue_requests([QueueRequest("send_message", (), {"chat_id": -100, "text": "live"})])
        live.result(timeout=5)
        fill(handler, "one")
    assert [call[0] for call in manager.transport.calls] == ["edit_message_media", "send_message", "edit_message_media"]
    assert MsgLog.get().media_type == "Photo"


@pytest.mark.parametrize("posted", [MsgType.Text, MsgType.Image])
@pytest.mark.parametrize("kind, shown", [(MsgType.Image, "Photo"), (MsgType.Animation, "Animation")])
def test_fill_that_the_message_has_already_is_recorded_and_sends_nothing(runtime, posted, kind, shown):
    manager = runtime
    handler = processor(manager)
    manager.TRANSPORT_RETRY_SECONDS = 0
    post(manager, "one", posted)
    gif = Path(__file__).parent.parent / "mocks" / "animation_0.gif"
    with queue_worker(manager, TimedOut(), BadRequest("Message is not modified: specified new message content")):
        fill(handler, "one", kind, gif)
    assert [call[0] for call in manager.transport.calls] == ["edit_message_media"] * 2
    row = MsgLog.get()
    assert (row.msg_type, row.media_type, row.file_id, row.sender_bot_id) == (kind.name, shown, None, None)
    assert MsgLog.select().count() == 1


@pytest.mark.parametrize("posted", [MsgType.Text, MsgType.Image])
def test_fill_goes_after_a_message_that_waits_for_the_chat(runtime, posted):
    manager = runtime
    handler = processor(manager)
    post(manager, "one", posted)
    manager._enqueue_requests([QueueRequest("send_message", (), {"chat_id": -100, "text": "live"})])
    with queue_worker(manager, None, rows=2):
        fill(handler, "one")
    assert [call[0] for call in manager.transport.calls] == ["send_message", "edit_message_media"]


@pytest.mark.parametrize("case", ["idle", "restart"])
def test_text_after_a_photo_starts_its_own_message_when_it_cannot_join(runtime, make_queue, case):
    manager = runtime
    handler = processor(manager)
    if case == "idle":
        manager.channel.flag.config["text_aggregation_idle_seconds"] = 0

    def before_text():
        complete(manager)
        if case == "restart":
            restart(manager, make_queue=make_queue)

    assert photo_then_text(manager, handler, before_text=before_text) == ["send_photo", "send_message"]
    photo, message = MsgLog.select().order_by(MsgLog.master_msg_id)
    assert photo.aggregate is None and photo.media_type == "Photo"
    assert [child["source_id"] for child in message.aggregate["children"]] == ["text"]


def send_images(manager, handler, *images, drain=True):
    """Send ``(uid, author, file[, reply_target])`` images with no text and return the Telegram calls."""
    def send_animation(chat_id, animation, caption=None, **kwargs):
        manager.transport.calls.append(("send_animation", chat_id, caption, kwargs))
        message = Message(len(manager.transport.messages) + 1, datetime.datetime.now().astimezone(),
                          Chat(chat_id, "supergroup"), caption=caption,
                          animation=Animation("gif-file", "gif-unique", 1, 1, 1))
        manager.transport.messages[message.message_id] = message
        return message

    manager.transport.send_animation = send_animation
    handler.get_slave_msg_dest = lambda msg: (f"{msg.author.name}:", (-100, None))
    for uid, author, file, *target in images:
        image = source(uid, "", author)
        image.target = target[0] if target else None
        image.type = MsgType.Animation if file.endswith(".gif") else MsgType.Image
        image.mime = "image/gif" if file.endswith(".gif") else "image/png"
        image.path = Path(__file__).parent.parent / "mocks" / file
        image.file = image.path.open("rb")
        image.chat.members.append(image.author)
        handler.send_message(image)
        assert image.file.closed
    while drain and manager._outbound_queue.has_waiting_rows():
        complete(manager)
    return [call[0] for call in manager.transport.calls]


def test_a_repeated_gif_is_sent_once_with_a_line_per_repeat(runtime):
    manager = runtime
    manager.channel.flag.config["text_aggregation"] = True
    handler = processor(manager)
    calls = send_images(manager, handler, ("gif", "Alice", "animation_0.gif"), ("again", "Bob", "animation_0.gif"),
                        ("third", "Carol", "animation_0.gif"))
    assert calls == ["send_animation", "send_message"]
    assert manager.transport.calls[0][2].startswith("Alice:")
    bob, carol = manager.transport.calls[1][2].split("\n(+1)\n\n")
    assert bob.startswith("Bob: <code>") and carol.startswith("Carol: <code>") and carol.endswith("\n(+1)")
    remove(handler, "again")
    complete(manager)
    assert manager.transport.calls[2][0] == "edit_message_text"
    assert "\n<s>(+1)</s>\n\nCarol: " in manager.transport.calls[2][2]


def test_a_repeated_image_that_replies_to_a_message_is_sent_on_its_own(runtime):
    manager = runtime
    manager.channel.flag.config["text_aggregation"] = True
    handler = processor(manager)
    calls = send_images(manager, handler, ("gif", "Alice", "animation_0.gif"),
                        ("reply", "Bob", "animation_0.gif", source("quoted")))
    assert calls == ["send_animation", "send_animation"]


@pytest.mark.parametrize("target_sender, other_sender", [("10", None), (None, "10")])
def test_an_image_reply_goes_through_the_bot_that_sent_its_target_even_after_a_restart(
        runtime, make_queue, target_sender, other_sender):
    manager, handler = runtime, processor(runtime)
    manager.sender_id = target_sender
    send_images(manager, handler, ("quoted", "Alice", "A.png"))
    manager.sender_id = other_sender
    send_images(manager, handler, ("reply", "Bob", "A.png", source("quoted")), drain=False)
    restart(manager, make_queue=make_queue)
    complete(manager)
    kwargs = manager.transport.calls[-1][3]
    assert kwargs["reply_to_message_id"] == 1 and kwargs["allow_sending_without_reply"]
    assert MsgLog.get(MsgLog.slave_message_id == "reply").sender_bot_id == target_sender


def test_a_copy_of_a_gif_that_never_arrived_is_sent_as_a_gif(runtime):
    manager = runtime
    manager.channel.flag.config["text_aggregation"] = True
    handler = processor(manager)
    send_images(manager, handler, ("gif", "Alice", "animation_0.gif"), ("again", "Bob", "animation_0.gif"), drain=False)
    with patch.object(manager, "materialize_queued_aggregation", side_effect=MissingQueuedExternalMediaError("gone")):
        manager._outbound_scheduler.dispatch_once()  # The GIF's queued file is gone: it is dropped unsent.
    assert send_images(manager, handler, ("third", "Carol", "animation_0.gif")) == ["send_message", "send_animation"]


@pytest.mark.parametrize("second, flags, expected", [
    ("A.png", {}, ["send_photo", "edit_message_caption"]),
    ("B.png", {}, ["send_photo", "send_photo"]),
    ("A.png", {"text_aggregation_idle_seconds": 0}, ["send_photo", "send_photo"]),
    ("A.png", {"text_aggregation": False}, ["send_photo", "send_photo"]),
])
def test_a_repeated_photo_joins_the_caption_only_while_its_run_is_open(runtime, second, flags, expected):
    manager = runtime
    manager.channel.flag.config.update({"text_aggregation": True, **flags})
    handler = processor(manager)
    assert send_images(manager, handler, ("photo", "Alice", "A.png"), ("again", "Bob", second)) == expected
    if expected[1] == "edit_message_caption":
        assert manager.transport.calls[1][2].endswith("\n(+1)")


def drain(manager):
    while manager._outbound_queue.has_waiting_rows():
        complete(manager)


def send_private_text(manager, handler, uid, text="hello"):
    message = source(uid, text)
    message.chat = PrivateChat(module_id="tests.source", uid="alice", name="Alice")
    message.author = message.chat.other
    handler.send_message(message)


def send_picture(manager, handler, uid, author="Alice", vendor_specific=None):
    message = source(uid, "", author)
    message.type, message.mime, message.vendor_specific = MsgType.Image, "image/png", vendor_specific
    message.path = Path(__file__).parent.parent / "mocks" / "A.png"
    message.chat.members.append(message.author)
    with message.path.open("rb") as message.file:
        handler.send_message(message)


def send_sticker(manager, handler, uid):
    def send(chat_id, sticker, **kwargs):
        manager.transport.calls.append(("send_sticker", chat_id, sticker, kwargs))
        return Message(len(manager.transport.calls), datetime.datetime.now().astimezone(), Chat(chat_id, "supergroup"),
                       sticker=Sticker(sticker, "unique", 512, 512, False, False, "regular"))

    manager.transport.send_sticker = send
    manager.channel.qq_stickers = SimpleNamespace(sticker=lambda file, name, shop_id: "file-id")
    send_picture(manager, handler, uid, vendor_specific={VENDOR_KEY: True})


def start_join_request(manager, handler, flag):
    """Send a message with buttons; send_message returns only once it is delivered."""
    manager.channel.commands = SimpleNamespace(register_command=lambda *args: None)
    message = source("group_1_notification", "Bob wants to join the group")
    message.commands = MessageCommands([MessageCommand("Accept", "process_group_request", kwargs={"flag": flag})])
    message.chat.members.append(message.author)
    sending = threading.Thread(target=handler.send_message, args=(message,), daemon=True)
    sending.start()
    return sending


def finish(manager, sending):
    while sending.is_alive():
        drain(manager)
        sending.join(0.02)


@pytest.mark.parametrize("aggregation", [True, False])
@pytest.mark.parametrize("state", ["sent", "queued"])
@pytest.mark.parametrize("send", [send_picture, send_sticker, send_private_text])
def test_a_message_delivered_again_after_a_restart_is_sent_once(runtime, make_queue, send, state, aggregation):
    manager = runtime
    manager.channel.flag.config["text_aggregation"] = aggregation
    send(manager, processor(manager), "one")
    if state == "sent":
        drain(manager)
    restart(manager, make_queue=make_queue)
    handler = processor(manager)
    send(manager, handler, "one")
    drain(manager)
    assert len(manager.transport.calls) == 1
    send(manager, handler, "two")
    drain(manager)
    assert len(manager.transport.calls) == 2


@pytest.mark.parametrize("logged_after, new", [
    (datetime.timedelta(days=-250), True),  # the row is of an older message with this ID
    (datetime.timedelta(seconds=2), False),
    (datetime.timedelta(seconds=-2), False),  # the clock here is behind the one of the remote chat
])
@pytest.mark.parametrize("send", [send_picture, send_sticker, send_private_text])
def test_only_a_message_sent_long_after_the_logged_one_with_its_id_is_new(runtime, make_queue, send, logged_after, new):
    manager = runtime
    sent = datetime.datetime.now() - datetime.timedelta(days=5)
    send(manager, processor(manager), "one")
    drain(manager)
    MsgLog.update(time=sent + logged_after).execute()
    for _ in range(2):
        restart(manager, make_queue=make_queue)
        handler = processor(manager)

        def send_dated(message, send_message=handler.send_message):
            message.vendor_specific = {**(message.vendor_specific or {}),
                                       SlaveMessageProcessor.SENT_TIME_VENDOR_KEY: int(sent.timestamp())}
            send_message(message)

        handler.send_message = send_dated
        send(manager, handler, "one")
        drain(manager)
    assert len(manager.transport.calls) == (2 if new else 1)


@pytest.mark.parametrize("state", ["sent", "queued"])
def test_a_repeated_picture_delivered_again_after_a_restart_stays_one_line(runtime, make_queue, state):
    manager = runtime
    manager.channel.flag.config["text_aggregation"] = True
    handler = processor(manager)
    send_picture(manager, handler, "photo")
    send_picture(manager, handler, "again", "Bob")
    if state == "sent":
        drain(manager)
    restart(manager, make_queue=make_queue)
    send_picture(manager, processor(manager), "again", "Bob")
    drain(manager)
    assert [call[0] for call in manager.transport.calls].count("send_photo") == 1


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("send, failure, text_after", [
    (send_picture, "refused", False), (send_picture, "no answer", False), (send_picture, "unreadable", False),
    (send_picture, "refused", True),
    (send_private_text, "refused", False), (send_private_text, "no answer", False),
])
def test_a_message_held_in_the_queue_is_sent_when_delivered_again(
        runtime, make_queue, send, failure, text_after, restarted):
    manager = runtime
    manager.channel.flag.config["text_aggregation"] = True
    handler = processor(manager)
    send(manager, handler, "one")
    queue, scheduler = manager._outbound_queue, manager._outbound_scheduler
    tried_once(queue)
    if failure == "unreadable":
        with queue.connection:
            queue.connection.execute("UPDATE outbound_queue SET payload=?", (b"unreadable",))
    fail = Mock(side_effect=BadRequest("refused") if failure == "refused" else TimedOut())
    with patch.multiple(manager.transport, send_photo=fail, send_message=fail):
        scheduler.dispatch_once()
        for submitted in scheduler.in_flight.values():
            submitted.future.exception(timeout=2)
        scheduler.harvest_completed()
    (held,), = queue.connection.execute("SELECT delivery_hold FROM outbound_queue").fetchall()
    assert held
    if text_after:
        text = source("text", "nice")
        text.chat.members.append(text.author)
        handler.send_message(text)
        drain(manager)
    if restarted:
        restart(manager, make_queue=make_queue)
        handler = processor(manager)
    for _ in range(2):
        send(manager, handler, "one")
        drain(manager)
    expected = ["send_photo" if send is send_picture else "send_message"]
    assert [call[0] for call in manager.transport.calls] == ["send_message"] * text_after + expected


def test_an_edit_of_a_message_sent_before_a_restart_goes_through(runtime, make_queue):
    manager = runtime
    manager.channel.flag.config["text_aggregation"] = False
    message = source("one", "before")
    message.chat.members.append(message.author)
    processor(manager).send_message(message)
    drain(manager)
    restart(manager, make_queue=make_queue)
    manager.edit_message_text = Mock(return_value=None)
    edit(processor(manager), "one", "after")
    assert "after" in str(manager.edit_message_text.call_args)


def test_other_messages_with_the_id_of_a_sent_one_go_through(runtime):
    manager = runtime
    handler = processor(manager)
    sent_from_telegram = source("one", "hello")
    sent_from_telegram.chat = PrivateChat(module_id="tests.source", uid="alice", name="Alice")
    sent_from_telegram.author = sent_from_telegram.chat.self
    sent_from_telegram.deliver_to = SimpleNamespace(channel_id="tests.source")
    manager.channel.db.add_or_update_message_log(
        sent_from_telegram, Message(88, datetime.datetime.now().astimezone(), Chat(-100, "supergroup"), text="hello"))
    send_private_text(manager, handler, "one")
    drain(manager)
    send_private_text(manager, handler, "one", "a later message")
    drain(manager)
    for number in (1, 2):
        article = source("push", "")
        article.type = MsgType.Link
        article.attributes = LinkAttribute(f"Article {number}", "", None, f"https://example.com/{number}")
        article.chat.members.append(article.author)
        handler.send_message(article)
        drain(manager)
    for flag in ("first request", "second request"):
        finish(manager, start_join_request(manager, handler, flag))
    assert [call[0] for call in manager.transport.calls] == ["send_message"] * 6


def test_a_join_request_queued_before_a_restart_does_not_stop_the_next_one(runtime, make_queue):
    manager = runtime
    sending = start_join_request(manager, processor(manager), "first request")
    while not manager._queued_completion_callbacks:
        sending.join(0.02)
    restart(manager, make_queue=make_queue)
    finish(manager, start_join_request(manager, processor(manager), "second request"))
    drain(manager)
    assert [call[0] for call in manager.transport.calls] == ["send_message"] * 2
