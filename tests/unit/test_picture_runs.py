"""The pictures one sender posts shortly after each other share a Telegram message."""
# ruff: noqa: F811 (the fixtures from other modules)
import contextlib
import datetime
import os
import pickle
import re
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from ehforwarderbot import Channel, coordinator
from ehforwarderbot.chat import ChatMember, PrivateChat
from ehforwarderbot.status import MessageReactionsUpdate, MessageRemoval
from PIL import Image
from telegram import (
    Animation,
    Chat,
    Document,
    InputFile,
    Message,
    PhotoSize,
    Update,
    User,
)
from telegram.constants import FileSizeLimit
from telegram.error import BadRequest, RetryAfter

from efb_telegram_master import TelegramChannel
from efb_telegram_master.aggregate import ANIMATION_LIMIT
from efb_telegram_master.db import MsgLog
from efb_telegram_master.qq_sticker import VENDOR_KEY
from efb_telegram_master.slave_message import SlaveMessageProcessor
from tests.unit.test_live_aggregate_members import handler, incoming  # noqa: F401
from tests.unit.test_live_aggregate_runtime import complete, runtime  # noqa: F401
from tests.unit.test_live_aggregate_source import drain, processor, remove, restart
from tests.unit.test_message_parts import body, change, message_of, send, shown  # noqa: F401

SENT_TIME = SlaveMessageProcessor.SENT_TIME_VENDOR_KEY


@pytest.fixture
def chat(runtime, shown, monkeypatch):
    """What each message in the Telegram chat shows, by ID. A deleted message leaves None."""
    monkeypatch.setattr(coordinator, "master", SimpleNamespace(channel_id="tests.master", bot_manager=runtime), raising=False)
    runtime.channel.flag.config.update(text_aggregation=True, text_aggregation_window_seconds=0)

    def answer(value, **fields):
        shown[len(shown) + 1] = value
        return Message(len(shown), datetime.datetime.now().astimezone(), Chat(-100, "supergroup"), **fields)

    def send_photo(chat_id, photo, caption, reply_to_message_id=None, **_):
        name = bytes(Image.open(photo.input_file_content).getpixel((0, 0))).decode() + "ng"  # The colour tells which picture it is.
        quote = f"to {reply_to_message_id} " if reply_to_message_id else ""
        return answer(f"{quote}photo {name}: {caption}", caption="", photo=[PhotoSize(f"id of {name}", "u", 1, 1)])

    runtime.transport.send_photo = send_photo
    runtime.transport.send_animation = lambda chat_id, animation, caption, **_: answer(
        f"animation {animation.filename}: {caption}", caption="",
        animation=Animation(f"id of {animation.filename}", "u", 1, 1, 1))
    runtime.transport.send_document = lambda chat_id, document, caption, **_: answer(
        f"document {document.filename}: {caption}", caption="", document=Document(f"id of {document.filename}", "u"))
    runtime.transport.delete_message = lambda chat_id, message_id: shown.update({message_id: None}) or True
    return shown


def post(slave_messages, uid, at, content=None, author="Alice", adapt=lambda message: None, **vendor_specific):
    message = message_of(uid, content or f"{uid}.png", **{SENT_TIME: 1000 + at}, **vendor_specific)
    message.author = ChatMember(message.chat, uid=author.lower(), name=author)
    message.chat.members.append(message.author)
    adapt(message)
    slave_messages.send_message(message)


def visible(messages):
    return [body(message) for message in messages.values() if message is not None]


@contextlib.contextmanager
def during_the_next_call(runtime):
    """Telegram has carried out the next queued call, and the bot does not know it yet."""
    scheduler = runtime._outbound_scheduler
    scheduler.dispatch_once()
    next(iter(scheduler.in_flight.values())).future.exception(timeout=2)
    yield
    scheduler.harvest_completed()


