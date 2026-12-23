"""A queued text with several pictures in it: a refused picture or message, a lost answer, the limits."""

import pytest
from telegram import InputFile, InputMediaDocument, InputMediaPhoto, InputMediaVideo
from telegram.error import BadRequest, RetryAfter

from efb_telegram_master.clear_unsendable import clear
from efb_telegram_master.outbound import (
    RICH_MEDIA_KEY,
    RICH_MEDIA_SLOT,
    DeliveryUncertainError,
    MissingQueuedExternalMediaError,
    QueueEnqueueError,
    QueueRequest,
    SenderSelection,
)
from tests.unit.test_delivery_uncertainty import (
    accepted_then_lost_response,
    setup_manager,
)
from tests.unit.test_unconfirmed_edits import CHAT, OPERATIONS, _edit, _row, _run


class Telegram:
    """Answers as Telegram does: a bad file first, then a shown file it does not have, then an unchanged text."""

    def __init__(self, lost_answers=0, lost_search_answers=0, calls_before_a_wait=0):
        self.posted, self.timeouts, self.lost_answers = [], [], lost_answers
        self.lost_search_answers = lost_search_answers
        self.calls_before_a_wait = calls_before_a_wait
        self.send_message = self.edit_message_text = None

    def do_api_request(self, method, api_kwargs, **timeouts):
        self.timeouts.append(timeouts)
        if self.calls_before_a_wait and len(self.timeouts) % (self.calls_before_a_wait + 1) == 0:
            raise RetryAfter(0)
        message, files, kind = api_kwargs.get("rich_message"), [], method.removeprefix("send").lower()
        if message is None:
            file = api_kwargs["media"] if method == "editMessageMedia" else {**api_kwargs, "type": kind, "media": api_kwargs[kind]}
            message, kind = {"html": file["caption"], "media": [{"media": file}]}, file["type"]
        if "id=none" in message["html"] and self.lost_search_answers:
            self.lost_search_answers -= 1
            accepted_then_lost_response([])()
        for entry in message["media"]:
            source = entry["media"]["media"]
            upload = next((value for value in api_kwargs.values()
                           if isinstance(value, InputFile) and value.attach_uri == source), None)
            content = upload.input_file_content.read().decode() if upload else source
            if content.startswith("bad"):
                raise BadRequest("IMAGE_PROCESS_FAILED")
            files.append(content.removeprefix("id of "))
        if "id=none" in message["html"]:
            raise BadRequest("Bad Request: RICH_MESSAGE_PHOTO_INVALID")  # The library changes the case of this text.
        if len(message["html"]) > 32768:
            raise BadRequest("RICH_MESSAGE_TEXT_TOO_LONG")
        if any(entry["media"]["type"] == "document" and not entry["media"].get("disable_content_type_detection")
               for entry in message["media"]):
            raise BadRequest("RICH_MESSAGE_DOCUMENT_INVALID")  # It took the file for a song or a video.
        if (message["html"], files) in self.posted:
            raise BadRequest("message is not modified")
        self.posted.append((message["html"], files))
        if self.lost_answers:
            self.lost_answers -= 1
            accepted_then_lost_response([])()
        answer = {"message_id": 100, "date": 1, "chat": {"id": CHAT, "type": "supergroup"}}
        if "rich_message" not in api_kwargs:
            file = {"file_id": f"id of {files[0]}", "file_unique_id": "unique", "width": 1, "height": 1}
            return {**answer, "caption": message["html"], kind: [file] if kind == "photo" else file}
        return {**answer, "rich_message": {"blocks": [
            {"type": "photo", "photo": [{"file_id": "small"}, {"file_id": f"id of {file}"}]} for file in files]}}


def _queue(queue, operation, text, *contents, temporary=(), after=None, **kwargs):
    return queue.enqueue_many([QueueRequest(operation, (), {
        "chat_id": CHAT, "text": text, "parse_mode": "HTML", "_send_mode": "eventual",
        RICH_MEDIA_KEY: [InputMediaPhoto(content) for content in contents], **kwargs,
    }, cleanup_files=temporary, predecessor_id=after)], OPERATIONS.__getitem__)


