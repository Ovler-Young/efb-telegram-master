"""A message that the slave hands over in parts arrives as one Telegram message with its pictures in place."""
import datetime
import re
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from ehforwarderbot import Channel, MsgType, coordinator
from ehforwarderbot.chat import PrivateChat
from ehforwarderbot.status import MessageReactionsUpdate
from PIL import Image
from telegram import Animation, Chat, Document, Message, PhotoSize, Sticker
from telegram.error import RetryAfter, TimedOut

from efb_telegram_master import aggregate
from efb_telegram_master.aggregate import ANIMATION_LIMIT, member_message
from efb_telegram_master.db import MsgLog, MsgLogMember
from efb_telegram_master.live_aggregate import LiveTextAggregation
from efb_telegram_master.msg_type import TGMsgType
from efb_telegram_master.qq_sticker import VENDOR_KEY
from efb_telegram_master.queued_log import MESSAGE_PART_VENDOR_KEY, REPLY_TO_VENDOR_KEY, reply_to
from efb_telegram_master.slave_message import SlaveMessageProcessor
from tests.unit.test_live_aggregate import source
from tests.unit.test_live_aggregate_members import click, handler, incoming  # noqa: F401
from tests.unit.test_live_aggregate_runtime import complete, runtime  # noqa: F401
from tests.unit.test_live_aggregate_source import drain, fill, processor, queue_worker, remove, restart

KINDS = {".png": MsgType.Image, ".gif": MsgType.Animation, ".mp4": MsgType.Video}


def file_of(name):
    file = tempfile.NamedTemporaryFile(suffix=name)
    if name.endswith(".mp4"):
        file.write(b"a video")
    elif name.endswith(".png"):
        Image.new("RGB", (40, 40), tuple(name.encode()[:3])).save(file, "PNG")
    elif name.endswith(".gif"):  # Noise, for a size above Telegram's lower limit.
        first, second = (Image.effect_noise((160, 160), spread) for spread in (80, 90))
        first.save(file, "GIF", save_all=True, append_images=[] if name == "still.gif" else [second])
    file.seek(0)
    return file


def message_of(uid, content, **vendor_specific):
    kind = KINDS.get(content[-4:])
    message = source(uid, "" if kind else content)
    message.chat.members.append(message.author)
    message.vendor_specific = vendor_specific
    if kind:
        message.type, message.filename, message.file = kind, content, file_of(content)
        message.path = message.file.name
    return message


def send(slave_messages, uid, *contents, total=None, adapt=lambda message: None):
    for number, content in enumerate(contents, 1):
        message = message_of(uid if number == 1 else f"{uid}_{number - 1}", content.removeprefix("sticker "), **{
            MESSAGE_PART_VENDOR_KEY: {"id": uid, "number": number, "total": total or len(contents)},
            VENDOR_KEY: content.startswith("sticker ")})
        adapt(message)
        slave_messages.send_message(message)


def change(slave_messages, uid, content, adapt=lambda message: None):
    message = message_of(uid, content)
    message.edit, message.edit_media = True, content[-4:] in KINDS
    adapt(message)
    slave_messages.send_message(message)