@pytest.mark.parametrize("aggregated", [True, False])
@pytest.mark.parametrize("times, expected", [
    ([0], ["photo a.png: Alice:\n🖼️"]),
    ([0, 1], ["<tg-collage>[a.png][b.png]</tg-collage>"]),
    ([0, 14, 29], ["<tg-collage>[a.png][b.png][c.png]</tg-collage>"]),
    ([0, 16], ["photo a.png: Alice:\n🖼️", "photo b.png: Alice:\n🖼️"]),
    ([0, 9, 18, 27, 36, 45, 54, 63], ["<tg-collage>[a.png][b.png][c.png][d.png][e.png][f.png][g.png][h.png]</tg-collage>"]),
    ([3, 1, 2], ["<tg-collage>[b.png][a.png][c.png]</tg-collage>"]),
])
def test_pictures_at_most_15_seconds_apart_share_a_message(runtime, chat, aggregated, times, expected):
    runtime.channel.flag.config["text_aggregation"] = aggregated
    slave_messages = processor(runtime)
    for uid, at in zip("abcdefgh", times):
        post(slave_messages, uid, at)
        drain(runtime)
    assert visible(chat) == expected
    assert MsgLog.select().count() == len(expected)
    for uid, at in zip("abcdefgh", times):  # The same messages come once more.
        post(slave_messages, uid, at)
        drain(runtime)
    assert visible(chat) == expected
    assert not list(runtime._outbound_queue.media_dir.iterdir())


def over_the_size_limit(message):
    if message.path:
        os.truncate(message.path, FileSizeLimit.PHOTOSIZE_UPLOAD + 1)


def test_pictures_too_large_for_a_photo_arrive_as_smaller_ones(runtime, chat):
    slave_messages = processor(runtime)
    originals = []

    def keep(message):
        over_the_size_limit(message)
        originals.append((message, message.file, message.path))

    post(slave_messages, "a", 0, adapt=keep)
    drain(runtime)
    assert visible(chat)[0].startswith("photo ")
    post(slave_messages, "b", 1, adapt=keep)
    send(slave_messages, "m", "look", "c.png", "and", "d.png", adapt=keep)
    drain(runtime)
    change(slave_messages, "m_1", "e.png", adapt=keep)
    drain(runtime)
    small = r"\[tmp\w+\.jpg]"
    assert re.fullmatch(rf"<tg-collage>\[.*?]{small}</tg-collage>", visible(chat)[0])
    assert re.fullmatch(rf"look{small}and{small}", visible(chat)[1])
    assert all((message.file, message.path) == (file, path) for message, file, path in originals)


@pytest.mark.parametrize("adapt", [
    lambda message: Image.new("RGB", (30, 300)).save(message.path, "PNG"),
    lambda message: Image.new("1", (8400, 2400)).save(message.path, "PNG"),
    lambda message: Image.new("1", (15000, 15000)).save(message.path, "PNG"),
    lambda message: (os.truncate(message.path, 0), over_the_size_limit(message)),
], ids=["thin", "thin once it is smaller", "too many pixels", "unreadable"])
def test_a_run_goes_on_after_a_first_picture_that_is_sent_as_a_file(runtime, chat, adapt):
    slave_messages = processor(runtime)
    post(slave_messages, "a", 0, adapt=adapt)
    drain(runtime)
    assert visible(chat) == ["document a.png: Alice:\n🖼️"]
    for uid, at in (("b", 1), ("c", 2)):
        post(slave_messages, uid, at)
        drain(runtime)
    assert visible(chat) == ["[a.png]<tg-collage>[b.png][c.png]</tg-collage>"]


def test_the_pictures_that_wait_go_out_together(runtime, make_queue, chat):
    slave_messages = processor(runtime)
    for uid, at in zip("abdc", (0, 1, 3, 2)):
        post(slave_messages, uid, at)
    restart(runtime, make_queue)
    drain(runtime)
    assert list(chat) == [1] and re.sub(r"tmp\w+", "a", visible(chat)[0]) == "<tg-collage>[a.png][b.png][c.png][d.png]</tg-collage>"


def test_gifs_and_messages_with_several_pictures_join(runtime, chat):
    slave_messages = processor(runtime)

    def sent_at(at):
        return lambda message: message.vendor_specific.update({SENT_TIME: 1000 + at})

    post(slave_messages, "a", 0, "a.gif")
    drain(runtime)
    send(slave_messages, "m", "b.png", "look", "c.png", adapt=sent_at(10))
    drain(runtime)
    post(slave_messages, "d", 20)
    drain(runtime)
    send(slave_messages, "n", "text", "e.png", adapt=sent_at(100))
    drain(runtime)
    post(slave_messages, "f", 110)
    drain(runtime)
    assert [re.sub("Alice: <code>.*?</code>", "HEADER", message) for message in visible(chat)] == [
        "<tg-collage>[a.gif][b.png]</tg-collage>look<tg-collage>[c.png][d.png]</tg-collage>",
        "text<tg-collage>[e.png][f.png]</tg-collage>"]


