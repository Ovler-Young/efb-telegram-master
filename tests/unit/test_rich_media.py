"""A queued text with several pictures in it: a refused picture or message, a lost answer, the limits."""
import time

import pytest
from telegram import (
    InputFile,
    InputMediaAnimation,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
)
from telegram.error import BadRequest, NetworkError, RetryAfter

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
    _skip_time,
    accepted_then_lost_response,
    delivered_message,
    setup_manager,
)
from tests.unit.test_unconfirmed_edits import CHAT, OPERATIONS, _edit, _row, _run


class Telegram:
    """Answers as Telegram does: a bad file first, then one it does not show as a video, then a bad button, then an
    unchanged text."""

    def __init__(self, lost_answers=0, lost_search_answers=0, calls_before_a_wait=0):
        self.posted, self.timeouts, self.lost_answers = [], [], lost_answers
        self.lost_search_answers = lost_search_answers
        self.calls_before_a_wait = calls_before_a_wait
        self.send_message = self.edit_message_text = None

    def refusal(self, picture):
        return "IMAGE_PROCESS_FAILED" if picture.startswith("bad") else None

    def do_api_request(self, method, api_kwargs, **timeouts):
        self.timeouts.append(timeouts)
        if self.calls_before_a_wait and len(self.timeouts) % (self.calls_before_a_wait + 1) == 0:
            raise RetryAfter(0)
        message, files, kind = api_kwargs.get("rich_message"), [], method.removeprefix("send").lower()
        if message is None:
            file = api_kwargs["media"] if method == "editMessageMedia" else {**api_kwargs, "type": kind, "media": api_kwargs[kind]}
            message, kind = {"html": file["caption"], "media": [{"media": file}]}, file["type"]
        keyboard = api_kwargs.get("reply_markup")
        is_search = keyboard is not None and len(keyboard.inline_keyboard[0][0].callback_data) > 64
        if is_search and self.lost_search_answers:
            self.lost_search_answers -= 1
            accepted_then_lost_response([])()
        for entry in message["media"]:
            source = entry["media"]["media"]
            upload = next((value for value in api_kwargs.values()
                           if isinstance(value, InputFile) and value.attach_uri == source), None)
            content = upload.input_file_content.read().decode() if upload else source
            if refusal := self.refusal(content):
                raise BadRequest(refusal)
            files.append(content.removeprefix("id of "))
        if any(file.startswith("odd") and entry["media"]["type"] in ("animation", "video")
               for file, entry in zip(files, message["media"])):
            raise BadRequest("RICH_MESSAGE_VIDEO_INVALID")
        if is_search:
            raise BadRequest("Bad Request: BUTTON_DATA_INVALID")  # The library changes the case of this text.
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
    manager.REFUSED_PICTURE_WAITS = ()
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
@pytest.mark.parametrize("kind", [InputMediaAnimation, InputMediaVideo])
def test_a_video_refused_inside_the_text_is_a_document_and_the_others_stay_as_they_are(
        tmp_path, make_queue, caplog, operation, target, kind):
    queue, telegram = make_queue(tmp_path), Telegram(calls_before_a_wait=3)
    row_id, waiter = _queue(queue, operation, f"a{RICH_MEDIA_SLOT}b{RICH_MEDIA_SLOT}c{RICH_MEDIA_SLOT}d", **{
        RICH_MEDIA_KEY: [kind(b"good"), kind(b"odd"), InputMediaPhoto(b"three")]}, **target)
    _run(_manager(queue, telegram), passes=20)
    [(html, files)] = telegram.posted
    assert html == ('a<video src="tg://video?id=0"></video>b<tg-document src="tg://document?id=1"></tg-document>'
                    'c<img src="tg://photo?id=2"/>d')
    assert files == ["good", "odd", "three"]
    assert waiter.result(timeout=1).api_kwargs[RICH_MEDIA_KEY] == ["id of good", "id of odd", "id of three"]
    assert caplog.text.count("file 2 of 3 goes out as a document: error=RICH_MESSAGE_VIDEO_INVALID") == 1
    assert _row(queue, row_id) is None and not list(queue.media_dir.iterdir())


