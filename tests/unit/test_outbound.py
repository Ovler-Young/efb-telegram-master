from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import io
import logging
import os
import pickle
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import Mock, patch

import pytest
from telegram import (
    InputFile,
    InputMediaAnimation,
    InputMediaAudio,
    InputMediaDocument,
    InputMediaLivePhoto,
    InputMediaPhoto,
    InputMediaVideo,
    PhotoSize,
)

from efb_telegram_master import delivery_states, queue_report
from efb_telegram_master.db_runtime import postgresql_connection
from efb_telegram_master.delivery_states import FAILED_ATTEMPTS_LIMIT, Event, RowState, classify, next_state
from efb_telegram_master.hold_send import hold as operator_hold
from efb_telegram_master.outbound import (
    _POSTGRESQL_OWNER_LOCK,
    IllegalDeliveryTransitionError,
    InvalidQueuedPayloadError,
    OutboundQueue,
    OutboundQueueScheduler,
    QueueEnqueueError,
    QueueRequest,
    RequiredSenderUnavailableError,
    SchedulerStoppedError,
    SenderSelection,
    SenderSelectionResult,
    create_postgresql_queue_tables,
)
from efb_telegram_master.queued_log import encode_aggregation
from tests.unit.test_live_aggregate import bare_manager
from tests.unit.test_queue_report import _dsn


def send_message(chat_id, text):
    return (chat_id, text)


def edit_message_text(chat_id, message_id, text):
    return (chat_id, message_id, text)


def operation(name):
    return {"send_message": send_message, "edit_message_text": edit_message_text}[name]


def media_operation(chat_id, media=None, **kwargs):
    return chat_id, media, kwargs


def edit_media_operation(media, chat_id, message_id, **kwargs):
    return media, chat_id, message_id, kwargs


def enqueue(queue, *requests):
    return queue.enqueue_many(requests, operation)


def _inserted_id(queue):
    return queue.connection.execute("SELECT MAX(id) FROM outbound_queue").fetchone()[0]


def media_bytes(value):
    if isinstance(value, InputFile):
        value = value.input_file_content
    if isinstance(value, bytes):
        return value
    position = value.tell()
    value.seek(0)
    try:
        return value.read()
    finally:
        value.seek(position)


# SQLite only: WAL mode, busy timeout and sqlite_master are SQLite features.
def test_queue_schema_wal_and_restart_retention(tmp_path):
    queue = OutboundQueue(tmp_path)
    row_id, _waiter = enqueue(queue, QueueRequest("send_message", (), {"chat_id": 12, "text": "first"}))
    assert queue.path == tmp_path / "outbound-queue.sqlite3"
    assert queue.connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert queue.connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert queue.connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'outbound_queue_destination_priority_id'"
    ).fetchone()[0]
    queue.close()

    restarted = OutboundQueue(tmp_path)
    assert [row.id for row in restarted.heads()] == [row_id]
    restarted.delete(row_id)
    restarted.close()
    assert OutboundQueue(tmp_path).heads() == []


