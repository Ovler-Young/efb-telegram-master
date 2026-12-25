"""The queue reads the one payload format it writes. A row in another format is held, not sent and not dropped."""
# ruff: noqa: F811 (the fixtures from other modules)
import base64
import datetime
import io
import pickle
import re
import zlib
from concurrent.futures import ThreadPoolExecutor

import pytest
from telegram import Chat, Message

from efb_telegram_master.db import MsgLog
from efb_telegram_master.outbound import (
    OutboundQueueScheduler,
    QueueRequest,
    SenderSelection,
    SenderSelectionResult,
)
from tests.unit.test_live_aggregate_runtime import complete, runtime  # noqa: F401
from tests.unit.test_live_aggregate_source import drain
from tests.unit.test_message_parts import shown  # noqa: F401
from tests.unit.test_outbound import DurableAdapter, enqueue
from tests.unit.test_picture_runs import chat, visible  # noqa: F401
from tests.unit.test_restart_memory import message_with_group

# Until September 2026 a payload held the bytes of its files, with 1 as its first byte.
OLD_PAYLOAD = b"\x01" + pickle.dumps(((7, io.BytesIO(b"inline file")), {"caption": "old"}), protocol=5)
OLD_PAYLOAD_REASON = "Queued payload has version 1; only version 2 can be read."

# Rows and media files that commit d7668093 (December 2026) wrote: a picture, a combined message of two pictures and
# a text that is not built yet, a text with two files in it, and a text with the plain log context.
ROWS = """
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
3Luj6chj374cNrRhA89PJYHlIxL9Lxg7Poo=
"""


def insert_row(queue, chat_id, operation, payload, log_context=None, sender=None, state="queued", receipt=None):
    with queue.connection:
        queue.connection.execute(
            "INSERT INTO outbound_queue(priority,telegram_chat_id,operation,payload,created_at,log_context,"
            "required_sender_bot_id,delivery_state,completion_receipt) VALUES(0,?,?,?,1000.0,?,?,?,?)",
            (chat_id, operation, payload, log_context, sender, state, receipt))
    return queue.connection.execute("SELECT MAX(id) FROM outbound_queue").fetchone()[0]


def send_all(queue, adapter):
    with ThreadPoolExecutor(max_workers=1) as executor:
        scheduler = OutboundQueueScheduler(queue, adapter, executor, worker_count=1)
        for _ in range(10):
            scheduler.dispatch_once()
            for submitted in scheduler.in_flight.values():
                submitted.future.result(timeout=2)
            scheduler.harvest_completed()
        assert scheduler.failure is None


@pytest.mark.parametrize("sender", [None, "removed bot"])
def test_an_old_payload_is_held_and_later_rows_are_sent(tmp_path, make_queue, sender):
    class Telegram(DurableAdapter):
        def select_sender(self, row, now):
            if row.required_sender_bot_id is not None:
                return SenderSelectionResult(terminal_error_class="required_sender_unavailable")
            return super().select_sender(row, now)

    queue, adapter = make_queue(tmp_path), Telegram(reconcile=True)
    old = insert_row(queue, 7, "send_document", OLD_PAYLOAD, sender=sender)
    later, _ = enqueue(queue, QueueRequest("send_message", (), {"chat_id": 7, "text": "later"}))
    send_all(queue, adapter)
    queue.close()
    queue = make_queue(tmp_path)
    send_all(queue, adapter)
    assert adapter.calls == [(later, 7, "send_message")]
    assert queue.connection.execute("SELECT id, payload, delivery_hold, hold_reason FROM outbound_queue").fetchall() == [
        (old, OLD_PAYLOAD, "invalid_payload", OLD_PAYLOAD_REASON)]


def test_keeping_a_message_passes_over_a_deletion_in_the_old_format(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    old = insert_row(queue, 7, "delete_message", b"\x01" + pickle.dumps(((), {"chat_id": 7, "message_id": 5})))
    insert_row(queue, 7, "delete_message", queue.encode_payload((), {"chat_id": 7, "message_id": 5}))
    queue.keep_message("7.5")
    assert queue.connection.execute("SELECT id FROM outbound_queue").fetchall() == [(old,)]


def test_a_delivered_row_with_an_old_log_context_stays_and_blocks_nothing(runtime, chat):
    queue = runtime._outbound_queue
    delivered = Message(1, datetime.datetime.now().astimezone(), Chat(-100, "supergroup"), text="old")
    old = insert_row(queue, -100, "send_message", OLD_PAYLOAD, state="sent_pending",
                     log_context=b"\x01" + pickle.dumps((message_with_group(), None)),
                     receipt=runtime.encode_queued_completion_receipt(delivered, SenderSelection(None, None)))
    insert_row(queue, -100, "send_message", queue.encode_payload((), {"chat_id": -100, "text": "later"}))
    complete(runtime)
    assert list(chat.values()) == ["later"]
    assert queue.connection.execute("SELECT id, delivery_state FROM outbound_queue").fetchall() == [(old, "sent_pending")]
    assert not MsgLog.select().count()


def test_rows_of_an_earlier_version_are_sent(runtime, chat):
    queue = runtime._outbound_queue
    rows, files = pickle.loads(zlib.decompress(base64.b64decode(ROWS)))
    for name, content in files.items():
        (queue.media_dir / name).write_bytes(content)
    for operation, payload, log_context in rows:
        insert_row(queue, -100, operation, payload, log_context)
    drain(runtime)
    assert [re.sub(r"\[[^]]+]|<code>[\d:]+</code>", lambda found: "[file]" if found[0][0] == "[" else "", message)
            for message in visible(chat)] == [
        "photo c.png: Bob:\n🖼️",
        "Carol: <tg-collage>[file][file]</tg-collage><br/>Carol: <br/>words of Carol",
        "first [file]then[file]",
        "plain text",
    ]
    assert {log.slave_message_id for log in MsgLog.select()} == {"c", "d", "g"}
    assert queue.connection.execute("SELECT COUNT(*) FROM outbound_queue").fetchone()[0] == 0
    assert not list(queue.media_dir.iterdir())