@pytest.fixture
def shown(runtime):  # noqa: F811
    """What each Telegram message shows, by ID, with the name of every file in its place."""
    messages: dict[int, str] = {}

    def name(source, request):
        file = request.get(source.removeprefix("attach://"))
        return file.filename if file else source.removeprefix("id of ")

    def do_api_request(method, api_kwargs, **_):
        assert not isinstance(api_kwargs.get("media"), str)  # python-telegram-bot takes it for a list of files.
        message_id = api_kwargs.get("message_id") or len(messages) + 1
        answer = {"message_id": message_id, "date": 1, "chat": {"id": -100, "type": "supergroup"}}
        if "rich_message" in api_kwargs:
            rich = api_kwargs["rich_message"]
            files = [(entry["media"]["type"], name(entry["media"]["media"], api_kwargs)) for entry in rich["media"]]
            messages[message_id] = re.sub(r'<([\w-]+) src="tg://\w+\?id=(\d+)"(?:/>|></\1>)',
                                          lambda tag: f"[{files[int(tag[2])][1]}]", rich["html"])
            return {**answer, "rich_message": {"blocks": [
                {"type": kind, kind: [{"file_id": f"id of {file}"}]} for kind, file in files]}}
        kind = method.removeprefix("send").lower()
        file = api_kwargs.get("media") if kind == "editmessagemedia" else {**api_kwargs, "type": kind, "media": api_kwargs[kind]}
        saved = {"file_id": f"id of {name(file['media'], api_kwargs)}", "file_unique_id": "u", "width": 1, "height": 1,
                 "duration": 1}
        messages[message_id] = f"{file['type']} {name(file['media'], api_kwargs)}: {file['caption']}"
        return {**answer, "caption": file["caption"], file["type"]: [saved] if file["type"] == "photo" else saved}

    def answer(message_id, value, **fields):
        messages[message_id] = value
        return Message(message_id, datetime.datetime.now().astimezone(), Chat(-100, "supergroup"), **fields)

    transport = runtime.transport
    transport.do_api_request = do_api_request
    transport.send_message = lambda chat_id, text, **_: answer(len(messages) + 1, text, text=text)
    transport.edit_message_text = lambda chat_id, message_id, text, **_: answer(message_id, text, text=text)
    transport.edit_message_caption = lambda chat_id, message_id, caption, **_: answer(
        message_id, messages[message_id].split(": ")[0] + ": " + caption, caption=caption)
    transport.send_sticker = lambda chat_id, **_: answer(
        len(messages) + 1, "a sticker", sticker=Sticker("sticker", "u", 1, 1, False, False, "regular"))
    transport.send_document = lambda chat_id, **_: answer(len(messages) + 1, "a file")
    runtime.edit_message_reply_markup = lambda message_id, **_: messages.update({message_id: "a removed sticker"})
    runtime.channel.qq_stickers = SimpleNamespace(sticker=lambda file, name, shop_id: "sticker")
    return messages


def body(message):
    """A message without the header of its first member."""
    return re.sub(r"Alice: <code>[\d:]+</code>(?:\n|<br/>)?", "", message, count=1)


@pytest.mark.parametrize("contents, expected", [
    (("one\r\n", "a.png", "b.png", "\r\ntwo", "c.gif"),
     "one<tg-collage>[a.png][b.png]</tg-collage>two[c.gif]"),
    (("a.png", "b.mp4", "c.png"), "<tg-collage>[a.png][b.mp4][c.png]</tg-collage>"),
    (("one", "a.png", "two"), "photo a.png: one\ntwo"),
    (("a.mp4", "one"), "video a.mp4: one"),
    (("one", "two"), "one\ntwo"),
])
def test_the_parts_arrive_once_as_one_message(runtime, make_queue, shown, contents, expected):  # noqa: F811
    send(processor(runtime), "m", *contents)
    restart(runtime, make_queue)  # Nothing is sent yet: the files must outlive the restart.
    drain(runtime)
    assert [body(message) for message in shown.values()] == [expected]
    assert {member.slave_message_id for member in MsgLogMember.select()} == {
        "m", *(f"m_{number}" for number in range(1, len(contents)))}
    assert not list(runtime._outbound_queue.media_dir.iterdir())
    first_file = next((content for content in contents if content[-4:] in KINDS), None)
    assert MsgLog.get().file_id == (f"id of {first_file}" if first_file else None)

    send(processor(runtime), "m", *contents)  # The slave hands the same message over again.
    drain(runtime)
    assert len(shown) == 1


@pytest.mark.parametrize("file", ["a.png", "a.mp4"])
def test_a_message_marked_as_rich_is_one_with_a_single_file_too_and_stays_one(runtime, shown, file):  # noqa: F811
    runtime.channel.flag.config["text_aggregation"] = True
    slave_messages = processor(runtime)
    send(slave_messages, "m", "one\nhttps://example.com/?a=1&b=2", file,
         adapt=lambda message: message.vendor_specific[MESSAGE_PART_VENDOR_KEY].update(rich=True))
    drain(runtime)
    text = "one<br/>https://example.com/?a=1&amp;b=2"
    assert body(shown[1]) == f"{text}[{file}]"
    change(slave_messages, "m_1", "b.png")
    slave_messages.send_message(message_of("next", "two"))
    drain(runtime)
    assert [re.sub("<code>.*?</code>", "TIME", message) for message in shown.values()] == [
        f"Alice: TIME<br/>{text}[b.png]<br/>Alice: TIME<br/>two"]


