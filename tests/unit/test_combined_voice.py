"""A voice put into a combined message takes the place of a member's text and stays when the message changes."""
# ruff: noqa: F811 (the fixtures from other modules)
import io
import re

import pytest
from ehforwarderbot import MsgType

from efb_telegram_master.aggregate import member_message
from efb_telegram_master.db import MsgLog
from efb_telegram_master.msg_type import TGMsgType
from efb_telegram_master.queued_log import encode
from tests.unit.test_live_aggregate_runtime import runtime  # noqa: F401
from tests.unit.test_live_aggregate_source import drain, processor, remove
from tests.unit.test_message_parts import shown  # noqa: F401
from tests.unit.test_picture_runs import chat, post  # noqa: F401


def put_voices(runtime, line):
    """Replace every text that is ``line`` with a voice named after its message."""
    log, updates = MsgLog.get(), []
    for member in log.aggregate["children"]:
        message = member_message(member)
        if message.text == line:
            message.type, message.text = MsgType.Voice, ""
            file = runtime._outbound_queue._store_media_stream(io.BytesIO(b"sound"), f"{message.uid}.ogg")
            updates.append({**member, "snapshot": encode(message, None), "media": (TGMsgType.Voice, file),
                            "source_revision": member["source_revision"] + 1})
    runtime.live_aggregation.queue_container_update(log.master_msg_id, updates)
    drain(runtime)


@pytest.mark.parametrize("contents", [
    [("Alice", "hello"), ("Bob", "no sound"), ("Carol", "bye")],
    [("Alice", "hello"), ("Bob", "no sound"), ("Bob", "no sound"), ("Carol", "bye")],
    [("Alice", "a.png"), ("Alice", "b.png"), ("Alice", "no sound"), ("Alice", "bye")],
], ids=["one voice", "two voices of one speaker", "pictures and a voice"])
def test_a_voice_replaces_only_its_line_and_later_changes_keep_it(runtime, chat, contents):
    slave_messages = processor(runtime)
    slave_messages.get_slave_msg_dest = lambda message: (f"{message.author.name}:", (-100, None))
    for uid, (author, content) in zip("abcd", contents):
        post(slave_messages, uid, 0, content, author)
    drain(runtime)
    [before] = chat.values()
    voices = iter([f"[{uid}.ogg]" for uid, (_, content) in zip("abcd", contents) if content == "no sound"])
    expected = re.sub("(?:<br/>)?no sound(?:<br/>)?", lambda _: next(voices), before.replace("\n", "<br/>"))

    put_voices(runtime, "no sound")
    assert list(chat.values()) == [expected]
    assert not MsgLog.get().aggregate.get("caption") and not list(runtime._outbound_queue.media_dir.iterdir())

    post(slave_messages, "abcd"[len(contents) - 1], 0, "see you", contents[-1][0],
         adapt=lambda message: setattr(message, "edit", True))
    drain(runtime)
    expected = expected.replace("bye", "see you")
    assert list(chat.values()) == [expected]
    remove(slave_messages, "b")
    drain(runtime)
    assert re.findall(r"\[\w\.\w+]", chat[1]) == re.findall(r"\[\w\.\w+]", expected) and "message removed" in chat[1]