def test_a_video_that_telegram_takes_in_no_form_is_left_out(tmp_path, make_queue, caplog):
    queue, telegram = make_queue(tmp_path), Telegram()
    row_id, _waiter = _queue(queue, "send_message", "text", **{
        RICH_MEDIA_KEY: [InputMediaVideo(b"bad"), InputMediaPhoto(b"two"), InputMediaPhoto(b"three")]})
    _run(_manager(queue, telegram))
    assert [files for _html, files in telegram.posted] == [["two", "three"]] and _row(queue, row_id) is None
    assert "file 1 of 3 discarded: error=IMAGE_PROCESS_FAILED" in caplog.text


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


class SlowTelegram(Telegram):
    """Refuses a bad picture only for some seconds, also one that comes alone."""

    def __init__(self, seconds):
        super().__init__()
        self.takes_it_from = time.time() + seconds

    def refusal(self, picture):
        if picture == "dead link":
            return "Wrong type of the web page content"
        return super().refusal(picture) if time.time() < self.takes_it_from else None

    def send_photo(self, chat_id, photo):
        picture = photo.input_file_content.read().decode()
        if refusal := self.refusal(picture):
            raise BadRequest(refusal)
        self.posted.append(("", [picture]))
        return delivered_message()

    def edit_message_media(self, media, chat_id, message_id):
        return self.send_photo(chat_id, media.media)


def _posted_in_five_minutes(tmp_path, monkeypatch, make_queue, seconds, request, restarted=False):
    """Queue a call with a picture that is refused for some seconds, a text behind it and one in another topic."""
    skip, queue, telegram = _skip_time(monkeypatch), make_queue(tmp_path), SlowTelegram(seconds)
    queue.enqueue_many([request], lambda _: lambda chat_id, **_: None)
    _rich(queue, "send_message", "behind")
    _rich(queue, "send_message", "elsewhere", message_thread_id=2)
    for second in range(0, 300, 5):
        if second == 0 or restarted and second == 10:
            queue.close()
            queue = make_queue(tmp_path)
            manager = setup_manager(queue)
            manager._bot = telegram
        _run(manager)
        skip(5)
        if second == 0:
            assert telegram.posted == [("elsewhere", [])]
    assert telegram.posted[-1] == ("behind", []) and not list(queue.media_dir.iterdir())
    return [files for _html, files in telegram.posted[1:-1]]


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("first, seconds, shown", [
    ("one", 200, ["one", "bad", "three"]), ("dead link", 200, ["bad", "three"]), ("one", 1000, ["one", "three"])])
def test_a_picture_is_left_out_only_if_telegram_still_refuses_it_minutes_later(
        tmp_path, monkeypatch, make_queue, first, seconds, shown, restarted):
    request = QueueRequest("send_message", (), {"chat_id": CHAT, "text": "text", RICH_MEDIA_KEY: [
        InputMediaPhoto(content) for content in (first, b"bad", b"three")]})
    assert _posted_in_five_minutes(tmp_path, monkeypatch, make_queue, seconds, request, restarted) == [shown]


@pytest.mark.parametrize("seconds, shown", [(200, [["bad"]]), (1000, [])])
@pytest.mark.parametrize("operation, kwargs", [("send_photo", {"photo": b"bad"}), ("edit_message_media", {
    "media": InputMediaPhoto(b"bad"), "message_id": 100, "_required_sender_bot_id": "__main__"})])
def test_a_lone_picture_is_tried_again_for_minutes(
        tmp_path, monkeypatch, make_queue, operation, kwargs, seconds, shown):
    request = QueueRequest(operation, (), {"chat_id": CHAT, **kwargs})
    assert _posted_in_five_minutes(tmp_path, monkeypatch, make_queue, seconds, request) == shown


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


def _rich(queue, operation, text, *contents, **kwargs):
    """Queue a text that is the HTML of a rich message."""
    if operation == "edit_message_text":
        kwargs = {"message_id": 100, "_required_sender_bot_id": "__main__", **kwargs}
    return queue.enqueue_many([QueueRequest(operation, (), {
        "chat_id": CHAT, "text": text, "_send_mode": "eventual",
        RICH_MEDIA_KEY: [InputMediaPhoto(content) for content in contents], **kwargs,
    })], OPERATIONS.__getitem__)