@pytest.mark.parametrize("aggregation", [False, True])
@pytest.mark.parametrize("length", [1500, 5000])
@pytest.mark.parametrize("sent", [False, True])
def test_a_long_message_with_only_its_picture_marked_as_rich_stays_whole(
        runtime, shown, aggregation, length, sent):  # noqa: F811
    def mark_picture(message):
        if message.file:
            message.vendor_specific[MESSAGE_PART_VENDOR_KEY]["rich"] = True

    runtime.channel.flag.config["text_aggregation"] = aggregation
    slave_messages = processor(runtime)
    send(slave_messages, "m", "x" * length, "a.png", "two", "three", adapt=mark_picture)
    if sent:
        drain(runtime)
        assert [body(message) for message in shown.values()] == ["x" * length + "[a.png]two<br/>three"]
    change(slave_messages, "m_2", "y" * length)
    remove(slave_messages, "m_3")
    drain(runtime)
    assert [body(message) for message in shown.values()] == [
        "x" * length + "[a.png]" + "y" * length + ("<br/><s>three</s>" if sent else "")]


@pytest.mark.parametrize("size, kind", [
    (10 * 1024 * 1024, TGMsgType.Animation), (10 * 1024 * 1024 + 1, TGMsgType.Document)])
def test_a_gif_too_large_for_telegram_to_show_inside_a_text_is_a_file_there(runtime, size, kind):  # noqa: F811
    message = message_of("m", "a.gif")
    message.file.truncate(size)
    assert processor(runtime)._store_part_file(message)[0] == kind


def test_a_message_over_the_limits_becomes_several_in_order(runtime, shown):  # noqa: F811
    slave_messages = processor(runtime)
    pictures = [f"{number}.png" for number in range(100, 160)]
    send(slave_messages, "many", *pictures)
    send(slave_messages, "record", "Bob:\n", *pictures[:30], "\n- - -\nEve:\n", *pictures[30:])
    send(slave_messages, "long", "x" * 5000, "a.png", "y" * 28000, "b.png")
    drain(runtime)
    messages = [re.findall(r"\d+\.png|Bob|Eve", message) for message in shown.values()]
    assert messages[:4] == [pictures[:50], pictures[50:], ["Bob", *pictures[:30]], ["Eve", *pictures[30:]]]
    assert [len(re.findall("[xy]", message)) for message in shown.values()][4:] == [5000, 28000]


@pytest.fixture
def sent_html(runtime, shown):  # noqa: F811
    """The size of the HTML of each rich message that is sent or edited. Telegram keeps 34996 bytes of it."""
    sizes: list[int] = []
    do_api_request = runtime.transport.do_api_request

    def measure(method, api_kwargs, **kwargs):
        if "rich_message" in api_kwargs:
            sizes.append(len(api_kwargs["rich_message"]["html"].encode()))
        return do_api_request(method, api_kwargs, **kwargs)

    runtime.transport.do_api_request = measure
    return sizes


def test_a_message_with_more_bytes_than_telegram_keeps_becomes_several(runtime, shown, sent_html):  # noqa: F811
    record = [part for number, word in enumerate("中文字", 1) for part in (f"{word * 99}\n" * 50, f"{number}.png")]
    send(processor(runtime), "record", *record)  # 15,000 characters, 45,000 bytes
    drain(runtime)
    assert len(sent_html) == 2 and max(sent_html) <= aggregate.RICH_HTML_BYTES
    # The last picture stays in its text, also when the text is longer than a caption.
    assert [re.findall(r"\d\.png", message) for message in shown.values()] == [["1.png", "2.png"], ["3.png"]]
    assert [sum(message.count(word) for message in shown.values()) for word in "中文字"] == [4950] * 3


def test_a_change_that_makes_a_message_too_big_for_telegram_goes_out_on_its_own(
        runtime, shown, sent_html):  # noqa: F811
    slave_messages = processor(runtime)
    send(slave_messages, "record", "中" * 4000, "1.png", "文" * 4000, "2.png")
    drain(runtime)
    change(slave_messages, "record_2", "字" * 12000)
    drain(runtime)
    assert max(sent_html) <= aggregate.RICH_HTML_BYTES
    assert "[message moved]" in shown[1] and "2.png" in shown[1]
    assert shown[2].count("字") > 0


