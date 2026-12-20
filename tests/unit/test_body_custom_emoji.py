"""Custom emoji that a slave lists inside message text."""
import re

import pytest
from ehforwarderbot import Message

from efb_telegram_master.custom_emoji import BODY_EMOJI_VENDOR_KEY
from efb_telegram_master.outbound import QueuedDeliveryResult, SenderSelection
from efb_telegram_master.slave_message import SlaveMessageProcessor
from tests.unit.test_author_emoji_header import (
    INCAPABLE_AUXILIARY,
    MAIN,
    TAG,
    FakeSender,
    author,  # noqa: F401  (fixture)
    enqueue,
    make_manager,
    make_store,
    sent_text,
    slave,  # noqa: F401  (fixture)
)
from tests.unit.test_custom_emoji import profile  # noqa: F401  (fixture)
from tests.unit.test_live_aggregate import source
from tests.unit.test_live_aggregate_runtime import complete, runtime  # noqa: F401  (fixture)
from tests.unit.test_live_aggregate_source import processor as aggregation_processor


def body_html(message):
    processor = object.__new__(SlaveMessageProcessor)
    processor.channel = None
    return processor.html_substitutions(message)


def test_listed_emoji_are_tagged_beside_mentions_and_bad_entries_stay_text(author):  # noqa: F811
    text = "hi 😀 <b> @Bob 🐱"
    message = Message(chat=author.chat, author=author, text=text, substitutions={(9, 13): author},
                      vendor_specific={BODY_EMOJI_VENDOR_KEY: [
                          (3, 4, "5001"), (14, 15, "5002"),
                          (9, 10, "5003"), (10, 11, "5003"),  # inside the mention
                          (14, 15, "5006"),  # the same range again
                          (14, 16, "5004"),  # past the end of the text
                          ("3", 4, "5005"), (0, 1, ""), "bad",
                      ]})

    assert body_html(message) == (f"hi {TAG.format('5001', '😀')} &lt;b&gt; <code>@Bob</code> "
                                  f"{TAG.format('5002', '🐱')}")


def test_single_send_falls_back_for_an_incapable_bot_and_when_cut(profile, tmp_path, author, make_queue):  # noqa: F811
    manager = make_manager(tmp_path, make_store(profile), make_queue=make_queue)
    message = Message(chat=author.chat, author=author, text="hi 🐱",
                      vendor_specific={BODY_EMOJI_VENDOR_KEY: [(3, 4, "5001")]})
    row, args, kwargs = enqueue(manager, body_html(message), "")
    assert args[1] == f"hi {TAG.format('5001', '🐱')}"

    for sender_bot_id, expected in ((MAIN.sender_bot_id, args[1]), (INCAPABLE_AUXILIARY, "hi 🐱")):
        sender = FakeSender()
        manager.execute_queued_call(row, args, kwargs, SenderSelection(sender, sender_bot_id))
        assert sent_text(sender) == expected

    long_message = Message(chat=author.chat, author=author, text="🐱" + "x" * 4096,
                           vendor_specific={BODY_EMOJI_VENDOR_KEY: [(0, 1, "5001")]})
    row, args, kwargs = enqueue(manager, body_html(long_message), "")
    sender = FakeSender()
    result = manager.execute_queued_call(row, args, kwargs, SenderSelection(sender, None))
    assert isinstance(result, QueuedDeliveryResult)
    assert "tg-emoji" not in sent_text(sender) and sent_text(sender).startswith("🐱x")
    attachment = result.supplement.kwargs["document"].decode("utf-8")
    assert "tg-emoji" not in attachment and "🐱x" in attachment


def emoji_source(uid, text, name, emoji):
    message = source(uid, text, name)
    message.vendor_specific = {BODY_EMOJI_VENDOR_KEY: emoji}
    message.chat.members.append(message.author)
    return message


@pytest.mark.parametrize("capable", [True, False])
def test_combined_message_keeps_body_emoji_through_an_edit(runtime, capable):  # noqa: F811
    manager = runtime
    manager.channel.flag.config["text_aggregation"] = True
    if not capable:
        manager._custom_emoji_auxiliary_ids = frozenset()
        manager.sender_id = INCAPABLE_AUXILIARY
    handler = aggregation_processor(manager)
    handler.get_slave_msg_dest = lambda msg: (f"{msg.author.name}:", (-100, None))
    handler.send_message(emoji_source("one", "hi 😀", "Alice", [(3, 4, "5001")]))
    handler.send_message(emoji_source("two", "yo", "Bob", []))
    complete(manager)
    edited = emoji_source("one", "🐱 again 😀", "Alice", [(0, 1, "5002"), (8, 9, "5001")])
    edited.edit = True
    handler.send_message(edited)
    complete(manager)

    (first_operation, _, first, _), (edit_operation, _, second, _) = manager.transport.calls
    assert (first_operation, edit_operation) == ("send_message", "edit_message_text")
    time = r"<code>\d\d:\d\d:\d\d</code>"
    tag_1, tag_2 = (TAG.format("5001", "😀"), TAG.format("5002", "🐱")) if capable else ("😀", "🐱")
    assert re.fullmatch(rf"Alice: {time}\nhi {re.escape(tag_1)}\n\nBob: {time}\nyo", first), first
    assert re.fullmatch(rf"Alice: {time}\n{re.escape(tag_2)} again {re.escape(tag_1)}\n\nBob: {time}\nyo",
                        second), second