def telegram_message(manager, replied_to=None):
    chat = Chat(-100, "supergroup")
    old = Message(replied_to, datetime.datetime.now().astimezone(), chat) if replied_to else None
    manager.me = None
    # A reply in a group without topics names the first message of its reply chain as the thread.
    TelegramChannel.observe_aggregation_boundary(SimpleNamespace(bot_manager=manager), Update(1, message=Message(
        500, datetime.datetime.now().astimezone(), chat, from_user=User(1, "Admin", False), reply_to_message=old,
        message_thread_id=replied_to)), None)


@pytest.mark.parametrize("between", [
    lambda runtime, slave_messages: post(slave_messages, "x", 1, "a text", author="Bob"),
    lambda runtime, slave_messages: post(slave_messages, "x", 1, author="Bob"),
    lambda runtime, slave_messages: post(slave_messages, "x", 1, **{VENDOR_KEY: True}),
    lambda runtime, slave_messages: telegram_message(runtime),
    lambda runtime, slave_messages: telegram_message(runtime, replied_to=1),
], ids=["text", "picture", "sticker", "from Telegram", "reply from Telegram"])
@pytest.mark.parametrize("delivered", [True, False])
def test_another_message_in_between_ends_the_run(runtime, chat, between, delivered):
    slave_messages = processor(runtime)
    post(slave_messages, "a", 0)
    if delivered:
        drain(runtime)
    between(runtime, slave_messages)
    post(slave_messages, "b", 2)
    drain(runtime)
    post(slave_messages, "c", 3)
    drain(runtime)
    messages = visible(chat)
    assert "a.png" in messages[0] and messages[-1] == "<tg-collage>[b.png][c.png]</tg-collage>"


def test_a_run_that_ends_while_the_next_picture_is_stored_leaves_no_file(runtime, chat):
    slave_messages = processor(runtime)
    post(slave_messages, "a", 0)
    drain(runtime)
    store = slave_messages._store_part_file

    def end_the_run_meanwhile(message):
        stored = store(message)
        telegram_message(runtime)
        return stored

    slave_messages._store_part_file = end_the_run_meanwhile
    post(slave_messages, "b", 1)
    drain(runtime)
    assert visible(chat) == ["photo a.png: Alice:\n🖼️", "photo b.png: Alice:\n🖼️"]
    assert not list(runtime._outbound_queue.media_dir.iterdir())


def test_a_full_message_starts_a_new_one(runtime, chat):
    slave_messages = processor(runtime)
    send(slave_messages, "m", *["m.png"] * 49, adapt=lambda message: message.vendor_specific.update({SENT_TIME: 1000}))
    drain(runtime)
    for uid, at in zip("abc", (1, 2, 3)):
        post(slave_messages, uid, at)
        drain(runtime)
    assert [message.count(".png]") for message in visible(chat)] == [50, 2]


@pytest.mark.parametrize("together", [True, False])
def test_a_run_has_any_number_of_gifs_and_uploads_few_at_once(runtime, make_queue, chat, together):
    slave_messages, send_request, uploads = processor(runtime), runtime.transport.do_api_request, []

    def count_uploads(method, api_kwargs, **request):
        uploads.append(sum(isinstance(value, InputFile) for value in api_kwargs.values()))
        return send_request(method, api_kwargs, **request)

    runtime.transport.do_api_request = count_uploads
    names = [f"{number}.gif" for number in range(2 * ANIMATION_LIMIT + 2)]
    for at, name in enumerate(names):
        post(slave_messages, name, at, name)
        if not together or name == names[0]:
            drain(runtime)
    restart(runtime, make_queue)
    drain(runtime)
    assert visible(chat) == ["<tg-collage>" + "".join(f"[{name}]" for name in names) + "</tg-collage>"]
    assert uploads == ([ANIMATION_LIMIT, ANIMATION_LIMIT, 1] if together else [1] * (len(names) - 1))


def test_a_text_and_the_same_picture_again_join_a_run(runtime, chat):
    slave_messages = processor(runtime)
    for uid, at, content in (("a", 0, "a.png"), ("t", 5, "one"), ("b", 10, "b.png"), ("again", 22, "b.png"), ("c", 34, "c.png")):
        post(slave_messages, uid, at, content)
        drain(runtime)
    assert [re.sub("Alice: <code>.*?</code>(?:<br/>)?", "HEADER ", message) for message in visible(chat)] == [
        "[a.png]<br/>HEADER one<br/><br/>HEADER [b.png]<br/>HEADER (+1)<br/><br/>HEADER [c.png]"]


