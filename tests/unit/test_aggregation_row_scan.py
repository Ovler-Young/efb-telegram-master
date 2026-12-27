"""Aggregation recovery must not read queued payloads."""

from efb_telegram_master.outbound import QueueRequest
from tests.unit.test_outbound import enqueue


def test_aggregation_rows_return_identity_without_payloads(tmp_path, make_queue):
    """Recovery reads contexts and ordering only, never the stored media."""
    from efb_telegram_master.queued_log import decode_aggregation, encode_aggregation

    queue = make_queue(tmp_path)
    context = encode_aggregation({
        "format_version": 1, "kind": "aggregate", "key": ["slave.origin", -100, None],
        "members": [], "children": [], "generation": 0, "recent": [], "last_new": 0.0,
    })
    row_id, _waiter = enqueue(queue, QueueRequest(
        "send_message", (), {"chat_id": 7, "text": "aggregated"}, context,
    ))
    plain_id, _waiter = enqueue(queue, QueueRequest("send_message", (), {"chat_id": 7, "text": "text"}))
    try:
        rows = queue.aggregation_rows()
        assert [row.id for row in rows] == [row_id]
        assert decode_aggregation(rows[0].log_context)["key"] == ["slave.origin", -100, None]
        assert rows[0].payload == b"", "aggregation recovery materialised a stored payload"
        # The payload is still intact and reachable when the row is dispatched.
        assert queue.load_queued(row_id).payload
        assert plain_id not in [row.id for row in rows]
    finally:
        queue.close()