def test_queue_removal_clamps_residence_after_wall_clock_rollback(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    enqueue(queue, QueueRequest("send_message", (), {"chat_id": 12, "text": "first"}))
    row = queue.heads()[0]
    metrics = Mock()
    queue.metrics = metrics

    with patch("efb_telegram_master.outbound.time.time", return_value=row.created_at - 1):
        queue.record_removal(row, "submitted")

    metrics.record_removal.assert_called_once_with(0, "send_message", "submitted", 0.0)


def test_destination_snapshot_limits_and_ranks_in_sql_order(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    enqueue(
        queue,
        QueueRequest("send_message", (), {"chat_id": 30, "text": "a"}),
        QueueRequest("send_message", (), {"chat_id": 30, "text": "b"}),
    )
    enqueue(
        queue,
        QueueRequest("send_message", (), {"chat_id": 20, "text": "a"}),
        QueueRequest("send_message", (), {"chat_id": 20, "text": "b"}),
    )
    enqueue(queue, QueueRequest("send_message", (), {"chat_id": 10, "text": "only"}))
    queue.connection.execute(
        "UPDATE outbound_queue SET created_at = CASE telegram_chat_id WHEN 20 THEN 90 ELSE 95 END"
    )
    queue.connection.commit()

    with patch("efb_telegram_master.outbound.time.time", return_value=100):
        assert queue.destination_snapshot(2) == [
            ("rank_1", 2, 10.0),
            ("rank_2", 2, 5.0),
        ]
        assert queue.destination_snapshot(0) == []


# SQLite only: upgrades a hand-built SQLite file from before the delivery columns.
def test_queue_adds_delivery_columns_to_existing_database(tmp_path):
    path = tmp_path / OutboundQueue.filename
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE outbound_queue (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "priority INTEGER NOT NULL, telegram_chat_id INTEGER NOT NULL, operation TEXT NOT NULL, "
        "payload BLOB NOT NULL, slave_id TEXT NULL, required_sender_bot_id TEXT NULL, "
        "created_at REAL NOT NULL)"
    )
    connection.execute(
        "INSERT INTO outbound_queue (priority, telegram_chat_id, operation, payload, created_at) "
        "VALUES (0, 9, 'send_message', X'01', 1)"
    )
    connection.commit()
    connection.close()

    queue = OutboundQueue(tmp_path)

    row = queue.heads()[0]
    assert row.delivery_state == "queued"
    assert row.log_context is None
    assert row.completion_receipt is None


def test_payload_version_round_trip_and_invalid_shapes(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    payload = queue.encode_payload((1,), {"chat_id": 2, "value": {"x": 1}})
    assert queue.decode_payload(payload) == ((1,), {"chat_id": 2, "value": {"x": 1}})
    for invalid in (b"\x02value", b"\x01not-a-pickle", b"\x01\x80\x05K\x01."):
        with pytest.raises(InvalidQueuedPayloadError):
            queue.decode_payload(invalid)
    with pytest.raises(QueueEnqueueError):
        queue.encode_payload((), {"value": threading.Lock()})


def test_media_snapshot_preserves_caller_stream_lifecycle_and_decodes_fresh_values(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    caller_stream = io.BufferedReader(io.BytesIO(b"complete media"))
    caller_stream.seek(5)

    snapshot = queue._snapshot_media_value(caller_stream)
    payload = queue.encode_payload((), {"media": snapshot})

    assert caller_stream.tell() == 5
    assert not caller_stream.closed
    caller_stream.close()

    first = queue.decode_payload(payload)[1]["media"]
    second = queue.decode_payload(payload)[1]["media"]
    assert first is not second
    assert first.input_file_content.tell() == second.input_file_content.tell() == 0
    assert first.input_file_content.read() == second.input_file_content.read() == b"complete media"


class _UnreadableStream(io.BytesIO):
    def __init__(self, content):
        super().__init__(content)
        self.seek(2)

    def read(self, size=-1):
        raise OSError("read failed")


class _UntellableStream(io.BytesIO):
    def tell(self):
        raise OSError("tell failed")


class _UnrestorableStream(io.BytesIO):
    def __init__(self, content):
        super().__init__(content)
        super().seek(2)

    def seek(self, offset, whence=0):
        if offset == 2 and whence == 0:
            raise OSError("restore failed")
        return super().seek(offset, whence)


@pytest.mark.parametrize(
    "stream_type", [_UntellableStream, _UnreadableStream, _UnrestorableStream],
    ids=["untellable", "unreadable", "unrestorable"],
)
def test_media_snapshot_classifies_stream_read_and_restore_failures(tmp_path, stream_type, make_queue):
    stream = stream_type(b"media")
    queue = make_queue(tmp_path)
    with pytest.raises(QueueEnqueueError, match="Unable to serialize queued Telegram call"):
        queue._snapshot_media_value(stream)

    assert not stream.closed


def test_media_snapshot_restores_position_after_read_failure(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    stream = _UnreadableStream(b"media")

    with pytest.raises(QueueEnqueueError):
        queue._snapshot_media_value(stream)

    assert stream.tell() == 2


def _buffered_media(content, random_access):
    if random_access:
        stream = tempfile.TemporaryFile()
        stream.write(content)
        stream.seek(0)
        return stream
    return io.BufferedReader(io.BytesIO(content))


@pytest.mark.parametrize("keyword", [False, True], ids=["positional", "keyword"])
@pytest.mark.parametrize(
    ("operation_name", "media_key", "content", "random_access"),
    [
        ("send_photo", "photo", b"small image", False),
        ("send_document", "document", b"large image", True),
        ("send_sticker", "sticker", b"sticker", False),
        ("send_document", "document", b"file", True),
        ("send_video", "video", b"video", False),
        ("send_voice", "voice", b"voice", True),
    ],
    ids=["small-image", "large-image", "sticker", "file", "video", "voice"],
)
def test_initial_send_media_streams_enqueue_as_inline_version_one_snapshots(
    tmp_path, operation_name, media_key, content, random_access, keyword, make_queue
):
    queue = make_queue(tmp_path)
    caller_stream = _buffered_media(content, random_access)
    caller_stream.seek(2)
    args = () if keyword else (100, caller_stream)
    kwargs = {
        "disable_notification": True,
        **({"chat_id": 100, media_key: caller_stream} if keyword else {}),
    }

    queue.enqueue_many(
        [QueueRequest(operation_name, args, kwargs)],
        lambda _name: media_operation,
    )

    assert caller_stream.tell() == 2
    assert not caller_stream.closed
    caller_stream.close()
    row = queue.heads()[0]
    decoded_args, decoded_kwargs = queue.decode_payload(row.payload)
    decoded_media = decoded_kwargs[media_key] if keyword else decoded_args[1]
    assert row.payload[0] == 2
    assert media_bytes(decoded_media) == content
    assert decoded_kwargs["disable_notification"] is True


def test_direct_media_normalization_failure_and_non_media_stream_commit_zero_rows(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    requests = [
        QueueRequest("send_photo", (100, _UnreadableStream(b"photo")), {}),
        QueueRequest("send_message", (100, io.BufferedReader(io.BytesIO(b"not text"))), {}),
    ]

    for request in requests:
        resolver = (lambda _name: media_operation) if request.operation == "send_photo" else operation
        with pytest.raises(QueueEnqueueError, match="Unable to serialize queued Telegram call"):
            queue.enqueue_many([request], resolver)

    assert queue.connection.execute("SELECT COUNT(*) FROM outbound_queue").fetchone()[0] == 0
    for request in requests:
        request.args[1].close()


def _open_input_file(content, filename):
    stream = io.BufferedReader(io.BytesIO(content))
    stream.seek(1)
    return InputFile(stream, filename=filename, attach=True, read_file_handle=False), stream


def test_thumbnail_keyword_enqueues_an_inline_snapshot(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    thumbnail = io.BufferedReader(io.BytesIO(b"thumbnail"))
    thumbnail.seek(3)

    queue.enqueue_many(
        [QueueRequest("send_document", (100, b"document"), {"thumbnail": thumbnail})],
        lambda _name: media_operation,
    )

    assert thumbnail.tell() == 3
    thumbnail.close()
    decoded_thumbnail = queue.decode_payload(queue.heads()[0].payload)[1]["thumbnail"]
    assert media_bytes(decoded_thumbnail) == b"thumbnail"


@pytest.mark.parametrize(
    ("kind", "expected_filename"),
    [
        ("stream", "stream-cover.jpg"),
        ("bytes", None),
        ("input-file", "input-cover.jpg"),
        ("local-string", "string-cover.jpg"),
        ("local-path", "path-cover.jpg"),
    ],
)
def test_video_cover_enqueues_an_inline_version_one_snapshot(
    tmp_path, kind, expected_filename, make_queue
):
    queue = make_queue(tmp_path)
    content = f"{kind} cover".encode()
    source = None
    local_path = None
    if kind == "stream":
        local_path = tmp_path / expected_filename
        local_path.write_bytes(content)
        source = local_path.open("rb")
        source.seek(2)
        cover = source
    elif kind == "bytes":
        cover = content
    elif kind == "input-file":
        cover = InputFile(content, filename=expected_filename)
    else:
        local_path = tmp_path / expected_filename
        local_path.write_bytes(content)
        cover = str(local_path) if kind == "local-string" else local_path

    queue.enqueue_many(
        [QueueRequest(
            "send_video",
            (100, b"video"),
            {"cover": cover, "disable_notification": True},
        )],
        lambda _name: media_operation,
    )

    if source is not None:
        assert source.tell() == 2
        assert not source.closed
        source.close()
    if local_path is not None:
        local_path.unlink()
    row = queue.heads()[0]
    decoded_cover = queue.decode_payload(row.payload)[1]["cover"]
    assert row.payload[0] == 2
    assert queue.connection.execute("SELECT COUNT(*) FROM outbound_queue").fetchone()[0] == 1
    assert media_bytes(decoded_cover) == content
    if isinstance(decoded_cover, InputFile):
        assert decoded_cover.filename == (expected_filename or "file")
    else:
        assert getattr(decoded_cover, "name", None) == expected_filename


def test_malformed_video_cover_commits_zero_rows(tmp_path, make_queue):
    queue = make_queue(tmp_path)

    with pytest.raises(QueueEnqueueError, match="Unable to serialize queued Telegram call"):
        queue.enqueue_many(
            [QueueRequest("send_video", (100, b"video"), {"cover": object()})],
            lambda _name: media_operation,
        )

    assert queue.connection.execute("SELECT COUNT(*) FROM outbound_queue").fetchone()[0] == 0


@pytest.mark.parametrize("keyword", [False, True], ids=["positional", "keyword"])
@pytest.mark.parametrize(
    ("media_type", "content", "filename"),
    [
        (InputMediaPhoto, b"edited photo", "edited.jpg"),
        (InputMediaDocument, b"edited document", "edited.bin"),
        (InputMediaVideo, b"edited video", "edited.mp4"),
    ],
    ids=["photo", "document", "video"],
)
def test_edit_media_snapshots_nested_input_file_and_attach_name(
    tmp_path, keyword, media_type, content, filename, make_queue
):
    queue = make_queue(tmp_path)
    uploaded, source = _open_input_file(content, filename)
    media = media_type(uploaded, caption="caption")
    attach_name = uploaded.attach_name
    args = () if keyword else (media, 100, 7)
    kwargs = {"media": media, "chat_id": 100, "message_id": 7} if keyword else {}
    kwargs["_required_sender_bot_id"] = "__main__"

    queue.enqueue_many(
        [QueueRequest("edit_message_media", args, kwargs)],
        lambda _name: edit_media_operation,
    )

    assert source.tell() == 1
    source.close()
    decoded_args, decoded_kwargs = queue.decode_payload(queue.heads()[0].payload)
    decoded = decoded_kwargs["media"] if keyword else decoded_args[0]
    assert decoded.caption == "caption"
    assert decoded.media.attach_name == attach_name
    assert media_bytes(decoded.media) == content


@pytest.mark.parametrize("keyword", [False, True], ids=["positional", "keyword"])
def test_media_group_snapshots_nested_files_thumbnails_and_attach_names(tmp_path, keyword, make_queue):
    queue = make_queue(tmp_path)
    photo, photo_source = _open_input_file(b"photo", "photo.jpg")
    video, video_source = _open_input_file(b"video", "video.mp4")
    thumbnail, thumbnail_source = _open_input_file(b"thumb", "thumb.jpg")
    media = [InputMediaPhoto(photo), InputMediaVideo(video, thumbnail=thumbnail)]
    attach_names = (photo.attach_name, video.attach_name, thumbnail.attach_name)
    args = () if keyword else (100, media)
    kwargs = {"disable_notification": True}
    if keyword:
        kwargs.update(chat_id=100, media=media)

    queue.enqueue_many(
        [QueueRequest("send_media_group", args, kwargs)],
        lambda _name: media_operation,
    )

    assert [stream.tell() for stream in (photo_source, video_source, thumbnail_source)] == [1, 1, 1]
    for stream in (photo_source, video_source, thumbnail_source):
        stream.close()
    decoded_args, decoded_kwargs = queue.decode_payload(queue.heads()[0].payload)
    decoded = decoded_kwargs["media"] if keyword else decoded_args[1]
    assert decoded_kwargs["disable_notification"] is True
    assert (decoded[0].media.attach_name, decoded[1].media.attach_name,
            decoded[1].thumbnail.attach_name) == attach_names
    assert (
        media_bytes(decoded[0].media),
        media_bytes(decoded[1].media),
        media_bytes(decoded[1].thumbnail),
    ) == (b"photo", b"video", b"thumb")


@pytest.mark.parametrize(
    ("media_type", "attachment_fields"),
    [
        (InputMediaAudio, ("media", "thumbnail")),
        (InputMediaDocument, ("media", "thumbnail")),
        (InputMediaPhoto, ("media",)),
        (InputMediaVideo, ("media", "thumbnail", "cover")),
        (InputMediaLivePhoto, ("media", "photo")),
    ],
    ids=["audio", "document", "photo", "video", "live-photo"],
)
def test_media_group_accepts_exact_supported_subtypes_and_normalizes_upload_fields(
    tmp_path, media_type, attachment_fields, make_queue
):
    uploads = {}
    sources = []
    expected = {}
    for field in attachment_fields:
        content = f"{media_type.__name__} {field}".encode()
        filename = f"{media_type.__name__}-{field}.bin"
        upload, source = _open_input_file(content, filename)
        uploads[field] = upload
        sources.append(source)
        expected[field] = (content, filename, upload.attach_name)
    constructor_kwargs = {
        field: uploads[field] for field in attachment_fields if field != "media"
    }
    media = media_type(
        uploads["media"], caption="preserved caption", **constructor_kwargs
    )
    queue = make_queue(tmp_path)

    queue.enqueue_many(
        [QueueRequest(
            "send_media_group",
            (100, [media]),
            {"disable_notification": True, "protect_content": True},
        )],
        lambda _name: media_operation,
    )

    assert [source.tell() for source in sources] == [1] * len(sources)
    assert all(not source.closed for source in sources)
    for source in sources:
        source.close()
    decoded_args, decoded_kwargs = queue.decode_payload(queue.heads()[0].payload)
    decoded = decoded_args[1][0]
    assert type(decoded) is media_type
    assert decoded.caption == "preserved caption"
    assert decoded_kwargs == {"disable_notification": True, "protect_content": True}
    for field, (content, filename, attach_name) in expected.items():
        delivered = getattr(decoded, field)
        assert media_bytes(delivered) == content
        assert delivered.filename == filename
        assert delivered.attach_name == attach_name


def test_media_group_rejects_input_media_animation_before_insert(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    animation = InputMediaAnimation(
        InputFile(b"animation", filename="animation.gif", attach=True)
    )

    with pytest.raises(QueueEnqueueError, match="Unable to serialize queued Telegram call"):
        queue.enqueue_many(
            [QueueRequest("send_media_group", (100, [animation]), {})],
            lambda _name: media_operation,
        )

    assert queue.connection.execute("SELECT COUNT(*) FROM outbound_queue").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("kind", "expected_filename"),
    [
        ("explicit", "explicit.bin"),
        ("input-file", "input.bin"),
        ("local-basename", "local.bin"),
        ("none", None),
    ],
)
def test_nested_input_media_preserves_bytes_filename_precedence_and_attachment_link(
    tmp_path, kind, expected_filename, make_queue
):
    content = f"nested {kind}".encode()
    expected_attach_name = None
    local_path = None
    if kind == "explicit":
        media = InputMediaDocument(
            io.BufferedReader(io.BytesIO(content)), filename=expected_filename
        )
        expected_attach_name = media.media.attach_name
    elif kind == "input-file":
        upload = InputFile(content, filename=expected_filename, attach=True)
        expected_attach_name = upload.attach_name
        media = InputMediaDocument(upload)
    elif kind == "local-basename":
        local_path = tmp_path / expected_filename
        local_path.write_bytes(content)
        media = InputMediaDocument(local_path)
    else:
        media = InputMediaDocument("placeholder")
        object.__setattr__(media, "media", io.BufferedReader(io.BytesIO(content)))
    queue = make_queue(tmp_path)

    queue.enqueue_many(
        [QueueRequest("send_media_group", (100, [media]), {})],
        lambda _name: media_operation,
    )

    if local_path is not None:
        local_path.unlink()
    delivered = queue.decode_payload(queue.heads()[0].payload)[0][1][0].media
    if isinstance(delivered, InputFile):
        assert media_bytes(delivered) == content
        assert delivered.filename == (expected_filename or "file")
        assert delivered.attach_name == expected_attach_name
    else:
        assert media_bytes(delivered) == content
        assert getattr(delivered, "name", None) == expected_filename


def test_nested_local_media_read_failure_commits_zero_rows(tmp_path, monkeypatch, make_queue):
    local_path = tmp_path / "nested-unreadable.bin"
    local_path.write_bytes(b"nested media")
    media = InputMediaDocument(local_path)
    queue = make_queue(tmp_path)

    def failing_open(_path, *_args, **_kwargs):
        raise OSError("nested read failed")

    monkeypatch.setattr(Path, "open", failing_open)
    with pytest.raises(QueueEnqueueError, match="Unable to serialize queued Telegram call"):
        queue.enqueue_many(
            [QueueRequest("send_media_group", (100, [media]), {})],
            lambda _name: media_operation,
        )

    assert queue.connection.execute("SELECT COUNT(*) FROM outbound_queue").fetchone()[0] == 0


def test_inline_media_snapshot_reconstructs_after_queue_reopen(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    source = io.BufferedReader(io.BytesIO(b"reopened media"))
    row_id, _waiter = queue.enqueue_many(
        [QueueRequest("send_document", (100, source), {})],
        lambda _name: media_operation,
    )
    persisted_payload = queue.heads()[0].payload
    source.close()
    queue.close()

    reopened = make_queue(tmp_path)
    row = reopened.heads()[0]
    media = reopened.decode_payload(row.payload)[0][1]
    assert row.id == row_id
    assert row.payload == persisted_payload
    assert media_bytes(media) == b"reopened media"
    reopened.close()


def test_set_chat_photo_snapshots_an_open_file_before_persistence(tmp_path, make_queue):
    def set_chat_photo(chat_id, photo):
        return True

    queue = make_queue(tmp_path)
    photo = io.BufferedReader(io.BytesIO(b"chat photo"))
    row_id, _waiter = queue.enqueue_many(
        [QueueRequest("set_chat_photo", (100, photo), {"_send_mode": "blocking"})],
        lambda _name: set_chat_photo,
    )
    photo.close()

    row = queue.heads()[0]
    restored_photo = queue.decode_payload(row.payload)[0][1]
    assert row.id == row_id
    assert media_bytes(restored_photo) == b"chat photo"


@pytest.mark.parametrize("input_kind", ["string", "path"])
@pytest.mark.parametrize("after_enqueue", ["mutate", "move", "delete"])
def test_local_file_media_is_owned_inline_after_enqueue_and_reopen(
    tmp_path, input_kind, after_enqueue, make_queue
):
    source_path = tmp_path / f"{input_kind}-{after_enqueue}.bin"
    original_content = f"original {input_kind} {after_enqueue}".encode()
    source_path.write_bytes(original_content)
    media = str(source_path) if input_kind == "string" else source_path
    queue = make_queue(tmp_path)

    row_id, _waiter = queue.enqueue_many(
        [QueueRequest("send_document", (100, media), {})],
        lambda _name: media_operation,
    )

    if after_enqueue == "mutate":
        source_path.write_bytes(b"mutated")
        source_path.unlink()
    elif after_enqueue == "move":
        moved_path = tmp_path / "moved.bin"
        source_path.rename(moved_path)
        moved_path.unlink()
    else:
        source_path.unlink()
    queue.close()
    reopened = make_queue(tmp_path)
    row = reopened.heads()[0]
    decoded_media = reopened.decode_payload(row.payload)[0][1]
    assert row.id == row_id
    assert len(row.payload) < 4096
    assert media_bytes(decoded_media) == original_content
    assert decoded_media.filename == source_path.name
    assert len(list(reopened.media_dir.iterdir())) == 1
    reopened.delete(row_id)
    assert list(reopened.media_dir.iterdir()) == []
    reopened.close()


def test_corrupt_live_v2_payload_preserves_all_sidecars_during_orphan_scan(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    orphan = queue.media_dir / "media-unknown.bin"
    orphan.write_bytes(b"must preserve")
    with queue.connection:
        queue.connection.execute(
            "INSERT INTO outbound_queue(priority,telegram_chat_id,operation,payload,created_at) "
            "VALUES(0,1,'send_message',?,0)",
            (b"\x02not-a-pickle",),
        )
    queue.close()

    reopened = make_queue(tmp_path)
    try:
        assert orphan.read_bytes() == b"must preserve"
    finally:
        reopened.close()


def test_orphan_sidecar_is_removed_on_restart_while_live_sidecar_is_preserved(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    live_id, _waiter = queue.enqueue_many(
        [QueueRequest("send_document", (100, io.BytesIO(b"live")), {})],
        lambda _name: media_operation,
    )
    live_files = {path.name for path in queue.media_dir.iterdir()}
    assert len(live_files) == 1
    orphan = queue.media_dir / "media-orphan.bin"
    orphan.write_bytes(b"orphan")
    queue.close()

    reopened = make_queue(tmp_path)
    try:
        assert not orphan.exists()
        assert {path.name for path in reopened.media_dir.iterdir()} == live_files
        assert reopened.heads()[0].id == live_id
    finally:
        reopened.close()


@pytest.mark.parametrize("cleanup_path_kind", ["absolute", "relative"])
def test_local_tdlib_file_uri_stays_out_of_sqlite_and_is_cleaned_after_row_delete(
    tmp_path, monkeypatch, cleanup_path_kind, make_queue
):
    source_path = tmp_path / "tdlib-large.bin"
    with source_path.open("wb") as source:
        source.truncate(381_320_453)
    queue = make_queue(tmp_path)
    uri = source_path.as_uri()
    cleanup_path = str(source_path)
    if cleanup_path_kind == "relative":
        monkeypatch.chdir(tmp_path)
        cleanup_path = source_path.name

    row_id, _waiter = queue.enqueue_many(
        [QueueRequest(
            "send_document",
            (100, uri),
            {},
            cleanup_files=(cleanup_path,),
        )],
        lambda _name: media_operation,
    )

    row = queue.heads()[0]
    assert row.id == row_id
    assert len(row.payload) < 4096
    assert source_path.exists()
    assert queue.decode_payload(row.payload)[0][1] == uri

    queue.delete(row_id)
    assert not source_path.exists()


@pytest.mark.parametrize(
    "remote_value",
    [
        "http://example.com/media.bin",
        "https://example.com/media.bin",
        "BQACAgQAAxkBAAIBQ2telegram-file-id",
    ],
    ids=["http-url", "https-url", "telegram-file-id"],
)
def test_remote_string_media_stays_opaque(remote_value, tmp_path, make_queue):
    queue = make_queue(tmp_path)

    queue.enqueue_many(
        [QueueRequest("send_document", (100, remote_value), {})],
        lambda _name: media_operation,
    )

    decoded_media = queue.decode_payload(queue.heads()[0].payload)[0][1]
    assert decoded_media == remote_value


@pytest.mark.parametrize("failure", ["open", "read"])
def test_local_file_media_failure_commits_zero_rows(tmp_path, monkeypatch, failure, make_queue):
    source_path = tmp_path / "unreadable.bin"
    source_path.write_bytes(b"media")
    original_open = Path.open

    def failing_open(path, *args, **kwargs):
        if path == source_path:
            if failure == "open":
                raise OSError("open failed")
            return _UnreadableStream(b"media")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", failing_open)
    queue = make_queue(tmp_path)

    with pytest.raises(QueueEnqueueError, match="Unable to serialize queued Telegram call"):
        queue.enqueue_many(
            [QueueRequest("send_document", (100, source_path), {})],
            lambda _name: media_operation,
        )

    assert queue.connection.execute("SELECT COUNT(*) FROM outbound_queue").fetchone()[0] == 0


@pytest.mark.parametrize(
    "queue_request",
    [
        QueueRequest("send_photo", (100, object()), {}),
        QueueRequest("send_document", (100, b"document"), {"thumbnail": object()}),
        QueueRequest("send_media_group", (100, [object()]), {}),
    ],
    ids=["direct", "thumbnail", "media-group"],
)
def test_unsupported_media_values_commit_zero_rows(tmp_path, queue_request, make_queue):
    queue = make_queue(tmp_path)

    with pytest.raises(QueueEnqueueError, match="Unable to serialize queued Telegram call"):
        queue.enqueue_many([queue_request], lambda _name: media_operation)

    assert queue.connection.execute("SELECT COUNT(*) FROM outbound_queue").fetchone()[0] == 0


@pytest.mark.parametrize("operation_name", ["edit_message_media", "send_media_group"])
@pytest.mark.parametrize("field", ["media", "thumbnail"])
def test_unsupported_nested_media_values_commit_zero_rows(tmp_path, operation_name, field, make_queue):
    queue = make_queue(tmp_path)
    nested = (
        InputMediaPhoto(object())
        if field == "media"
        else InputMediaVideo("video-id", thumbnail=object())
    )
    if operation_name == "edit_message_media":
        request = QueueRequest(
            operation_name, (nested, 100, 7), {"_required_sender_bot_id": "__main__"}
        )
        resolved_operation = edit_media_operation
    else:
        request = QueueRequest(operation_name, (100, [InputMediaPhoto("photo-id"), nested]), {})
        resolved_operation = media_operation

    with pytest.raises(QueueEnqueueError, match="Unable to serialize queued Telegram call"):
        queue.enqueue_many([request], lambda _name: resolved_operation)

    assert queue.connection.execute("SELECT COUNT(*) FROM outbound_queue").fetchone()[0] == 0


def test_nested_media_accepts_file_ids_urls_bytes_and_matching_telegram_objects(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    photo_size = PhotoSize("photo-size-id", "unique-id", 10, 10)
    telegram_media = InputMediaPhoto("placeholder")
    object.__setattr__(telegram_media, "media", photo_size)
    media = [
        InputMediaPhoto("photo-id"),
        InputMediaPhoto("https://example.com/photo.jpg"),
        InputMediaPhoto(b"photo-bytes"),
        telegram_media,
    ]

    queue.enqueue_many(
        [QueueRequest("send_media_group", (100, media), {})],
        lambda _name: media_operation,
    )

    decoded = queue.decode_payload(queue.heads()[0].payload)[0][1]
    assert decoded[0].media == "photo-id"
    assert decoded[1].media == "https://example.com/photo.jpg"
    assert media_bytes(decoded[2].media) == b"photo-bytes"
    assert decoded[3].media == photo_size


@pytest.mark.parametrize(
    ("args", "kwargs", "valid"),
    [
        ((7, "text"), {}, True),
        ((), {"chat_id": 7, "text": "text"}, True),
        ((), {"text": "text"}, False),
        ((7,), {"chat_id": 7, "text": "text"}, False),
        ((), {"chat_id": True, "text": "text"}, False),
        ((), {"chat_id": 7.0, "text": "text"}, False),
        ((), {"chat_id": "7", "text": "text"}, False),
    ],
)
def test_chat_id_binds_after_scheduler_metadata_is_removed(tmp_path, args, kwargs, valid, make_queue):
    queue = make_queue(tmp_path)
    request = QueueRequest("send_message", args, {**kwargs, "_send_mode": "eventual"})
    if valid:
        enqueue(queue, request)
        assert queue.heads()[0].telegram_chat_id == 7
    else:
        with pytest.raises(QueueEnqueueError):
            enqueue(queue, request)


def test_internal_keys_are_validated_and_absent_from_payload(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    row_id, _waiter = enqueue(queue, QueueRequest("send_message", (), {
        "chat_id": 7, "text": "text", "_send_mode": "blocking", "_slave_id": "slave",
    }))
    row = queue.heads()[0]
    assert row.id == row_id
    assert row.priority == 1
    assert row.slave_id == "slave"
    assert queue.decode_payload(row.payload)[1] == {"chat_id": 7, "text": "text"}
    for kwargs in (
        {"chat_id": 7, "text": "x", "_send_mode": "later"},
        {"chat_id": 7, "text": "x", "_slave_id": ""},
    ):
        with pytest.raises(QueueEnqueueError):
            enqueue(queue, QueueRequest("send_message", (), kwargs))
    with pytest.raises(QueueEnqueueError):
        enqueue(queue, QueueRequest("edit_message_text", (), {
            "chat_id": 7, "message_id": 1, "text": "x"
        }))


@pytest.mark.parametrize("sender", ["__main__", "auxiliary-1"])
def test_send_message_keeps_the_bot_it_names(tmp_path, make_queue, sender):
    queue = make_queue(tmp_path)

    row_id, _waiter = enqueue(queue, QueueRequest("send_message", (), {
        "chat_id": 7,
        "text": "text",
        "_required_sender_bot_id": sender,
    }))

    row = queue.heads()[0]
    assert row.id == row_id
    assert row.required_sender_bot_id == sender
    assert queue.decode_payload(row.payload)[1] == {"chat_id": 7, "text": "text"}


def test_a_topic_cannot_name_an_auxiliary_bot(tmp_path, make_queue):
    with pytest.raises(QueueEnqueueError, match="cannot require a sender"):
        make_queue(tmp_path).enqueue_many([QueueRequest("create_forum_topic", (), {
            "chat_id": 7, "name": "topic", "_required_sender_bot_id": "auxiliary-1",
        })], lambda _: lambda chat_id, name: None)


def test_multi_call_is_atomic_ordered_and_returns_only_first_waiter(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    first, waiter = enqueue(queue,
        QueueRequest("send_message", (), {"chat_id": 7, "text": "one"}),
        QueueRequest("send_message", (), {"chat_id": 7, "text": "two"}),
    )
    assert [row.id for row in queue.heads()] == [first]
    assert list(queue.waiters) == [first]
    with pytest.raises(QueueEnqueueError):
        enqueue(queue,
            QueueRequest("send_message", (), {"chat_id": 7, "text": "one"}),
            QueueRequest("send_message", (), {"chat_id": 8, "text": "two"}),
        )
    assert len(queue.connection.execute("SELECT * FROM outbound_queue").fetchall()) == 2
    assert not waiter.done()


class CompletionDecision:
    def __init__(self, kind, retry_at=None, retry_reason=None):
        self.kind = kind
        self.retry_at = retry_at
        self.retry_reason = retry_reason


class Adapter:
    def __init__(self, block=False, acquire=True):
        self.block = block
        self.acquire = acquire
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = []

    def select_sender(self, row, now):
        return SenderSelectionResult(selection=SenderSelection(object(), None))

    def acquire_sender_limits(self, selection, telegram_chat_id):
        return self.acquire

    def execute_queued_call(self, row, args, kwargs, selection):
        self.calls.append((row.id, row.telegram_chat_id, row.operation))
        self.started.set()
        if self.block:
            self.release.wait(2)
        return row.id

    def record_queued_failure(self, row, error, selection):
        raise AssertionError(f"unexpected failure: {error}")

    def record_queued_success(self, row, result, selection):
        return CompletionDecision("success")

    def reopen_aggregation(self, row):
        pass

    def finish_discarded_delivery(self, row):
        pass

    def queued_aggregation_deadline(self, row):
        return None

    def materialize_queued_aggregation(self, row, selection):
        return row

    def encode_queued_completion_receipt(self, result, selection):
        return f"receipt:{result}:{selection.sender_bot_id}".encode()

    def reconcile_queued_delivery(self, row):
        return False


class DurableAdapter(Adapter):
    def __init__(self, reconcile: bool) -> None:
        super().__init__()
        self.reconcile = reconcile
        self.reconciled: list[int] = []

    def reconcile_queued_delivery(self, row):
        self.reconciled.append(row.id)
        return self.reconcile


def test_log_context_survives_restart_before_send(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    row_id, _waiter = enqueue(queue, QueueRequest(
        "send_message", (), {"chat_id": 7, "text": "durable"}, log_context=b"\x01context",
    ))
    queue.close()

    restarted = make_queue(tmp_path)
    adapter = DurableAdapter(reconcile=True)
    with ThreadPoolExecutor(max_workers=1) as executor:
        scheduler = OutboundQueueScheduler(restarted, adapter, executor, worker_count=1)
        scheduler.dispatch_once()
        scheduler.in_flight[row_id].future.result(timeout=1)
        scheduler.harvest_completed()

    assert adapter.calls == [(row_id, 7, "send_message")]
    assert adapter.reconciled == [row_id]
    assert restarted.heads() == []
    assert restarted.sent_pending() == []


def test_sent_pending_row_reconciles_after_restart_without_resend(tmp_path, monkeypatch, make_queue):
    monkeypatch.setattr("efb_telegram_master.outbound.time.time", lambda: 1000.0)
    queue = make_queue(tmp_path)
    row_id, waiter = enqueue(queue, QueueRequest(
        "send_message", (), {"chat_id": 7, "text": "durable"}, log_context=b"\x01context",
    ))
    first_adapter = DurableAdapter(reconcile=False)
    with ThreadPoolExecutor(max_workers=1) as executor:
        scheduler = OutboundQueueScheduler(queue, first_adapter, executor, worker_count=1)
        scheduler.dispatch_once()
        scheduler.in_flight[row_id].future.result(timeout=1)
        scheduler.harvest_completed()

    assert waiter.result(timeout=1) == row_id
    assert first_adapter.calls == [(row_id, 7, "send_message")]
    assert [row.id for row in queue.sent_pending()] == [row_id]
    queue.close()

    restarted = make_queue(tmp_path)
    second_adapter = DurableAdapter(reconcile=True)
    with ThreadPoolExecutor(max_workers=1) as executor:
        scheduler = OutboundQueueScheduler(restarted, second_adapter, executor, worker_count=1)
        scheduler.dispatch_once()
        assert second_adapter.reconciled == []  # Restart must retain the retry deadline.
        monkeypatch.setattr("efb_telegram_master.outbound.time.time", lambda: 1001.0)
        scheduler.dispatch_once()
        scheduler.dispatch_once()

    assert second_adapter.reconciled == [row_id]
    assert second_adapter.calls == []
    assert restarted.heads() == []
    assert restarted.sent_pending() == []


def test_blocking_log_context_row_survives_restart_before_send(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    row_id, _waiter = enqueue(queue, QueueRequest(
        "send_message", (),
        {"chat_id": 7, "text": "durable", "_send_mode": "blocking"},
        log_context=b"\x01context",
    ))
    queue.close()

    restarted = make_queue(tmp_path)
    adapter = DurableAdapter(reconcile=True)
    with ThreadPoolExecutor(max_workers=1) as executor:
        scheduler = OutboundQueueScheduler(restarted, adapter, executor, worker_count=1)
        scheduler.dispatch_once()
        # The blocking row stays durable while its Telegram call is in flight,
        # so a crash before the MsgLog write can still be reconciled.
        assert [row.id for row in restarted.heads()] == [row_id]
        scheduler.in_flight[row_id].future.result(timeout=1)
        scheduler.harvest_completed()

    assert adapter.calls == [(row_id, 7, "send_message")]
    assert adapter.reconciled == [row_id]
    assert restarted.heads() == []
    assert restarted.sent_pending() == []


def test_blocking_failed_reconciliation_keeps_row_for_retry(tmp_path, monkeypatch, make_queue):
    monkeypatch.setattr("efb_telegram_master.outbound.time.time", lambda: 1000.0)
    queue = make_queue(tmp_path)
    row_id, waiter = enqueue(queue, QueueRequest(
        "send_message", (),
        {"chat_id": 7, "text": "durable", "_send_mode": "blocking"},
        log_context=b"\x01context",
    ))
    adapter = DurableAdapter(reconcile=False)
    with ThreadPoolExecutor(max_workers=1) as executor:
        scheduler = OutboundQueueScheduler(queue, adapter, executor, worker_count=1)
        scheduler.dispatch_once()
        scheduler.in_flight[row_id].future.result(timeout=1)
        scheduler.harvest_completed()

        # Telegram accepted the message; a failed MsgLog write retains the row
        # for reconciliation instead of dropping the mapping.
        assert waiter.result(timeout=1) == row_id
        assert [row.id for row in queue.sent_pending()] == [row_id]
        assert queue.heads() == []

        adapter.reconcile = True
        scheduler.dispatch_once()
        assert [row.id for row in queue.sent_pending()] == [row_id]
        monkeypatch.setattr("efb_telegram_master.outbound.time.time", lambda: 1001.0)
        scheduler.dispatch_once()

    assert adapter.calls == [(row_id, 7, "send_message")]
    assert queue.sent_pending() == []
    assert queue.heads() == []


def test_blocking_terminal_failure_discards_retained_log_context_row(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    row_id, waiter = enqueue(queue, QueueRequest(
        "send_message", (),
        {"chat_id": 7, "text": "durable", "_send_mode": "blocking"},
        log_context=b"\x01context",
    ))

    class FailingAdapter(DurableAdapter):
        def execute_queued_call(self, row, args, kwargs, selection):
            raise RuntimeError("send failed")

        def record_queued_failure(self, row, error, selection):
            return CompletionDecision("terminal_failure")

    adapter = FailingAdapter(reconcile=True)
    with ThreadPoolExecutor(max_workers=1) as executor:
        scheduler = OutboundQueueScheduler(queue, adapter, executor, worker_count=1)
        scheduler.dispatch_once()
        with pytest.raises(RuntimeError, match="send failed"):
            scheduler.in_flight[row_id].future.result(timeout=1)
        scheduler.harvest_completed()

    # Nothing was sent, so the retained row must not linger for redelivery.
    assert queue.heads() == []
    assert queue.sent_pending() == []
    with pytest.raises(RuntimeError, match="send failed"):
        waiter.result(timeout=1)


def test_scheduler_prioritizes_blocking_and_never_submits_two_destination_rows(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    normal_id, _normal = enqueue(queue, QueueRequest("send_message", (), {"chat_id": 7, "text": "normal"}))
    blocking_id, _blocking = enqueue(queue, QueueRequest("send_message", (), {
        "chat_id": 7, "text": "blocking", "_send_mode": "blocking"
    }))
    adapter = Adapter(block=True)
    with ThreadPoolExecutor(max_workers=2) as executor:
        scheduler = OutboundQueueScheduler(queue, adapter, executor, worker_count=2)
        scheduler.dispatch_once()
        assert adapter.started.wait(1)
        assert adapter.calls == [(blocking_id, 7, "send_message")]
        scheduler.dispatch_once()
        assert adapter.calls == [(blocking_id, 7, "send_message")]
        adapter.release.set()
        scheduler.in_flight[blocking_id].future.result(timeout=1)
        scheduler.harvest_completed()
        scheduler.dispatch_once()
        scheduler.in_flight[normal_id].future.result(timeout=1)
        assert adapter.calls[-1][0] == normal_id


def test_delete_failure_stops_scheduler_and_fails_waiters(tmp_path, monkeypatch, make_queue):
    queue = make_queue(tmp_path)
    _row_id, waiter = enqueue(queue, QueueRequest("send_message", (), {
        "chat_id": 7, "text": "text", "_send_mode": "blocking"
    }))
    adapter = Adapter()
    with ThreadPoolExecutor(max_workers=1) as executor:
        scheduler = OutboundQueueScheduler(queue, adapter, executor, worker_count=1)
        monkeypatch.setattr(queue, "delete", lambda _row_id: (_ for _ in ()).throw(sqlite3.OperationalError()))
        scheduler.dispatch_once()
        # Message-creating calls are retained through the attempt, even when blocking.
        scheduler.in_flight[_row_id].future.result(timeout=1)
        scheduler.harvest_completed()
        assert scheduler.stopping
        with pytest.raises(Exception, match="deletion failed"):
            waiter.result()
        assert len(adapter.calls) == 1
        assert queue.connection.execute(
            "SELECT delivery_hold FROM outbound_queue WHERE id=?", (_row_id,)
        ).fetchone()[0] == "in_flight"


def _worker_on_real_queue(tmp_path, make_queue, monkeypatch, row=True):
    """Build the real send worker, scheduler and queue; only the process signal is replaced."""
    queue = make_queue(tmp_path)
    row_id = None
    if row:
        row_id, _waiter = enqueue(queue, QueueRequest("send_message", (), {"chat_id": 7, "text": "text"}))
    manager = bare_manager()
    manager.logger = Mock()
    manager._stopping = threading.Event()
    manager._send_worker_stop = threading.Event()
    manager._send_executor = ThreadPoolExecutor(max_workers=1)
    manager._outbound_queue = queue
    manager._outbound_scheduler = OutboundQueueScheduler(queue, Adapter(), manager._send_executor, worker_count=1)
    manager._outbound_finalization_lock = threading.Lock()
    manager._outbound_resources_finalized = False
    kill = Mock()
    monkeypatch.setattr("efb_telegram_master.bot_manager.os.kill", kill)
    return queue, row_id, manager, kill


def _database_error(*_args, **_kwargs):
    raise sqlite3.OperationalError("server closed the connection")


def _run_worker_until_it_exits(manager):
    worker = threading.Thread(target=manager._queued_send_worker)
    worker.start()
    worker.join(10)
    assert not worker.is_alive()


def test_bot_stops_itself_when_the_send_worker_stops_for_good(tmp_path, monkeypatch, make_queue):
    queue, row_id, manager, kill = _worker_on_real_queue(tmp_path, make_queue, monkeypatch)
    monkeypatch.setattr(queue, "delete", _database_error)

    _run_worker_until_it_exits(manager)

    kill.assert_called_once_with(os.getpid(), signal.SIGTERM)
    reopened = make_queue(tmp_path)
    # The interrupted send is kept and sent once more.
    assert reopened.connection.execute(
        "SELECT delivery_hold FROM outbound_queue WHERE id=?", (row_id,)
    ).fetchone() == (None,)


def test_bot_stops_itself_when_a_database_error_ends_the_send_worker(tmp_path, monkeypatch, make_queue):
    queue, _row_id, manager, kill = _worker_on_real_queue(tmp_path, make_queue, monkeypatch)
    monkeypatch.setattr(queue, "heads", _database_error)
    monkeypatch.setattr(threading, "excepthook", lambda _args: None)

    _run_worker_until_it_exits(manager)

    kill.assert_called_once_with(os.getpid(), signal.SIGTERM)


def test_bot_does_not_stop_again_when_the_send_worker_fails_during_a_stop(tmp_path, monkeypatch, make_queue):
    queue, _row_id, manager, kill = _worker_on_real_queue(tmp_path, make_queue, monkeypatch)
    manager._stopping.set()
    monkeypatch.setattr(queue, "delete", _database_error)

    _run_worker_until_it_exits(manager)

    kill.assert_not_called()


def test_idle_send_worker_notices_a_database_session_that_died(tmp_path, monkeypatch, make_queue):
    queue, _row_id, manager, kill = _worker_on_real_queue(tmp_path, make_queue, monkeypatch, row=False)
    scheduler = manager._outbound_scheduler
    monkeypatch.setattr(scheduler, "STALL_RESCAN_SECONDS", 0.05)
    first_pass_done = threading.Event()
    dispatch_once = scheduler.dispatch_once
    monkeypatch.setattr(scheduler, "dispatch_once", lambda: (dispatch_once(), first_pass_done.set()))
    worker = threading.Thread(target=manager._queued_send_worker)
    worker.start()
    assert first_pass_done.wait(10)

    queue._connection.close()

    worker.join(10)
    assert not worker.is_alive()
    kill.assert_called_once_with(os.getpid(), signal.SIGTERM)


def test_failed_limit_acquisition_keeps_row_and_schedules_non_busy_wake(tmp_path, monkeypatch, make_queue):
    queue = make_queue(tmp_path)
    row_id, waiter = enqueue(queue, QueueRequest("send_message", (), {"chat_id": 8, "text": "text"}))
    adapter = Adapter(acquire=False)
    scheduler = OutboundQueueScheduler(queue, adapter, ThreadPoolExecutor(max_workers=1), worker_count=1)
    monkeypatch.setattr("efb_telegram_master.outbound.time.monotonic", lambda: 10.0)

    scheduler.dispatch_once()

    assert [row.id for row in queue.heads()] == [row_id]
    assert not waiter.done()
    assert scheduler.next_deadline == 11.0
    assert adapter.calls == []


def test_shutdown_keeps_queued_row_and_fails_abandoned_waiter(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    row_id, waiter = enqueue(queue, QueueRequest("send_message", (), {"chat_id": 7, "text": "text"}))
    adapter = Adapter(block=True)
    with ThreadPoolExecutor(max_workers=1) as executor:
        scheduler = OutboundQueueScheduler(queue, adapter, executor, worker_count=1)
        scheduler.dispatch_once()
        assert adapter.started.wait(1)
        scheduler.stop_and_drain(timeout=0)
        with pytest.raises(SchedulerStoppedError):
            waiter.result()
        assert row_id not in queue.waiters
        adapter.release.set()


def test_failed_batch_cleans_only_new_sidecars_after_partial_preparation(tmp_path, make_queue):
    from efb_telegram_master.outbound import _LegacyInlineBlob

    queue = make_queue(tmp_path)
    existing = queue._store_media_stream(io.BytesIO(b"existing"), "existing.bin")
    assert existing.storage_name is not None

    def send_video(chat_id, video, cover=None):
        return chat_id, video, cover

    requests = [
        QueueRequest(
            "send_video", (100, b"new"), {"cover": _LegacyInlineBlob(existing.storage_name)},
        ),
        QueueRequest("send_photo", (100, object()), {}),
    ]
    with pytest.raises(QueueEnqueueError, match="Unable to serialize queued Telegram call"):
        queue.enqueue_many(
            requests,
            lambda name: send_video if name == "send_video" else media_operation,
        )

    assert (queue.media_dir / existing.storage_name).read_bytes() == b"existing"
    assert [path.name for path in queue.media_dir.iterdir()] == [existing.storage_name]
    assert queue.connection.execute("SELECT COUNT(*) FROM outbound_queue").fetchone()[0] == 0


def test_legacy_recovery_preserves_opaque_binary_kwargs(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    try:
        media = io.BytesIO(b"inline media")
        legacy = b"\x01" + pickle.dumps(
            ((100, media), {"api_kwargs": b"keep", "nested": {"alias": media}}), protocol=5,
        )
        with queue.connection:
            queue.connection.execute(
                "INSERT INTO outbound_queue(priority,telegram_chat_id,operation,payload,created_at) "
                "VALUES(0,100,'send_document',?,0)", (legacy,),
            )
        row = queue.recover_legacy_media_payload(_inserted_id(queue))
        args, kwargs = queue.decode_payload(row.payload)
        try:
            assert args[1].read() == b"inline media"
        finally:
            args[1].close()
        assert kwargs["api_kwargs"] == b"keep"
        try:
            assert kwargs["nested"]["alias"].read() == b"inline media"
        finally:
            kwargs["nested"]["alias"].close()
    finally:
        queue.close()


# SQLite only: injects the failure with a SQLite trigger.
def test_failed_legacy_recovery_keeps_preexisting_media_and_external_paths(tmp_path):
    from efb_telegram_master.outbound import _LegacyInlineBlob, _StoredMediaSnapshot

    queue = OutboundQueue(tmp_path)
    existing = queue._store_media_stream(io.BytesIO(b"existing"), "existing.bin")
    assert existing.storage_name is not None
    external = tmp_path / "external.bin"
    external.write_bytes(b"external")
    legacy = b"\x01" + pickle.dumps(
        ((100, io.BytesIO(b"new")), {
            "cover": _LegacyInlineBlob(existing.storage_name),
            "api_kwargs": {"external": _StoredMediaSnapshot(
                None, None, external.as_uri(), cleanup_external=True,
            )},
        }), protocol=5,
    )
    try:
        with queue.connection:
            cursor = queue.connection.execute(
                "INSERT INTO outbound_queue(priority,telegram_chat_id,operation,payload,created_at) "
                "VALUES(0,100,'send_video',?,0)", (legacy,),
            )
            queue.connection.execute(
                "CREATE TRIGGER reject_legacy_recovery BEFORE UPDATE OF payload ON outbound_queue "
                f"WHEN NEW.id = {int(cursor.lastrowid)} BEGIN SELECT RAISE(ABORT, 'stop'); END"
            )
        with pytest.raises(sqlite3.DatabaseError, match="stop"):
            queue.recover_legacy_media_payload(int(cursor.lastrowid))
        assert (queue.media_dir / existing.storage_name).read_bytes() == b"existing"
        assert external.read_bytes() == b"external"
        assert {path.name for path in queue.media_dir.iterdir()} == {existing.storage_name}
    finally:
        queue.close()


def test_legacy_recovery_preserves_bytearray_with_opcode_like_contents(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    try:
        opaque = bytearray(b"abc\x95ABCDEFGHz")
        legacy = b"\x01" + pickle.dumps(
            ((100, io.BytesIO(b"inline media")), {"opaque": opaque}), protocol=5,
        )
        with queue.connection:
            queue.connection.execute(
                "INSERT INTO outbound_queue(priority,telegram_chat_id,operation,payload,created_at) "
                "VALUES(0,100,'send_document',?,0)", (legacy,),
            )
        row = queue.recover_legacy_media_payload(_inserted_id(queue))
        args, kwargs = queue.decode_payload(row.payload)
        try:
            assert args[1].read() == b"inline media"
        finally:
            args[1].close()
        assert kwargs["opaque"] == opaque
    finally:
        queue.close()


def test_prepare_failure_after_snapshot_cleans_its_new_sidecar(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    existing = queue._store_media_stream(io.BytesIO(b"existing"), "existing.bin")
    assert existing.storage_name is not None
    try:
        with pytest.raises(QueueEnqueueError, match="Unable to serialize queued Telegram call"):
            queue.enqueue_many(
                [QueueRequest("send_document", (100, b"new"), {"filename": object()})],
                lambda _name: lambda chat_id, document, filename=None: None,
            )
        assert (queue.media_dir / existing.storage_name).read_bytes() == b"existing"
        assert {path.name for path in queue.media_dir.iterdir()} == {existing.storage_name}
    finally:
        queue.close()

def test_legacy_recovery_streams_memoized_distinct_bytesio_media_and_aliases(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    first = io.BytesIO(b"first media")
    second = io.BytesIO(b"second thumbnail")
    legacy = b"\x01" + pickle.dumps(
        ((100, first), {"thumbnail": second, "alias": first, "opaque": b"opaque bytes remain inline"}),
        protocol=5,
    )
    try:
        with queue.connection:
            queue.connection.execute(
                "INSERT INTO outbound_queue(priority,telegram_chat_id,operation,payload,created_at) "
                "VALUES(0,100,'send_video',?,0)", (legacy,),
            )
        row = queue.recover_legacy_media_payload(_inserted_id(queue))
        args, kwargs = queue.decode_payload(row.payload)
        try:
            assert media_bytes(args[1]) == b"first media"
            assert media_bytes(kwargs["thumbnail"]) == b"second thumbnail"
            assert media_bytes(kwargs["alias"]) == b"first media"
            assert kwargs["opaque"] == b"opaque bytes remain inline"
            assert len(list(queue.media_dir.iterdir())) == 2
        finally:
            queue.close_payload_resources(queue.payload_closeables(args, kwargs))
    finally:
        queue.close()


def test_nested_prepare_failure_reclaims_only_new_media(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    existing = queue._store_media_stream(io.BytesIO(b"existing"), None)
    media = InputMediaVideo("remote-id")
    object.__setattr__(media, "media", b"new video")
    object.__setattr__(media, "thumbnail", object())
    try:
        with pytest.raises(QueueEnqueueError):
            queue.enqueue_many(
                [QueueRequest("send_media_group", (100, [media]), {})],
                lambda _: lambda chat_id, media: None,
            )
        assert {path.name for path in queue.media_dir.iterdir()} == {existing.storage_name}
        assert queue.heads() == []
    finally:
        queue.close()


def test_partial_decode_closes_open_files_and_preserves_queued_data(tmp_path, monkeypatch, make_queue):
    import efb_telegram_master.outbound as outbound

    queue = make_queue(tmp_path)
    row_id, waiter = queue.enqueue_many(
        [QueueRequest("send_media_group", (100, [
            InputMediaVideo(b"first"), InputMediaVideo(b"missing"),
        ]), {})],
        lambda _: lambda chat_id, media: None,
    )
    row = queue.load_queued(row_id)
    args, _ = queue.decode_payload_raw(row.payload)
    (queue.media_dir / args[1][1].media.storage_name).unlink()
    opened = []
    original = outbound._NamedMediaFile

    def track(raw, filename):
        stream = original(raw, filename)
        opened.append(stream)
        return stream

    monkeypatch.setattr(outbound, "_NamedMediaFile", track)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            scheduler = OutboundQueueScheduler(queue, Adapter(), executor, worker_count=1)
            scheduler.dispatch_once()
            assert not scheduler.stopping
            assert queue.heads(ready_only=True) == []
            assert opened and all(stream.closed for stream in opened)
            assert queue.load_queued(row_id).payload == row.payload
            assert (queue.media_dir / args[1][0].media.storage_name).read_bytes() == b"first"
            assert waiter.done()
    finally:
        queue.close()


# SQLite only: the competing writer takes the SQLite write lock with BEGIN IMMEDIATE.
def test_legacy_recovery_excludes_competing_writer_until_commit(tmp_path, monkeypatch):
    queue = OutboundQueue(tmp_path)
    legacy = b"\x01" + pickle.dumps(((100, io.BytesIO(b"document")), {}), protocol=5)
    with queue.connection:
        queue.connection.execute(
            "INSERT INTO outbound_queue(priority,telegram_chat_id,operation,payload,created_at) "
            "VALUES(0,100,'send_document',?,0)", (legacy,),
        )
    writer = """
import sqlite3, sys
connection = sqlite3.connect(sys.argv[1], timeout=0.1)
try:
    connection.execute('BEGIN IMMEDIATE')
except sqlite3.OperationalError as error:
    assert 'locked' in str(error), error
    print('blocked')
else:
    connection.execute('UPDATE outbound_queue SET telegram_chat_id=999 WHERE id=1')
    connection.commit()
    print('committed')
finally:
    connection.close()
"""

    def compete():
        return subprocess.run(
            [sys.executable, "-c", writer, str(queue.path)],
            check=True, capture_output=True, text=True, timeout=10,
        ).stdout.strip()

    original = queue._replace_legacy_media_references
    checked = False

    def after_blob_close(value, memo=None):
        nonlocal checked
        if not checked:
            checked = True
            assert compete() == "blocked"
        return original(value, memo)

    monkeypatch.setattr(queue, "_replace_legacy_media_references", after_blob_close)
    try:
        queue.recover_legacy_media_payload(1)
        assert checked
        assert compete() == "committed"
        assert queue.load_queued(1).telegram_chat_id == 999
    finally:
        queue.close()


def test_legacy_recovery_preserves_multipart_filename_and_mime(tmp_path, make_queue):
    import httpx

    queue = make_queue(tmp_path)
    document = io.BytesIO(b"%PDF-document")
    document.name = "report.pdf"
    legacy = b"\x01" + pickle.dumps(((100, document), {}), protocol=5)
    try:
        with queue.connection:
            queue.connection.execute(
                "INSERT INTO outbound_queue(priority,telegram_chat_id,operation,payload,created_at) "
                "VALUES(0,100,'send_document',?,0)", (legacy,),
            )
        row = queue.recover_legacy_media_payload(1)
        args, kwargs = queue.decode_payload(row.payload)
        try:
            upload = queue.streaming_uploads(args)[1]
            request = httpx.Request("POST", "https://example.invalid", files={"document": upload.field_tuple})
            multipart = b"".join(request.stream)
            assert b'filename="report.pdf"' in multipart
            assert b"Content-Type: application/pdf\r\n" in multipart
            assert b"%PDF-document" in multipart
        finally:
            queue.close_payload_resources(queue.payload_closeables(args, kwargs))
    finally:
        queue.close()


def test_unknown_payload_version_preserves_media_until_row_is_repaired(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    row_id, _ = queue.enqueue_many(
        [QueueRequest("send_document", (1, b"recoverable media"), {})],
        lambda _: media_operation,
    )
    payload = queue.load_queued(row_id).payload
    with queue.connection:
        queue.connection.execute("UPDATE outbound_queue SET payload=? WHERE id=?", (b"\x03" + payload[1:], row_id))
    queue.close()
    queue = make_queue(tmp_path)
    try:
        assert queue.load_queued(row_id).payload == b"\x03" + payload[1:]
        with queue.connection:
            queue.connection.execute("UPDATE outbound_queue SET payload=? WHERE id=?", (payload, row_id))
        args, kwargs = queue.decode_payload(queue.load_queued(row_id).payload)
        try:
            assert media_bytes(args[1]) == b"recoverable media"
        finally:
            queue.close_payload_resources(queue.payload_closeables(args, kwargs))
        queue.delete(row_id)
        assert list(queue.media_dir.iterdir()) == []
    finally:
        queue.close()


@pytest.mark.parametrize("publication", ["enqueue", "supplement", "legacy"])
def test_queue_owner_excludes_cross_process_cleanup_during_publication(tmp_path, monkeypatch, publication, make_queue):
    queue = make_queue(tmp_path)
    if publication == "supplement":
        parent_id, _ = enqueue(queue, QueueRequest("send_message", (1, "primary"), {}))
    elif publication == "legacy":
        payload = b"\x01" + pickle.dumps(((1, io.BytesIO(b"owned media")), {}), protocol=5)
        with queue.connection:
            queue.connection.execute(
                "INSERT INTO outbound_queue(priority,telegram_chat_id,operation,payload,created_at) "
                "VALUES(0,1,'send_document',?,0)", (payload,),
            )
        parent_id = _inserted_id(queue)
    store = queue._store_media_stream
    contender = """
import sys
from efb_telegram_master.outbound import OutboundQueue, QueuePersistenceError
try:
    queue = OutboundQueue(sys.argv[1])
except QueuePersistenceError as error:
    assert 'already in use' in str(error), error
    print('excluded')
else:
    queue.close()
    raise AssertionError('Concurrent queue owner was admitted')
"""

    def prepare(*args, **kwargs):
        snapshot = store(*args, **kwargs)
        result = subprocess.run(
            [sys.executable, "-c", contender, str(tmp_path)],
            capture_output=True, text=True, timeout=10, check=True,
        )
        assert result.stdout.strip() == "excluded"
        return snapshot

    monkeypatch.setattr(queue, "_store_media_stream", prepare)
    request = QueueRequest("send_document", (1, b"owned media"), {})
    try:
        if publication == "enqueue":
            row_id, _ = queue.enqueue_many([request], lambda _: media_operation)
        elif publication == "supplement":
            queue.record_telegram_completion(parent_id, b"receipt", supplement=request, operation_resolver=lambda _: media_operation)
            row_id = queue.heads()[0].id
        else:
            row_id = parent_id
            queue.recover_legacy_media_payload(row_id)
    finally:
        queue.close()
    # The next owner must acquire the lock and retain the committed media.
    queue = make_queue(tmp_path)
    try:
        args, kwargs = queue.decode_payload(queue.load_queued(row_id).payload)
        try:
            assert media_bytes(args[1]) == b"owned media"
        finally:
            queue.close_payload_resources(queue.payload_closeables(args, kwargs))
        queue.delete(row_id)
        assert list(queue.media_dir.iterdir()) == []
    finally:
        queue.close()


def test_shutdown_waits_for_preparation_and_rejects_publication_after_close(tmp_path, monkeypatch, make_queue):
    from concurrent.futures import TimeoutError
    from efb_telegram_master.outbound import QueuePersistenceError

    queue = make_queue(tmp_path)
    manager = bare_manager()
    manager.logger = Mock()
    manager._outbound_queue = queue
    manager._outbound_finalization_lock = threading.Lock()
    manager._outbound_resources_finalized = False
    manager._send_executor = ThreadPoolExecutor(max_workers=1)
    prepared = threading.Event()
    release = threading.Event()
    closing = threading.Event()
    store = queue._store_media_stream

    def prepare(*args, **kwargs):
        snapshot = store(*args, **kwargs)
        prepared.set()
        assert release.wait(5)
        return snapshot

    def close():
        closing.set()
        manager.stop_queued_worker()

    monkeypatch.setattr(queue, "_store_media_stream", prepare)
    request = QueueRequest("send_document", (1, b"shutdown media"), {})
    with ThreadPoolExecutor(max_workers=2) as executor:
        publication = executor.submit(queue.enqueue_many, [request], lambda _: media_operation)
        try:
            assert prepared.wait(5)
            shutdown = executor.submit(close)
            assert closing.wait(5)
            with pytest.raises(TimeoutError):
                shutdown.result(timeout=0.05)
        finally:
            release.set()
        row_id, _ = publication.result(timeout=5)
        shutdown.result(timeout=5)
    queue.close()  # Repeated shutdown must not affect a later owner.
    with pytest.raises(QueuePersistenceError, match="closed"):
        queue.enqueue_many([request], lambda _: media_operation)
    with pytest.raises(QueuePersistenceError, match="closed"):
        queue.record_telegram_completion(row_id, b"receipt", supplement=request, operation_resolver=lambda _: media_operation)
    restarted = make_queue(tmp_path)
    try:
        args, kwargs = restarted.decode_payload(restarted.load_queued(row_id).payload)
        try:
            assert media_bytes(args[1]) == b"shutdown media"
        finally:
            restarted.close_payload_resources(restarted.payload_closeables(args, kwargs))
    finally:
        restarted.close()


def test_constructor_failure_releases_queue_ownership(tmp_path, monkeypatch, make_queue):
    with monkeypatch.context() as patcher:
        patcher.setattr(OutboundQueue, "_settle_interrupted_attempts", Mock(side_effect=RuntimeError("startup failure")))
        with pytest.raises(RuntimeError, match="startup failure"):
            make_queue(tmp_path)
    queue = make_queue(tmp_path)
    try:
        row_id, _ = enqueue(queue, QueueRequest("send_message", (1, "after failed startup"), {}))
        assert queue.load_queued(row_id).operation == "send_message"
    finally:
        queue.close()


def test_rows_written_before_the_topic_column_regain_their_lane(tmp_path, make_queue):
    """A topic carried only by the request must not stay in the chat's main lane."""
    from efb_telegram_master.queued_log import encode_aggregation

    def send_photo(photo, chat_id, message_thread_id=None):
        return photo, chat_id, message_thread_id

    def container(chat_id, topic):
        return encode_aggregation(dict(
            format_version=1, kind="logical", key=("slave", chat_id, topic), members=[], base=None,
            inherit=False, generation=1, recent=[], last_new=0, waiting=False, due=0, silent=False,
        ))

    queue = make_queue(tmp_path)
    for topic in (11, 12, 11, 12):
        queue.enqueue_many([QueueRequest("send_photo", (b"image",), {
            "chat_id": -1001, "message_thread_id": topic,
        })], lambda _operation: send_photo)
    queue.enqueue_many([QueueRequest("send_message", (), {"chat_id": -1001, "text": "", "_slave_id": "slave"},
                                     container(-1001, "13"))], lambda _operation: send_message)
    with queue.connection:
        queue.connection.execute("UPDATE outbound_queue SET thread_id = NULL")
    assert [row.thread_id for row in queue.heads(ready_only=True)] == [None], \
        "legacy rows all collapse into the main lane"
    queue.close()

    reopened = make_queue(tmp_path)  # opening the queue repairs them
    try:
        assert sorted(row.thread_id for row in reopened.heads(ready_only=True)) == [11, 12, 13]
        # Idempotent: a second pass has nothing left to do.
        assert reopened.repair_legacy_thread_ids() == 0
    finally:
        reopened.close()


# Queue row states and ordering links, on rows written by the queue's own writers.

ATTEMPT = SenderSelection(sender=None, sender_bot_id="901")


class ReadTimeoutCause(Exception):
    pass


def _ambiguous_error():
    try:
        try:
            raise ReadTimeoutCause()
        except ReadTimeoutCause as cause:
            raise TimeoutError() from cause
    except TimeoutError as error:
        return error


# Each spelling the current code writes, the writer calls that produce it, and the
# exact stored delivery_state / delivery_hold.
ROW_SPELLINGS = {
    "waiting": ([], ("queued", None), RowState.WAITING),
    "deferred": ([Event.DEFER_ACQUISITION], ("queued", None), RowState.DEFERRED),
    "in_flight": ([Event.BEGIN_ATTEMPT], ("queued", "in_flight"), RowState.IN_FLIGHT),
    "uncertain": ([Event.BEGIN_ATTEMPT, Event.HOLD_UNCERTAIN],
                  ("queued", "uncertain:TimeoutError/ReadTimeoutCause"), RowState.UNCERTAIN),
    "operator_hold": ([Event.OPERATOR_HOLD],
                      ("queued", "uncertain:operator_observed_delivery"), RowState.UNCERTAIN),
    "invalid_payload": ([Event.HOLD_INVALID_PAYLOAD], ("queued", "invalid_payload"), RowState.INVALID_PAYLOAD),
    "history_failed": ([Event.HOLD_FAILED_HISTORY],
                       ("queued", "history_failed:RequiredSenderUnavailableError"), RowState.HISTORY_FAILED),
    "supplement_failed": ([Event.BEGIN_ATTEMPT, Event.HOLD_FAILED_SUPPLEMENT],
                          ("queued", "supplement_failed:RequiredSenderUnavailableError"),
                          RowState.SUPPLEMENT_FAILED),
    "aggregation_failed": ([Event.BEGIN_ATTEMPT, Event.HOLD_FAILED_AGGREGATION],
                           ("queued", "aggregation_failed:RuntimeError"), RowState.AGGREGATION_FAILED),
    # A hold written by another version: kept, never sent, confirmable.
    "unrecognized_hold": ([], ("queued", "paused_by_newer_version"), RowState.UNRECOGNIZED_HOLD),
    "sent_pending": ([Event.BEGIN_ATTEMPT, Event.RECORD_COMPLETION], ("sent_pending", None), RowState.SENT_PENDING),
    "absent": ([Event.REMOVE], None, RowState.ABSENT),
}


def _fail_send_to_limit(queue, row_id):
    """The failed send that makes a row failing; earlier ones only count."""
    with queue.connection:
        queue.connection.execute(
            "UPDATE outbound_queue SET reconcile_attempts=? "
            "WHERE id=? AND delivery_state='queued' AND delivery_hold IS NULL",
            (FAILED_ATTEMPTS_LIMIT - 1, row_id),
        )
    queue.defer_failed_send(row_id, time.time() + 60)


def _offline_hold(queue, directory, row_id):
    """Hold a row with the offline tool, as an operator does once the bot has stopped.

    On PostgreSQL the tool refuses while the queue's session owns the queue, so the
    test queue gives up that ownership for the call and takes it back afterwards.
    """
    database = queue._postgresql_config
    if database is None:
        return operator_hold(directory, row_id, apply=True)
    owner = ("SELECT pg_advisory_{}lock(?::bigint + oid::bigint) FROM pg_namespace "
             "WHERE nspname = current_schema()")
    queue.connection.execute(owner.format("un"), (_POSTGRESQL_OWNER_LOCK,))
    try:
        return operator_hold(directory, row_id, apply=True, database=database)
    finally:
        queue.connection.execute(owner.format(""), (_POSTGRESQL_OWNER_LOCK,))


def _apply(queue, directory, row_id, event):
    calls = {
        Event.BEGIN_ATTEMPT: lambda: queue.begin_delivery_attempt(row_id, ATTEMPT),
        Event.MATERIALIZE: lambda: queue.materialize_aggregation(
            row_id, "send_message", {"chat_id": -1001, "text": "batch"},
            encode_aggregation({"format_version": 1, "kind": "aggregate", "key": ("slave", -1001, None)}),
            ATTEMPT),
        Event.RELEASE_ATTEMPT: lambda: queue.release_delivery_attempt(row_id),
        Event.HOLD_UNCERTAIN: lambda: queue.hold_uncertain_delivery(row_id, _ambiguous_error()),
        Event.OPERATOR_HOLD: lambda: _offline_hold(queue, directory, row_id),
        Event.HOLD_INVALID_PAYLOAD: lambda: queue.hold_invalid_payload(row_id),
        Event.HOLD_FAILED_HISTORY: lambda: queue.hold_failed_history(
            row_id, RequiredSenderUnavailableError("gone")),
        Event.HOLD_FAILED_SUPPLEMENT: lambda: queue.hold_failed_history(
            row_id, RequiredSenderUnavailableError("gone"), supplement=True),
        Event.HOLD_FAILED_AGGREGATION: lambda: queue.hold_failed_aggregation(row_id, RuntimeError("failed")),
        Event.DEFER_ACQUISITION: lambda: queue.defer_acquisition(row_id),
        Event.DEFER_FAILED_SEND: lambda: _fail_send_to_limit(queue, row_id),
        Event.RECORD_COMPLETION: lambda: queue.record_telegram_completion(row_id, b"\x01receipt"),
        Event.OPERATOR_CONFIRM: lambda: queue.record_telegram_completion(
            row_id, b"\x01receipt", operator_confirmed=True),
        Event.DEFER_RECONCILIATION: lambda: queue.defer_reconciliation([row_id], time.time()),
        Event.REMOVE: lambda: queue.delete(row_id),
        Event.WITHDRAW: lambda: queue.cancel_logical_aggregation(row_id),
    }
    calls[event]()


# Illegal events that leave the row unchanged with a WARNING instead of an error.
REPORTED_EVENTS = {Event.RELEASE_ATTEMPT, Event.DEFER_FAILED_SEND, Event.DEFER_RECONCILIATION}


def _write_row(queue, directory, spelling):
    row_id, _ = enqueue(queue, QueueRequest("send_message", (), {"chat_id": -1001, "text": "row"}))
    # A dependent makes the row eligible for an aggregation-failure hold.
    enqueue(queue, QueueRequest("send_message", (), {"chat_id": -1002, "text": "next"}, predecessor_id=row_id))
    writers, _stored, _state = ROW_SPELLINGS[spelling]
    for event in writers:
        _apply(queue, directory, row_id, event)
    if spelling == "unrecognized_hold":
        with queue.connection:
            queue.connection.execute(
                "UPDATE outbound_queue SET delivery_hold='paused_by_newer_version' WHERE id=?", (row_id,))
    return row_id


def _stored_state(queue, row_id):
    row = queue.connection.execute(
        "SELECT delivery_state, delivery_hold, reconcile_after FROM outbound_queue WHERE id=?", (row_id,)
    ).fetchone()
    return classify(*row, now=time.time()) if row else RowState.ABSENT


def _table(queue):
    return queue.connection.execute("SELECT * FROM outbound_queue ORDER BY id").fetchall()


@pytest.mark.parametrize("spelling", sorted(ROW_SPELLINGS))
def test_every_written_row_state_accepts_exactly_its_transitions(tmp_path, spelling, caplog, make_queue):
    """Rows as the current code writes them load, classify and follow the transition table.

    A legal event leads to the table's state; an illegal one raises or warns and
    leaves the stored rows byte-identical.
    """
    _writers, stored, expected = ROW_SPELLINGS[spelling]
    mismatches = []
    for event in Event:
        if event in (Event.DISCARD, Event.REPLACE_REQUEST, Event.RESEND):
            continue  # Chosen by what a row stores, not called on one row: see test_clear_unsendable.
        directory = tmp_path / event.value
        queue = make_queue(directory)
        try:
            row_id = _write_row(queue, directory, spelling)
            columns = queue.connection.execute(
                "SELECT delivery_state, delivery_hold FROM outbound_queue WHERE id=?", (row_id,)).fetchone()
            assert columns == stored
            assert _stored_state(queue, row_id) is expected
            before = _table(queue)
            target = next_state(expected, event)
            caplog.clear()
            if target is not None:
                _apply(queue, directory, row_id, event)
                if _stored_state(queue, row_id) is not target:
                    mismatches.append((event, "became", _stored_state(queue, row_id), "expected", target))
                continue
            if event in REPORTED_EVENTS:
                with caplog.at_level(logging.WARNING, logger="efb_telegram_master.outbound"):
                    _apply(queue, directory, row_id, event)
                if not any(str(row_id) in record.getMessage() for record in caplog.records):
                    mismatches.append((event, "was not reported"))
            else:
                error = ValueError if event is Event.OPERATOR_HOLD else IllegalDeliveryTransitionError
                try:
                    _apply(queue, directory, row_id, event)
                except error:
                    pass
                else:
                    mismatches.append((event, "was accepted"))
            if _table(queue) != before:
                mismatches.append((event, "changed the rows although it was rejected"))
        finally:
            queue.close()
    assert mismatches == []


def test_a_hold_never_replaces_another_hold(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    try:
        row_id = _write_row(queue, tmp_path, "invalid_payload")
        with pytest.raises(IllegalDeliveryTransitionError, match="invalid_payload"):
            queue.hold_uncertain_delivery(row_id, _ambiguous_error())
        with pytest.raises(IllegalDeliveryTransitionError):
            queue.defer_acquisition(row_id)
        assert queue.connection.execute(
            "SELECT delivery_hold, reconcile_after FROM outbound_queue WHERE id=?", (row_id,)
        ).fetchone() == ("invalid_payload", 0)
    finally:
        queue.close()


def test_releasing_a_held_aggregate_keeps_its_frozen_request(tmp_path, caplog, make_queue):
    """Only an in-flight attempt rewinds to its logical batch; a held one stays for the operator."""
    queue = make_queue(tmp_path)
    try:
        logical = {"format_version": 1, "kind": "logical", "key": ("slave", -1001, None), "members": []}
        row_id, _ = enqueue(queue, QueueRequest("send_message", (), {"chat_id": -1001, "text": ""},
                                                encode_aggregation(logical)))
        frozen = encode_aggregation({"format_version": 1, "kind": "aggregate", "key": ("slave", -1001, None),
                                     "retry_context": logical})
        queue.materialize_aggregation(row_id, "send_message", {"chat_id": -1001, "text": "batch"}, frozen, ATTEMPT)
        queue.hold_uncertain_delivery(row_id, _ambiguous_error())
        before = _table(queue)
        with caplog.at_level(logging.WARNING, logger="efb_telegram_master.outbound"):
            queue.release_delivery_attempt(row_id)
        assert _table(queue) == before
        assert f"Queue row {row_id} is uncertain" in caplog.text
    finally:
        queue.close()


def _lane_section(output, title):
    lines = output.split(f"== {title}", 1)[1].split("\n== ", 1)[0].strip().splitlines()
    header = [name.strip() for name in lines[0].split("|")]
    return [dict(zip(header, (value.strip() for value in line.split("|")))) for line in lines[1:]]


def _run_report(queue_path, *arguments, backend=None):
    from efb_telegram_master.queue_report import __file__ as script
    source = ["--queue", str(queue_path)]
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": ""}
    if backend is not None:
        source = ["--dsn", _dsn(backend)]
        env["PGPASSWORD"] = backend["password"]
    result = subprocess.run(
        [sys.executable, script, *source, *arguments],
        capture_output=True, text=True, env=env, check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_every_readiness_user_elects_the_same_rows(tmp_path, make_queue, queue_backend):
    """Scheduler heads and the standalone report agree on which rows may send."""
    queue = make_queue(tmp_path)
    chats = iter(range(-1001, -1100, -1))
    rows = {}
    try:
        def row(name, predecessor=None, *writers):
            row_id, _ = enqueue(queue, QueueRequest(
                "send_message", (), {"chat_id": next(chats), "text": name},
                predecessor_id=rows.get(predecessor)))
            for event in writers:
                _apply(queue, tmp_path, row_id, event)
            rows[name] = row_id

        row("parent waiting")
        row("behind waiting", "parent waiting")
        row("parent in flight", None, Event.BEGIN_ATTEMPT)
        row("behind in flight", "parent in flight")
        row("parent sent", None, Event.BEGIN_ATTEMPT, Event.RECORD_COMPLETION)
        row("behind sent", "parent sent")
        row("parent deferred", None, Event.DEFER_ACQUISITION)
        row("behind deferred", "parent deferred")
        row("parent held", None, Event.BEGIN_ATTEMPT, Event.HOLD_UNCERTAIN)
        row("after held", "parent held")
        row("parent gone")
        row("after gone", "parent gone")
        queue.delete(rows["parent gone"])
        row("self linked")
        with queue.connection:
            queue.connection.execute("UPDATE outbound_queue SET predecessor_id=id WHERE id=?", (rows["self linked"],))
        expected = {rows[name] for name in (
            "parent waiting", "parent deferred", "after held", "after gone", "self linked")}

        assert {row.id for row in queue.heads(include_payload=False, ready_only=True)} == expected
        destinations = queue.connection.execute(
            "SELECT DISTINCT telegram_chat_id FROM outbound_queue").fetchall()
        assert {head.id for (chat,) in destinations if (head := queue.head_for(chat, None))} == expected
        assert queue.has_waiting_rows()
        # A row behind an in-flight or delivered parent resolves without help.
        assert not queue.has_unresolvable_dependency()
    finally:
        queue.close()

    printed = _run_report(tmp_path / "outbound-queue.sqlite3", backend=queue_backend)
    heads = _lane_section(printed, "head per destination: age, position and retry")
    assert {int(head["head_id"]) for head in heads} == expected
    depth = _lane_section(printed, "per destination: depth, holds, age")
    assert {int(item["tg_chat"]) for item in depth if item["dispatchable"] == "1"} == {
        chat for chat, in destinations
        if any(int(head["tg_chat"]) == chat for head in heads)
    }
    sendable = set()
    for (chat,) in destinations:
        lane = _lane_section(_run_report(tmp_path / "outbound-queue.sqlite3", f"--lane={chat}:0",
                                         backend=queue_backend),
                             f"lane {chat}:0 in send order")
        sendable |= {int(item["id"]) for item in lane if item["election"] == "sendable"}
    assert sendable == expected


def test_rows_that_only_wait_for_each_other_are_reported_as_a_cycle(tmp_path, make_queue, queue_backend):
    queue = make_queue(tmp_path)
    try:
        first, _ = enqueue(queue, QueueRequest("send_message", (), {"chat_id": -1001, "text": "a"}))
        second, _ = enqueue(queue, QueueRequest("send_message", (), {"chat_id": -1001, "text": "b"},
                                                predecessor_id=first))
        with queue.connection:
            queue.connection.execute("UPDATE outbound_queue SET predecessor_id=? WHERE id=?", (second, first))
        assert queue.heads(ready_only=True) == []
        assert queue.head_for(-1001, None) is None
        assert queue.has_unresolvable_dependency()
    finally:
        queue.close()
    lane = _lane_section(_run_report(tmp_path / "outbound-queue.sqlite3", "--lane=-1001:0", backend=queue_backend),
                         "lane -1001:0 in send order")
    assert [item["election"] for item in lane] == ["behind predecessor", "behind predecessor"]


@pytest.mark.parametrize("alias", ["", "q", "r", "outbound_queue"])
def test_the_standalone_report_keeps_the_package_readiness_rule(alias):
    assert queue_report.waiting_sql(alias) == delivery_states.waiting_sql(alias)
    if alias:
        assert (queue_report.backing_off_sql(alias, queue_report.NOW_SECONDS)
                == delivery_states.backing_off_sql(alias, queue_report.NOW_SECONDS))
        for predecessor in ("predecessor", "p"):
            assert queue_report.barrier_sql(predecessor) == delivery_states.barrier_sql(predecessor)
            assert queue_report.ready_sql(alias, predecessor) == delivery_states.ready_sql(alias, predecessor)


def test_a_table_that_refuses_low_rows_is_widened_once_with_its_rows_unchanged(tmp_path, make_queue, queue_backend):
    queue = make_queue(tmp_path)
    ids = [enqueue(queue, QueueRequest("send_message", (), {"chat_id": 7, "text": str(number)}))[0] for number in range(4)]
    queue.hold_uncertain_delivery(ids[0], TimeoutError("lost"))
    queue.delete(ids[-1])
    queue.close()
    # Take the table back to the earlier version's rule.
    if queue_backend is None:
        with closing(sqlite3.connect(tmp_path / OutboundQueue.filename)) as db, db:
            db.execute("PRAGMA writable_schema=ON")
            db.execute("UPDATE sqlite_master SET sql = replace(sql, '(-1, 0, 1)', '(0, 1)') WHERE name = 'outbound_queue'")
    else:
        with closing(postgresql_connection(queue_backend)) as db, db, db.cursor() as cursor:
            cursor.execute("ALTER TABLE outbound_queue DROP CONSTRAINT outbound_queue_priority_check, "
                           "ADD CONSTRAINT outbound_queue_priority_check CHECK (priority IN (0, 1))")

    def start():
        """The rows after a start, and what changes with the table's definition."""
        if queue_backend is not None:
            with closing(postgresql_connection(queue_backend)) as db, db, db.cursor() as cursor:
                create_postgresql_queue_tables(cursor.execute)
                cursor.execute("SELECT current_setting('lock_timeout')")
                assert cursor.fetchone() == ("0",)
        queue = make_queue(tmp_path)
        rows = queue.connection.execute("SELECT * FROM outbound_queue ORDER BY id").fetchall()
        definition = queue.connection.execute(
            "SELECT rootpage, sql FROM sqlite_master WHERE name LIKE 'outbound_queue%' ORDER BY name" if queue_backend is None
            else "SELECT CAST(oid AS BIGINT) FROM pg_constraint WHERE conrelid = 'outbound_queue'::regclass ORDER BY oid"
        ).fetchall()
        return queue, rows, definition

    def stored():
        reader = (sqlite3.connect(tmp_path / OutboundQueue.filename) if queue_backend is None
                  else postgresql_connection(queue_backend))
        with closing(reader) as db, closing(db.cursor()) as cursor:
            cursor.execute("SELECT * FROM outbound_queue ORDER BY id")
            return [tuple(bytes(value) if isinstance(value, memoryview) else value for value in row) for row in cursor.fetchall()]

    before = stored()
    queue, rows, widened = start()
    assert [row[0] for row in rows] == ids[:-1] and [tuple(row) for row in rows] == before
    queue.close()
    queue, rows, definition = start()
    assert [tuple(row) for row in rows] == before and definition == widened
    low, _ = enqueue(queue, QueueRequest("send_message", (), {"chat_id": 8, "text": "low", "_send_mode": "low"}))
    assert low == ids[-1] + 1, "no ID is used again"
    assert [row.id for row in queue.heads(ready_only=True, low=True)] == [low]
    assert [row.id for row in queue.heads(ready_only=True)] == [ids[1]]


def test_a_start_that_cannot_widen_the_table_changes_nothing(make_queue, queue_backend):
    if queue_backend is None:
        pytest.skip("Only PostgreSQL waits for the readers of a table.")
    rule = "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'outbound_queue_priority_check'" \
           " AND conrelid = 'outbound_queue'::regclass"
    with closing(postgresql_connection(queue_backend)) as db, closing(postgresql_connection(queue_backend)) as reader:
        with db, db.cursor() as cursor:
            cursor.execute("ALTER TABLE outbound_queue DROP CONSTRAINT outbound_queue_priority_check, "
                           "ADD CONSTRAINT outbound_queue_priority_check CHECK (priority IN (0, 1))")
        reader.cursor().execute("SELECT count(*) FROM outbound_queue")
        with pytest.raises(Exception, match="lock timeout"), db, db.cursor() as cursor:
            create_postgresql_queue_tables(cursor.execute)
        reader.rollback()
        with db, db.cursor() as cursor:
            cursor.execute(rule)
            assert "-1" not in cursor.fetchone()[0]
            create_postgresql_queue_tables(cursor.execute)
        # A table with the wide rule is not locked: the reader does not matter.
        reader.cursor().execute("SELECT count(*) FROM outbound_queue")
        with db, db.cursor() as cursor:
            cursor.execute("SET LOCAL lock_timeout = '100ms'")
            create_postgresql_queue_tables(cursor.execute)
            cursor.execute(rule)
            assert "-1" in cursor.fetchone()[0]