def react(runtime, slave_messages, uid):
    runtime._runtime = SimpleNamespace(call=lambda downloaded, timeout: None)
    runtime.get_file = lambda *_, **__: SimpleNamespace(
        file_path="a.png", file_size=1, download_to_memory=lambda out: out.write(b"the picture"))
    message = message_of(uid, "")
    slave_messages.update_reactions(MessageReactionsUpdate(chat=message.chat, msg_id=uid, reactions={"👍": [message.author]}))


@pytest.mark.parametrize("change_photo, first", [
    (lambda runtime, slave_messages: remove(slave_messages, "a"), "photo a.png: Alice:\n"),
    (lambda runtime, slave_messages: react(runtime, slave_messages, "a"), "photo a.png: Alice: 🖼️ [👍×1]"),
    (lambda runtime, slave_messages: telegram_message(runtime, replied_to=1), "photo a.png: Alice:\n🖼️"),
], ids=["recalled", "reaction", "reply"])
@pytest.mark.parametrize("second_is_queued", [True, False])
def test_a_photo_that_changed_or_was_answered_stays(runtime, chat, change_photo, first, second_is_queued):
    slave_messages = processor(runtime)
    runtime.edit_message_caption = lambda chat_id, message_id, caption, prefix="", suffix="", **_: chat.update(
        {message_id: "photo a.png: " + " ".join(filter(None, (prefix, caption, suffix)))})
    post(slave_messages, "a", 0)
    drain(runtime)
    if second_is_queued:
        post(slave_messages, "b", 1)
        change_photo(runtime, slave_messages)
    else:
        change_photo(runtime, slave_messages)
        post(slave_messages, "b", 1)
    drain(runtime)
    post(slave_messages, "c", 2)
    drain(runtime)
    assert visible(chat)[0] == first
    if second_is_queued and first == "photo a.png: Alice:\n🖼️":
        assert len(visible(chat)) == 3  # The message from Telegram ended the run as well.
    else:
        assert visible(chat)[1:] == ["<tg-collage>[b.png][c.png]</tg-collage>"]


@pytest.mark.parametrize("when", ["before the next picture", "while it is queued", "while the photo is replaced"])
def test_a_photo_with_a_text_stays_after_a_reaction(runtime, chat, when):
    slave_messages = processor(runtime)
    post(slave_messages, "a", 0)
    drain(runtime)
    post(slave_messages, "t", 1, "one")
    drain(runtime)
    if when == "before the next picture":
        react(runtime, slave_messages, "a")
    post(slave_messages, "b", 2)
    if when == "while it is queued":
        react(runtime, slave_messages, "a")
    if when == "while the photo is replaced":
        with during_the_next_call(runtime):
            react(runtime, slave_messages, "a")
    drain(runtime)
    photo, new = visible(chat)
    assert photo.startswith("photo a.png: ") and photo.endswith("one") and "b.png" in new


@pytest.mark.parametrize("meanwhile, expected", [
    (lambda runtime, slave_messages: remove(slave_messages, "a"),
     ["[message removed][a.png]<br/>HEADER [b.png]"]),
    (lambda runtime, slave_messages: remove(slave_messages, "b"),
     ["[a.png]<br/>HEADER [message removed][b.png]"]),
    (lambda runtime, slave_messages: change(slave_messages, "a", "x.png"), ["<tg-collage>[x.png][b.png]</tg-collage>"]),
    (lambda runtime, slave_messages: post(slave_messages, "c", 2), ["<tg-collage>[a.png][b.png][c.png]</tg-collage>"]),
    (lambda runtime, slave_messages: telegram_message(runtime, replied_to=1),
     ["photo a.png: Alice:\n🖼️", "<tg-collage>[a.png][b.png]</tg-collage>"]),
], ids=["first recalled", "second recalled", "first changed", "third picture", "reply from Telegram"])
def test_a_change_during_the_replacement_is_kept(runtime, make_queue, chat, meanwhile, expected):
    slave_messages = processor(runtime)
    post(slave_messages, "a", 0)
    drain(runtime)
    post(slave_messages, "b", 1)
    with during_the_next_call(runtime):
        meanwhile(runtime, slave_messages)
    restart(runtime, make_queue)  # The new message is saved, and the photo is not deleted yet.
    drain(runtime)
    assert [re.sub("Alice: <code>.*?</code>(?:<br/>)?", "HEADER ", message) for message in visible(chat)] == expected
    assert not list(runtime._outbound_queue.media_dir.iterdir())