def _manager(queue, telegram):
    manager = setup_manager(queue)
    manager.TRANSPORT_RETRY_SECONDS = 0
    manager._bot = telegram
    return manager


def test_a_refused_picture_is_left_out_and_the_others_arrive_in_one_message(tmp_path, make_queue, caplog):
    queue, telegram = make_queue(tmp_path), Telegram()
    row_id, waiter = _queue(queue, "send_message", f"a\n{RICH_MEDIA_SLOT}b{RICH_MEDIA_SLOT}c",
                            b"one", b"bad", "id of old", b"four")
    _run(_manager(queue, telegram))
    shown = [f'<img src="tg://photo?id={index}"/>' for index in (0, 2, 3)]
    assert telegram.posted == [(f"a{shown[0]}bc<tg-collage>{shown[1]}{shown[2]}</tg-collage>", ["one", "old", "four"])]
    assert waiter.result(timeout=1).api_kwargs[RICH_MEDIA_KEY] == ["id of one", None, "id of old", "id of four"]
    assert "file 2 of 4 discarded: error=IMAGE_PROCESS_FAILED" in caplog.text
    assert _row(queue, row_id) is None and not list(queue.media_dir.iterdir())


@pytest.mark.parametrize("operation, target", [
    ("send_message", {}), ("edit_message_text", {"message_id": 100, "_required_sender_bot_id": "__main__"})])
def test_a_message_refused_for_its_text_is_held_with_its_files(tmp_path, make_queue, operation, target):
    queue, telegram = make_queue(tmp_path), Telegram()
    row_id, waiter = _queue(queue, operation, "x" * 32769, b"one", b"two", **target)
    _run(_manager(queue, telegram))
    assert _row(queue, row_id)[:2] == ("supplement_failed:BadRequest", "RICH_MESSAGE_TEXT_TOO_LONG")
    assert not telegram.posted and len(list(queue.media_dir.iterdir())) == 2
    with pytest.raises(BadRequest):
        waiter.result(timeout=1)


def test_a_picture_whose_temporary_file_is_gone_is_left_out_and_the_others_arrive(tmp_path, make_queue, caplog):
    queue, telegram, gone = make_queue(tmp_path), Telegram(calls_before_a_wait=1), tmp_path / "gone.jpg"
    telegram.timeouts.append({})  # The first try gets a flood wait.
    row_id, waiter = _queue(queue, "send_message", "text", b"one", gone.as_uri(), b"three", temporary=(str(gone),))
    _run(_manager(queue, telegram))
    assert [files for _html, files in telegram.posted] == [["one", "three"]] and len(telegram.timeouts) == 3
    assert waiter.result(timeout=1).api_kwargs[RICH_MEDIA_KEY] == ["id of one", None, "id of three"]
    assert caplog.text.count("file 2 of 3 discarded: error=") == 1
    assert _row(queue, row_id) is None and not list(queue.media_dir.iterdir())


def test_a_message_without_text_is_dropped_when_all_its_files_are_gone(tmp_path, make_queue):
    queue, telegram, gone = make_queue(tmp_path), Telegram(), tmp_path / "gone.jpg"
    row_id, waiter = _queue(queue, "send_message", RICH_MEDIA_SLOT, gone.as_uri(), temporary=(str(gone),))
    _run(_manager(queue, telegram))
    assert not telegram.timeouts and _row(queue, row_id) is None
    assert isinstance(waiter.exception(timeout=1), MissingQueuedExternalMediaError)


def test_a_video_whose_thumbnail_is_gone_arrives(tmp_path, make_queue):
    queue, telegram, gone = make_queue(tmp_path), Telegram(), tmp_path / "gone.jpg"
    _queue(queue, "send_message", "text", temporary=(str(gone),),
           **{RICH_MEDIA_KEY: [InputMediaVideo(b"video", thumbnail=gone.as_uri())]})
    _run(_manager(queue, telegram))
    assert [files for _html, files in telegram.posted] == [["video"]]