def test_a_delivered_message_with_more_bytes_than_telegram_keeps_still_changes(
        runtime, shown, monkeypatch):  # noqa: F811
    slave_messages = processor(runtime)
    with monkeypatch.context() as earlier_version:  # It counted characters only.
        earlier_version.setattr(aggregate, "RICH_HTML_BYTES", 10 ** 9)
        send(slave_messages, "record", "old words", "1.png", "中" * 8000, "2.png", "文" * 8000)
        drain(runtime)
    change(slave_messages, "record", "new words")
    drain(runtime)
    assert "new words" in shown[1] and "old words" not in shown[1] and len(shown) == 1
    assert not runtime._outbound_queue.has_waiting_rows()


def refuse_next(runtime, meanwhile=lambda: None):  # noqa: F811
    """Telegram answers the next message with files with a flood wait; ``meanwhile`` runs before ETM takes note of it."""
    scheduler = runtime._outbound_scheduler
    with patch.object(runtime.transport, "do_api_request", side_effect=RetryAfter(300)):
        scheduler.dispatch_once()
        assert isinstance(next(iter(scheduler.in_flight.values())).future.exception(timeout=2), RetryAfter)
    meanwhile()
    scheduler.harvest_completed()


# 20 texts and 20 GIFs in turn, and a text at the end.
GIF_RECORD = [content for number in range(10, 30) for content in (f"text {number}", f"{number}.gif")] + ["end"]
CUT = 2 * ANIMATION_LIMIT + 1  # A message also takes the text before the GIF that is too much for it.
PIECES = [GIF_RECORD[:CUT], *(GIF_RECORD[start:start + 2 * ANIMATION_LIMIT]
                              for start in range(CUT, len(GIF_RECORD), 2 * ANIMATION_LIMIT))]


def words(shown):
    return [re.findall(r"text \d+|\d+\.gif|end|later|a sticker", message) for message in shown.values()]


@pytest.fixture
def without_limit(monkeypatch):
    """Lets every message have all its GIFs, as in an earlier version, until it is undone."""
    with monkeypatch.context() as earlier_version:
        earlier_version.setattr(LiveTextAggregation, "fits", lambda *_, **__: True)
        yield earlier_version


@pytest.mark.parametrize("between", ["nothing", "a restart", "a flood wait"])
@pytest.mark.parametrize("stored_by_an_earlier_version", [False, True])
def test_a_message_with_many_gifs_becomes_several_in_order(
        runtime, make_queue, shown, without_limit, stored_by_an_earlier_version, between):  # noqa: F811
    runtime.channel.flag.config["text_aggregation"] = True
    if not stored_by_an_earlier_version:
        without_limit.undo()
    send(processor(runtime), "m", *GIF_RECORD)
    without_limit.undo()
    for number in range(1, len(PIECES)):
        complete(runtime)
        if between == "a restart":
            restart(runtime, make_queue)
        elif between == "a flood wait":
            refuse_next(runtime)
        assert words(shown) == PIECES[:number]
    processor(runtime).send_message(message_of("later", "later"))
    drain(runtime)
    assert words(shown) == [*PIECES[:-1], [*PIECES[-1], "later"]]
    assert MsgLogMember.select().count() == len(GIF_RECORD) + 1
    assert not list(runtime._outbound_queue.media_dir.iterdir())


@pytest.mark.parametrize("restarted", [False, True])
def test_what_waited_for_a_message_with_many_gifs_follows_its_last_piece(
        runtime, make_queue, shown, without_limit, restarted):  # noqa: F811
    runtime.channel.flag.config["text_aggregation"] = True
    slave_messages = processor(runtime)
    send(slave_messages, "m", *GIF_RECORD, "sticker b.png")
    without_limit.undo()
    complete(runtime)
    if restarted:
        restart(runtime, make_queue)
    slave_messages.send_message(message_of("later", "later"))
    drain(runtime)
    assert words(shown) == [*PIECES[:-1], [*PIECES[-1], "later"], ["a sticker"]]


def test_an_edit_and_a_text_between_the_pieces_of_a_message_with_many_gifs(
        runtime, shown, without_limit):  # noqa: F811
    runtime.channel.flag.config["text_aggregation"] = True
    slave_messages = processor(runtime)
    send(slave_messages, "m", *GIF_RECORD)
    without_limit.undo()
    for _ in PIECES[:-1]:
        complete(runtime)
    change(slave_messages, f"m_{len(GIF_RECORD) - len(PIECES[-1]) - 1}", "text 99")
    slave_messages.send_message(message_of("later", "later"))
    drain(runtime)
    assert words(shown) == [*PIECES[:-2], [*PIECES[-2][:-1], "text 99"], [*PIECES[-1], "later"]]