@pytest.mark.parametrize("operation", ["send_message", "edit_message_text"])
def test_a_text_without_parse_mode_is_a_rich_message_with_any_number_of_files(tmp_path, make_queue, operation):
    queue, telegram, picture = make_queue(tmp_path), Telegram(), '<img src="tg://photo?id={}"/>'.format
    for contents in ([], [b"one"], [b"one", b"two"]):
        _rich(queue, operation, f"<h3>title</h3>{RICH_MEDIA_SLOT * len(contents)}<p>text</p>", *contents)
        _run(_manager(queue, telegram))
    assert telegram.posted == [
        ("<h3>title</h3><p>text</p>", []),
        (f"<h3>title</h3>{picture(0)}<p>text</p>", ["one"]),
        (f"<h3>title</h3><tg-collage>{picture(0)}{picture(1)}</tg-collage><p>text</p>", ["one", "two"])]


def test_a_text_that_telegram_cannot_parse_stays_a_caption(tmp_path, make_queue):
    queue, telegram = make_queue(tmp_path), Telegram()

    def parse(method, api_kwargs, **timeouts):
        if "rich_message" in api_kwargs or api_kwargs["parse_mode"]:
            raise BadRequest("Can't parse entities: unsupported start tag")
        return Telegram.do_api_request(telegram, method, api_kwargs, **timeouts)
    telegram.do_api_request = parse
    _queue(queue, "send_message", "<h3>text</h3>", b"one")
    _run(_manager(queue, telegram))
    assert telegram.posted == [("<h3>text</h3>", ["one"])]


@pytest.mark.parametrize("contents", [[], [b"one", b"two"]], ids=["no files", "two files"])
def test_a_rich_message_that_telegram_refuses_is_held_with_its_files(tmp_path, make_queue, contents):
    queue, telegram = make_queue(tmp_path), Telegram()
    row_id, _waiter = _rich(queue, "send_message", "x" * 32769, *contents)
    _rich(queue, "send_message", "next")
    _run(_manager(queue, telegram))
    assert _row(queue, row_id)[0] == "supplement_failed:BadRequest"
    assert len(list(queue.media_dir.iterdir())) == len(contents) and telegram.posted == [("next", [])]


@pytest.mark.parametrize("contents, answers, shown", [
    ([b"one"], [RetryAfter(0)], ["one"]),
    ([b"one"], [NetworkError("no connection")], ["one"]),
    ([b"one", b"bad"], [], ["one"]),
], ids=["flood wait", "network error", "refused file"])
def test_a_rich_message_is_not_held_for_less_than_a_refusal(tmp_path, make_queue, contents, answers, shown):
    queue, telegram, answers = make_queue(tmp_path), Telegram(), iter(answers)

    def fail_at_first(*args, **kwargs):
        for error in answers:
            raise error
        return Telegram.do_api_request(telegram, *args, **kwargs)
    telegram.do_api_request = fail_at_first
    manager = _manager(queue, telegram)
    manager.UNCONFIRMED_SEND_COOLDOWN_SECONDS = 0
    _row_id, waiter = _rich(queue, "send_message", "text", *contents)
    _run(manager)
    assert waiter.result(timeout=1).message_id == 100 and [files for _html, files in telegram.posted] == [shown]


def test_a_rich_message_whose_answer_is_lost_twice_is_held(tmp_path, make_queue):
    queue, telegram = make_queue(tmp_path), Telegram()
    telegram.do_api_request = accepted_then_lost_response(attempts := [])
    manager = _manager(queue, telegram)
    manager.UNCONFIRMED_SEND_COOLDOWN_SECONDS = 0
    row_id, waiter = _rich(queue, "send_message", "text", b"one")
    _run(manager)
    assert len(attempts) == 2 and _row(queue, row_id)[0].startswith("uncertain:")
    assert len(list(queue.media_dir.iterdir())) == 1
    with pytest.raises(DeliveryUncertainError):
        waiter.result(timeout=1)


def test_a_video_keeps_its_shape_and_length(tmp_path, make_queue):
    queue, telegram, sent = make_queue(tmp_path), Telegram(), []

    def note(method, api_kwargs, **timeouts):
        sent.extend(entry["media"] for entry in api_kwargs["rich_message"]["media"])
        return Telegram.do_api_request(telegram, method, api_kwargs, **timeouts)
    telegram.do_api_request = note
    _rich(queue, "send_message", "text",
          **{RICH_MEDIA_KEY: [InputMediaVideo(b"video", width=9, height=16, duration=3), InputMediaVideo(b"other")]})
    _run(_manager(queue, telegram))
    assert [{key: entry.get(key) for key in ("width", "height", "duration")} for entry in sent] == [
        {"width": 9, "height": 16, "duration": 3}, {"width": None, "height": None, "duration": None}]