@pytest.mark.parametrize("text, posted, hold", [
    ("text", [["one", "three"]], None), ("x" * 32769, [], "supplement_failed:BadRequest")])
def test_the_search_for_a_refused_picture_goes_on_after_a_flood_wait(tmp_path, make_queue, text, posted, hold):
    queue, telegram = make_queue(tmp_path), Telegram(calls_before_a_wait=1)
    row_id, _waiter = _queue(queue, "send_message", text, b"one", b"bad", b"three")
    _run(_manager(queue, telegram), passes=40)
    assert [files for _html, files in telegram.posted] == posted
    assert (_row(queue, row_id) or [None])[0] == hold


@pytest.mark.parametrize("answers", [
    [BadRequest("IMAGE_PROCESS_FAILED")],
    [BadRequest("not enough rights to send photos to the chat")] * 2 + [RetryAfter(0)],
], ids=["once", "until the end of a flood wait"])
def test_a_message_refused_only_for_a_while_still_arrives_whole(tmp_path, make_queue, answers):
    queue, telegram, answers = make_queue(tmp_path), Telegram(), iter(answers)

    def refuse_at_first(*args, **kwargs):
        for error in answers:
            raise error
        return Telegram.do_api_request(telegram, *args, **kwargs)
    telegram.do_api_request = refuse_at_first
    row_id, _waiter = _queue(queue, "send_message", "text", b"one", b"two")
    _run(_manager(queue, telegram))
    assert [files for _html, files in telegram.posted] == [["one", "two"]] and _row(queue, row_id) is None


@pytest.mark.parametrize("file_is_gone", [False, True])
def test_the_clean_up_tool_keeps_a_refused_message_that_a_later_one_is_ordered_behind(
        tmp_path, make_queue, queue_backend, file_is_gone):
    queue, temporary = make_queue(tmp_path), tmp_path / "two.jpg"
    temporary.write_bytes(b"two")
    row_id, _waiter = _queue(queue, "send_message", "x" * 32769, b"one", temporary.as_uri(),
                             temporary=(str(temporary),))
    _queue(queue, "send_message", "later", after=row_id)
    _run(_manager(queue, Telegram()), passes=1)
    assert _row(queue, row_id)[0] == "aggregation_failed:BadRequest"
    queue.close()
    if file_is_gone:
        temporary.unlink()
    report = clear(tmp_path, apply=True, database=queue_backend)
    assert (report["removed"], report["kept"], len(list(queue.media_dir.iterdir()))) == ({}, 2, 1)


def test_an_edit_that_changes_nothing_is_not_held(tmp_path, make_queue):
    queue, telegram = make_queue(tmp_path), Telegram()
    rows = [_queue(queue, "edit_message_text", "text", "id of one", message_id=100,
                   _required_sender_bot_id="__main__")[0] for _ in range(2)]
    _run(_manager(queue, telegram))
    assert len(telegram.posted) == 1 and [_row(queue, row_id) for row_id in rows] == [None, None]


def test_lost_answers_in_the_search_for_a_refused_picture_do_not_hold_the_message(tmp_path, make_queue):
    queue, telegram = make_queue(tmp_path), Telegram(lost_search_answers=2)
    row_id, waiter = _queue(queue, "send_message", "text", b"one", b"bad")
    _run(_manager(queue, telegram))
    assert waiter.result(timeout=1).api_kwargs[RICH_MEDIA_KEY] == ["id of one", None]
    assert len(telegram.posted) == 1 and _row(queue, row_id) is None


def test_a_song_sent_as_a_file_stays_a_file(tmp_path, make_queue):
    queue, telegram = make_queue(tmp_path), Telegram()
    _queue(queue, "send_message", "text", **{RICH_MEDIA_KEY: [InputMediaDocument(b"song")]})
    _run(_manager(queue, telegram))
    _queue(queue, "send_message", "text", b"one", **{RICH_MEDIA_KEY: [InputMediaDocument(b"song"), InputMediaPhoto(b"one")]})
    _run(_manager(queue, telegram))
    assert telegram.posted == [("text", ["song"]), (
        'text<tg-document src="tg://document?id=0"></tg-document><img src="tg://photo?id=1"/>', ["song", "one"])]