def test_a_recall_stops_the_pieces_that_are_not_sent_yet(runtime, shown, without_limit):  # noqa: F811
    slave_messages = processor(runtime)
    send(slave_messages, "m", *GIF_RECORD)
    without_limit.undo()
    complete(runtime)
    remove(slave_messages, "m")
    drain(runtime)
    assert words(shown) == [PIECES[0]]
    assert "<s>text 10</s>" in shown[1]


def test_a_change_made_before_a_message_with_many_gifs_was_split_is_not_lost(runtime, shown, without_limit):  # noqa: F811
    slave_messages = processor(runtime)
    runtime.sender_id = "auxiliary"
    send(slave_messages, "m", *GIF_RECORD)
    refuse_next(runtime, meanwhile=lambda: change(slave_messages, "m", "text 99"))
    without_limit.undo()
    drain(runtime)
    assert words(shown) == [["text 99", *PIECES[0][1:]], *PIECES[1:]]


def test_a_delivered_message_with_many_gifs_still_changes(runtime, shown, without_limit):  # noqa: F811
    slave_messages = processor(runtime)
    send(slave_messages, "m", *GIF_RECORD)
    drain(runtime)
    without_limit.undo()
    change(slave_messages, "m", "text 99")
    drain(runtime)
    assert words(shown) == [["text 99", *GIF_RECORD[1:]]]
    remove(slave_messages, "m")
    drain(runtime)
    assert "<s>text 99</s>" in shown[1] and "<s>end</s>" in shown[1] and len(shown) == 1


def test_the_parts_that_came_are_sent_if_the_last_one_never_comes(runtime, shown, monkeypatch):  # noqa: F811
    monkeypatch.setattr(SlaveMessageProcessor, "PARTS_WAIT_SECONDS", 0.2)
    send(processor(runtime), "m", "one", "a.png", total=3)
    drain(runtime)
    assert not shown
    time.sleep(0.5)
    drain(runtime)
    assert [body(message) for message in shown.values()] == ["photo a.png: one"]


def test_a_sticker_between_the_parts_holds_up_none_of_them(runtime, shown):  # noqa: F811
    slave_messages = processor(runtime)
    send(slave_messages, "m", "one", "a.png", "sticker b.png", "c.png", "two")
    drain(runtime)
    assert [body(message) for message in shown.values()] == ["photo a.png: one", "photo c.png: two", "a sticker"]


@pytest.mark.parametrize("state", ["waiting", "queued", "sent"])
def test_a_recall_takes_away_every_part(runtime, shown, state):  # noqa: F811
    slave_messages = processor(runtime)
    send(slave_messages, "m", "one", "a.png", "b.png", "sticker c.png", "two", total=6 if state == "waiting" else None)
    if state == "sent":
        drain(runtime)
    remove(slave_messages, "m")
    drain(runtime)
    if state != "sent":
        assert not shown
        return
    assert [body(message) for message in shown.values()] == [
        "<s>one</s><tg-collage>[a.png][b.png]</tg-collage>", "<s>two</s>", "a removed sticker"]


def test_a_part_changes_in_its_place(runtime, shown):  # noqa: F811
    slave_messages = processor(runtime)
    send(slave_messages, "m", "missing", "a.png", "old.png", "two")
    send(slave_messages, "n", "one", "old.png")
    drain(runtime)
    change(slave_messages, "m_2", "b.png")
    change(slave_messages, "m", "c.png")
    change(slave_messages, "m_3", "three")
    change(slave_messages, "n_1", "still.gif")
    drain(runtime)
    assert [body(message) for message in shown.values()] == [
        "<tg-collage>[c.png][a.png][b.png]</tg-collage>three", "photo still.gif: one"]