@pytest.mark.parametrize("change_picture", [
    lambda slave_messages: remove(slave_messages, "b"),
    lambda slave_messages: change(slave_messages, "b", "x.png"),
], ids=["recalled", "changed"])
def test_a_waiting_picture_that_changed_leaves_no_file(runtime, chat, change_picture):
    slave_messages = processor(runtime)
    for uid, at in zip("abc", (0, 1, 2)):
        post(slave_messages, uid, at)
    change_picture(slave_messages)
    drain(runtime)
    assert not list(runtime._outbound_queue.media_dir.iterdir())


def test_a_waiting_picture_that_becomes_one_gif_too_many_keeps_its_place(runtime, chat):
    slave_messages, names = processor(runtime), [f"{number}.gif" for number in range(ANIMATION_LIMIT)]
    for at, name in enumerate(["a.png", *names]):
        post(slave_messages, name, at, name)
    change(slave_messages, "a.png", "x.gif")
    drain(runtime)
    first, last = visible(chat)
    assert first == "<tg-collage>" + "".join(f"[{name}]" for name in ["x.gif", *names[:-1]]) + "</tg-collage>"
    assert last.startswith(f"animation {names[-1]}: ")
    assert not list(runtime._outbound_queue.media_dir.iterdir())


def test_the_new_message_takes_the_changes_of_an_answered_photo(runtime, chat):
    slave_messages = processor(runtime)
    post(slave_messages, "a", 0)
    post(slave_messages, "b", 1)
    remove(slave_messages, "b")  # The first picture goes out alone after it was joined by another one.
    drain(runtime)
    post(slave_messages, "c", 2)
    with during_the_next_call(runtime):
        telegram_message(runtime, replied_to=1)
    drain(runtime)
    remove(slave_messages, "a")
    drain(runtime)
    photo, new = visible(chat)
    assert photo.startswith("photo ") and "[message removed][" in new and "[c.png]" in new


def test_a_recall_while_a_text_joins_the_photo_keeps_the_text(runtime, chat):
    slave_messages = processor(runtime)
    post(slave_messages, "a", 0)
    drain(runtime)
    post(slave_messages, "b", 1, "hello")
    with during_the_next_call(runtime):
        remove(slave_messages, "a")
    drain(runtime)
    assert len(chat) == 1 and "[message removed]" in chat[1] and "hello" in chat[1]


def test_a_reply_to_the_photo_that_waits_for_its_deletion_keeps_it(runtime, chat):
    slave_messages = processor(runtime)
    post(slave_messages, "a", 0)
    drain(runtime)
    post(slave_messages, "b", 1)
    complete(runtime)
    telegram_message(runtime, replied_to=1)
    drain(runtime)
    assert visible(chat) == ["photo a.png: Alice:\n🖼️", "<tg-collage>[a.png][b.png]</tg-collage>"]


def test_a_refused_deletion_is_not_repeated(runtime, chat):
    tries, failures = [], []

    def refuse(chat_id, message_id):
        tries.append(message_id)
        raise BadRequest("Message can't be deleted")

    runtime.transport.delete_message = refuse
    runtime._outbound_queue.observe_metrics = lambda observe: observe(
        Mock(record_failure=lambda priority, operation, kind: failures.append((operation, kind))))
    slave_messages = processor(runtime)
    for uid, at in zip("abc", (0, 1, 2)):
        post(slave_messages, uid, at)
        while runtime._outbound_queue.has_waiting_rows():
            with during_the_next_call(runtime):
                pass
    assert visible(chat) == ["photo a.png: Alice:\n🖼️", "<tg-collage>[a.png][b.png][c.png]</tg-collage>"]
    assert tries == [1] and failures == [("delete_message", "execution"), ("delete_message", "terminal")]