@pytest.mark.parametrize("text, single", [("&lt;" * 1024, True), ("&lt;" * 1025, False)])
def test_one_picture_is_a_normal_photo_if_the_text_fits_under_it(tmp_path, make_queue, text, single):
    queue, telegram = make_queue(tmp_path), Telegram()
    _, waiter = _queue(queue, "send_message", f"<b>{text}</b>{RICH_MEDIA_SLOT}", b"one")
    _run(_manager(queue, telegram))
    assert telegram.posted[0][0] == f"<b>{text}</b>" + ("" if single else '<img src="tg://photo?id=0"/>')
    receipt = waiter.result(timeout=1)
    assert receipt.api_kwargs[RICH_MEDIA_KEY] == ["id of one"] and bool(receipt.photo) == single


@pytest.mark.parametrize("refused_once", [False, True])
def test_an_applied_edit_whose_answer_was_lost_still_returns_the_file_ids(tmp_path, make_queue, refused_once):
    queue, telegram = make_queue(tmp_path), Telegram(lost_answers=1)
    answers = iter([BadRequest("IMAGE_PROCESS_FAILED")] if refused_once else [])

    def refuse_at_first(*args, **kwargs):
        for error in answers:
            raise error
        return Telegram.do_api_request(telegram, *args, **kwargs)
    telegram.do_api_request = refuse_at_first
    row_id, waiter = _queue(queue, "edit_message_text", "text", b"one", b"two", message_id=100,
                            _required_sender_bot_id="__main__")
    _run(_manager(queue, telegram))
    assert waiter.result(timeout=1).api_kwargs[RICH_MEDIA_KEY] == ["id of one", "id of two"]
    assert _row(queue, row_id) is None and not list(queue.media_dir.iterdir())


def test_an_edit_that_adds_pictures_is_held_with_its_files_even_when_a_newer_edit_is_queued(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    row_id, waiter = _queue(queue, "edit_message_text", "text", b"one", b"two", message_id=100,
                            _required_sender_bot_id="__main__")
    _edit(queue, "newer text")
    telegram = Telegram()
    telegram.do_api_request = accepted_then_lost_response(attempts := [])
    _run(_manager(queue, telegram))
    assert len(attempts) == 2
    assert _row(queue, row_id)[0].startswith("uncertain:") and len(list(queue.media_dir.iterdir())) == 2
    with pytest.raises(DeliveryUncertainError):
        waiter.result(timeout=1)


def test_more_files_than_telegram_takes_are_refused_and_leave_nothing_behind(tmp_path, make_queue):
    queue = make_queue(tmp_path)
    with pytest.raises(QueueEnqueueError):
        _queue(queue, "send_message", "text", *[b"one"] * 51)
    assert not queue.heads() and not list(queue.media_dir.iterdir())


def test_the_time_limits_count_every_file_and_an_incapable_bot_sends_plain_emoji(tmp_path, make_queue):
    queue, telegram = make_queue(tmp_path, transfer_min_mbps=2.5), Telegram()
    manager = _manager(queue, telegram)
    manager._transfer_min_mbps, manager._request_kwargs = 2.5, {"read_timeout": 15, "media_write_timeout": 20}
    manager._custom_emoji_auxiliary_ids = frozenset()
    _queue(queue, "send_message", '<tg-emoji emoji-id="1">🙂</tg-emoji>', *[b"x" * 312500] * 3)
    row = queue.heads()[0]
    args, kwargs = queue.decode_payload(row.payload)
    try:
        manager.execute_queued_call(row, args, kwargs, SenderSelection(telegram, "17"))
    finally:
        queue.close_payload_resources(queue.payload_closeables(args, kwargs))
    assert telegram.timeouts == [{"read_timeout": 18, "write_timeout": 23}]
    assert queue.blocking_timeout(row.payload) == 303
    assert telegram.posted[0][0].startswith("🙂<tg-collage><img")