def test_a_second_picture_for_a_photo_with_a_caption_is_a_message_of_its_own(runtime, shown):  # noqa: F811
    runtime.transport.send_photo = lambda chat_id, photo, **_: Message(
        9, datetime.datetime.now().astimezone(), Chat(-100, "supergroup"), photo=[PhotoSize("b", "u", 1, 1)])
    slave_messages = processor(runtime)
    send(slave_messages, "m", "missing", "a.png")
    drain(runtime)
    change(slave_messages, "m", "b.png")
    drain(runtime)
    assert body(shown[1]) == "photo a.png: [message moved]"
    assert MsgLog.get(MsgLog.master_msg_id == "-100.9").file_id == "b"


@pytest.mark.parametrize("kind, as_file, sent", [
    (MsgType.Image, False, {"photo": [PhotoSize("late", "u", 1, 1)]}),
    (MsgType.Animation, False, {"animation": Animation("late", "u", 1, 1, 1)}),
    (MsgType.Image, True, {"document": Document("late", "u")}),
])
def test_a_late_picture_that_its_message_cannot_take_arrives_when_the_chat_action_fails(
        runtime, shown, kind, as_file, sent):  # noqa: F811
    setattr(runtime.transport, f"send_{next(iter(sent))}", lambda chat_id, *_, **__: Message(
        9, datetime.datetime.now().astimezone(), Chat(-100, "supergroup"), **sent))
    slave_messages = processor(runtime)
    send(slave_messages, "m", "[Hello]", "a.png")
    drain(runtime)
    runtime.channel.flag.config["send_image_as_file"] = as_file
    runtime.send_chat_action = Mock(side_effect=TimedOut())
    fill(slave_messages, "m", kind)
    drain(runtime)
    assert body(shown[1]) == "photo a.png: [message moved]"
    assert MsgLog.get(MsgLog.master_msg_id == "-100.9").file_id == "late"


@pytest.mark.parametrize("contents, first_change, later_changes, expected", [
    (("one", "a.png", "missing"), None, {"m_2": "b.png"}, ["photo a.png: one\n[message moved]", "photo b.png: Alice:"]),
    (("missing", "missing"), None, {"m": "a.png", "m_1": "b.png"},
     ["photo a.png: [message moved]", "photo b.png: Alice:"]),
    (("missing", "missing", "two"), ("m", "a.png"), {"m_1": "b.png", "m_2": "three"},
     ["photo a.png: [message moved]\nthree", "photo b.png: Alice:"]),
    (("one", "a.png"), None, {"m": "x" * 1500}, ["photo a.png: [message moved]", "Alice:\n" + "x" * 1500]),
])
def test_a_change_is_not_lost_while_the_message_becomes_a_photo(
        runtime, shown, contents, first_change, later_changes, expected):  # noqa: F811
    slave_messages, scheduler = processor(runtime), runtime._outbound_scheduler
    send(slave_messages, "m", *contents)
    if first_change:
        drain(runtime)
        change(slave_messages, *first_change)
    scheduler.dispatch_once()
    next(iter(scheduler.in_flight.values())).future.result(timeout=2)
    for uid, content in later_changes.items():
        change(slave_messages, uid, content)
    scheduler.harvest_completed()
    drain(runtime)
    assert [body(message) for message in shown.values()] == expected


def test_a_text_and_a_repeated_picture_join_the_message(runtime, shown):  # noqa: F811
    runtime.channel.flag.config["text_aggregation"] = True
    slave_messages = processor(runtime)
    send(slave_messages, "m", "one", "a.png", "b.png")
    drain(runtime)
    slave_messages.send_message(message_of("next", "b.png"))
    drain(runtime)
    slave_messages.send_message(message_of("text", "two"))
    drain(runtime)
    assert re.sub("<code>.*?</code>", "TIME", shown[1]) == (
        "Alice: TIME<br/>one<tg-collage>[a.png][b.png]</tg-collage>"
        "<br/>Alice: TIME<br/>(+1)<br/><br/>Alice: TIME<br/>two")
    assert len(shown) == 1


REPLY = "「Bob：how much?」\n- - - - -\n20"