@pytest.mark.parametrize("next_bot, expected", [
    (None, ["<tg-collage>[a.png][b.png][c.png]</tg-collage>"]),
    ("700", ["photo a.png: Alice:\n🖼️", "<tg-collage>[b.png][c.png]</tg-collage>"]),
])
def test_the_pictures_after_a_flood_wait_go_out_as_one_message(runtime, chat, next_bot, expected):
    slave_messages, send_request = processor(runtime), runtime.transport.do_api_request
    post(slave_messages, "a", 0)
    drain(runtime)

    def flood_wait(*_, **__):
        raise RetryAfter(0)

    runtime.transport.do_api_request = flood_wait
    post(slave_messages, "b", 1)
    with during_the_next_call(runtime):
        runtime.transport.do_api_request, runtime.sender_id = send_request, next_bot  # Only this bot can send now.
    post(slave_messages, "c", 2)
    drain(runtime)
    assert visible(chat) == expected and len(chat) == 2


@pytest.mark.parametrize("next_bot, expected", [
    (None, ["HEADER [message removed][x.png]<br/>HEADER [z.png]"]),
    ("700", ["photo x.png: HEADER [message removed]", "photo z.png: HEADER "]),
])
def test_changes_during_a_flood_wait_are_shown_where_the_picture_ends_up(runtime, chat, next_bot, expected):
    slave_messages, send_request = processor(runtime), runtime.transport.do_api_request
    post(slave_messages, "a", 0)
    drain(runtime)

    def flood_wait(*_, **__):
        raise RetryAfter(0)

    runtime.transport.do_api_request = flood_wait
    post(slave_messages, "b", 1)
    with during_the_next_call(runtime):
        change(slave_messages, "a", "x.png")
        change(slave_messages, "b", "y.png")
        runtime.transport.do_api_request, runtime.sender_id = send_request, next_bot
    remove(slave_messages, "a")
    change(slave_messages, "b", "z.png")
    drain(runtime)
    assert [re.sub("Alice: <code>.*?</code>(?:<br/>|\n)?", "HEADER ", message) for message in chat.values() if message] == expected
    assert not list(runtime._outbound_queue.media_dir.iterdir())


def test_a_picture_that_changes_after_a_flood_wait_on_its_replacement_is_kept(runtime, chat):
    slave_messages, send_request = processor(runtime), runtime.transport.do_api_request
    for uid, at, runtime.sender_id in (("a", 0, "700"), ("b", 1, None)):  # The second bot cannot replace the photo of the first.
        post(slave_messages, uid, at)
        drain(runtime)

    def flood_wait(*_, **__):
        raise RetryAfter(0)

    runtime.transport.do_api_request = flood_wait
    post(slave_messages, "c", 2)
    with during_the_next_call(runtime):
        runtime.transport.do_api_request = send_request
    change(slave_messages, "b", "x.png")
    drain(runtime)
    messages = visible(chat)
    assert len(messages) == 3 and messages[0] == "photo a.png: Alice:\n🖼️"
    assert messages[1].startswith("photo c.png: ") and messages[2] == "photo x.png: Alice:\n🖼️"


def test_pictures_that_come_during_an_edit_share_the_next_one(runtime, chat):
    slave_messages, send_request, requests = processor(runtime), runtime.transport.do_api_request, []
    runtime.transport.do_api_request = lambda method, **request: requests.append(method) or send_request(method, **request)
    for uid, at in zip("abc", (0, 1, 2)):
        post(slave_messages, uid, at)
        if uid != "c":
            drain(runtime)
    with during_the_next_call(runtime):
        for uid, at in zip("defg", (3, 4, 5, 6)):
            post(slave_messages, uid, at)
    drain(runtime)
    assert visible(chat) == ["<tg-collage>[a.png][b.png][c.png][d.png][e.png][f.png][g.png]</tg-collage>"]
    assert requests == ["sendRichMessage", "editMessageText", "editMessageText"]


def test_a_photo_that_telegram_leaves_out_of_the_new_message_stays(runtime, chat):
    slave_messages, send_request = processor(runtime), runtime.transport.do_api_request

    def refuse_the_photo(method, api_kwargs, **request):
        if "id of a.png" in str(api_kwargs):
            raise BadRequest("Wrong file identifier/HTTP URL specified")
        if "callback_data" in str(api_kwargs):  # The search for the refused file.
            raise BadRequest("The button has too much data")
        return send_request(method, api_kwargs, **request)

    runtime.transport.do_api_request = refuse_the_photo
    post(slave_messages, "a", 0)
    drain(runtime)
    post(slave_messages, "b", 1)
    drain(runtime)
    assert visible(chat)[0] == "photo a.png: Alice:\n🖼️" and "b.png" in visible(chat)[1] and len(chat) == 2


def test_the_new_message_takes_over_what_belongs_to_the_photo(runtime, handler, chat):
    slave_messages = processor(runtime)
    handler.channel.slave_messages = slave_messages
    post(slave_messages, "a", 0)
    drain(runtime)
    post(slave_messages, "b", 1)

    def quote_the_photo(message):
        message.target = message_of("a", "a.png")

    post(slave_messages, "q", 2, author="Bob", adapt=quote_the_photo)  # It waits while the photo is replaced.
    drain(runtime)
    post(slave_messages, "r", 3, author="Eve", adapt=quote_the_photo)
    drain(runtime)
    assert visible(chat) == ["<tg-collage>[a.png][b.png]</tg-collage>", "to 2 photo q.png: Alice:\n🖼️", "to 2 photo r.png: Alice:\n🖼️"]
    for message_id in (1, 2):
        handler.msg(incoming(Message(message_id, datetime.datetime.now().astimezone(), Chat(-100, "supergroup"))), SimpleNamespace())
    assert [message.target.uid for message in handler.sent] == ["a", "a"] and not handler.notices

    change(slave_messages, "a", "x.png")
    drain(runtime)
    assert visible(chat)[0] == "<tg-collage>[x.png][b.png]</tg-collage>"
    remove(slave_messages, "a")
    drain(runtime)
    assert visible(chat)[0].startswith("[message removed][x.png]") and visible(chat)[0].endswith("[b.png]")


def test_new_private_pictures_with_the_ids_of_old_ones_are_sent(runtime, chat):
    def from_the_user(message):
        message.chat = PrivateChat(module_id="tests.source", uid="alice", name="Alice", with_self=True)
        message.author = message.chat.self

    slave_messages = processor(runtime)
    for uid, at, content in (("m", 0, "a.png"), ("n", 1, "b.png"), ("m", 100, "c.png"), ("n", 101, "d.png"), ("n", 101, "d.png")):
        post(slave_messages, uid, at, content, adapt=from_the_user)
        drain(runtime)
    recalled = message_of("m", "")
    from_the_user(recalled)
    slave_messages.send_status(MessageRemoval(Mock(spec=Channel), Mock(spec=Channel), recalled))
    drain(runtime)
    assert [re.sub("Alice: <code>.*?</code>(?:<br/>)?", "HEADER ", message) for message in visible(chat)] == [
        "<tg-collage>[a.png][b.png]</tg-collage>", "[message removed][c.png]<br/>HEADER [d.png]"]


def test_a_picture_with_the_id_of_one_in_a_much_older_message_is_sent_once(runtime, chat):
    def from_a_friend(message):
        message.chat = PrivateChat(module_id="tests.source", uid="alice", name="Alice")
        message.author = message.chat.other

    slave_messages = processor(runtime)
    for uid, at in (("a", 0), ("b", 1)):
        post(slave_messages, uid, at, adapt=from_a_friend)
        drain(runtime)
    row = MsgLog.get()
    saved = row._misc()
    for child in saved["aggregate"]["children"]:
        child["received_time"] -= datetime.timedelta(days=250)
    row.pickle = pickle.dumps(saved)
    row.save(only=[MsgLog.pickle])
    now = int(time.time()) - 1000
    for uid, at, content in (("b", now, "c.png"), ("b", now, "c.png"), ("n", now + 1, "d.png")):
        post(slave_messages, uid, at, content, adapt=from_a_friend)
        drain(runtime)
    recalled = message_of("b", "")
    from_a_friend(recalled)
    slave_messages.send_status(MessageRemoval(Mock(spec=Channel), Mock(spec=Channel), recalled))
    drain(runtime)
    assert [re.sub("Alice: <code>.*?</code>(?:<br/>)?", "HEADER ", message) for message in visible(chat)] == [
        "<tg-collage>[a.png][b.png]</tg-collage>", "[message removed][c.png]<br/>HEADER [d.png]"]


def test_a_photo_with_a_text_shows_that_it_was_removed(runtime, chat):
    slave_messages = processor(runtime)
    post(slave_messages, "a", 0)
    drain(runtime)
    post(slave_messages, "t", 1, "one")
    drain(runtime)
    remove(slave_messages, "a")
    drain(runtime)
    assert [body(message) for message in visible(chat)] == ["photo a.png: [message removed]\n\none"]