def test_a_single_reply_is_logged_with_the_answered_message_and_sent_like_any_text(runtime, monkeypatch):  # noqa: F811
    monkeypatch.setattr(coordinator, "master", Mock(spec=Channel, channel_id="tests.master"), raising=False)
    slave_messages = processor(runtime)
    for uid, mark in (("text", {}), ("reply", {REPLY_TO_VENDOR_KEY: "group_-5"})):
        slave_messages.send_message(message_of(uid, REPLY, **mark))
        drain(runtime)
    as_text, as_reply = runtime.transport.calls
    assert as_reply == as_text

    def answered():
        return {row.slave_message_id: row._misc().get("reply_to") for row in MsgLog.select()}

    assert answered() == {"text": None, "reply": "group_-5"}
    # A reaction writes the row again from what it holds.
    message = message_of("reply", REPLY)
    slave_messages.chat_manager.get_chat = lambda *_, **__: message.chat
    slave_messages.chat_manager.get_chat_member = lambda *_, **__: message.author
    with queue_worker(runtime):
        slave_messages.update_reactions(MessageReactionsUpdate(message.chat, "reply", {"👍": [message.author]}))
    assert "👍" in MsgLog.get(MsgLog.slave_message_id == "reply")._misc()["reactions"]
    assert answered() == {"text": None, "reply": "group_-5"}


def test_every_part_of_a_reply_is_logged_with_the_answered_message(runtime, make_queue, shown):  # noqa: F811
    runtime.channel.flag.config["text_aggregation"] = True
    slave_messages = processor(runtime)
    send(slave_messages, "m", REPLY, "a.png", "old.png",
         adapt=lambda message: message.vendor_specific.update({REPLY_TO_VENDOR_KEY: "group_-5"}))
    restart(runtime, make_queue)
    drain(runtime)
    slave_messages.send_message(message_of("next", "two"))
    change(slave_messages, "m_2", "b.png")  # The edit does not say that the message is a reply.
    drain(runtime)
    assert [re.sub("<code>.*?</code>", "TIME", message) for message in shown.values()] == [
        "Alice: TIME<br/>" + REPLY.replace("\n", "<br/>") + "<tg-collage>[a.png][b.png]</tg-collage>"
        "<br/>Alice: TIME<br/>two"]
    assert {child["source_id"]: reply_to(member_message(child)) for child in MsgLog.get().aggregate["children"]} == {
        "m": "group_-5", "m_1": "group_-5", "m_2": "group_-5", "next": None}


def test_a_new_private_message_with_the_id_of_an_old_one_is_sent(runtime, shown):  # noqa: F811
    def from_the_user(message):
        message.chat = PrivateChat(module_id="tests.source", uid="alice", name="Alice", with_self=True)
        message.author = message.chat.self

    slave_messages = processor(runtime)
    for text in ("one", "two", "two"):
        send(slave_messages, "m", text, f"{text}.png", adapt=from_the_user)
        drain(runtime)
    assert [body(message) for message in shown.values()] == ["photo one.png: one", "photo two.png: two"]


def test_a_reply_goes_to_the_first_part_and_rm_removes_all(runtime, handler, shown, monkeypatch):  # noqa: F811
    slave_messages = processor(runtime)
    handler.channel.slave_messages = slave_messages
    send(slave_messages, "m", "one", "a.png", "b.png", "two")
    drain(runtime)
    target = Message(1, datetime.datetime.now().astimezone(), Chat(-100, "supergroup"))
    handler.msg(incoming(target), SimpleNamespace())
    assert [message.target.uid for message in handler.sent] == ["m"] and not handler.notices

    monkeypatch.setattr(coordinator, "send_status", Mock())
    handler.delete_message(incoming(target, "/rm"), SimpleNamespace())
    drain(runtime)
    assert coordinator.send_status.call_args.args[0].message.uid == "m"
    assert body(shown[1]) == "<s>one</s><tg-collage>[a.png][b.png]</tg-collage><s>two</s>"


def test_the_menu_lists_a_message_once_beside_the_text_of_another_sender(runtime, handler, shown):  # noqa: F811
    runtime.channel.flag.config["text_aggregation"] = True
    slave_messages = processor(runtime)
    send(slave_messages, "m", "a.png", "one", "b.png", "two")
    other = source("other", "three", "Bob")
    other.chat.members.append(other.author)
    slave_messages.send_message(other)
    drain(runtime)
    handler.msg(incoming(Message(1, datetime.datetime.now().astimezone(), Chat(-100, "supergroup"))), SimpleNamespace())
    keyboard = handler.notices[-1].reply_markup.inline_keyboard
    assert [row[0].text for row in keyboard[:-1]] == ["Alice: one two", "Bob: three"]
    click(handler, choice=0)
    assert [message.target.uid for message in handler.sent] == ["m"]
