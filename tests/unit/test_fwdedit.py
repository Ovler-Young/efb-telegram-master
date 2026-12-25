"""The middleware that fills old forwards in, on made-up messages with ETM's own queue and database.

QQ and Telegram are stand-ins: QQ hands over the parts of a forward, and Telegram knows edits only.
"""
import asyncio
import datetime
import io
import json
import pickle
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

import pytest
from ehforwarderbot import Message, MsgType, coordinator
from ehforwarderbot.channel import MasterChannel, SlaveChannel
from ehforwarderbot.chat import GroupChat
from ehforwarderbot.status import MessageRemoval
from PIL import Image
from telegram import Chat, PhotoSize
from telegram import Message as TelegramMessage
from telegram.error import BadRequest, NetworkError, TelegramError

from efb_telegram_master.aggregate import (
    MemberStatus,
    make_aggregate,
    make_source_member,
)
from efb_telegram_master.chat_object_cache import ChatObjectCacheManager
from efb_telegram_master.custom_emoji import UserEmoji
from efb_telegram_master.db import DatabaseManager, MsgLog, MsgLogMember
from efb_telegram_master.message import ETMMsg
from efb_telegram_master.msg_type import TGMsgType
from efb_telegram_master.outbound import RICH_MEDIA_SLOT
from efb_telegram_master.queued_log import MESSAGE_PART_VENDOR_KEY
from efb_telegram_master.slave_message import SlaveMessageProcessor
from tests.unit import test_live_aggregate_runtime
from tests.unit.test_live_aggregate_runtime import runtime  # noqa: F401
from tests.unit.test_live_aggregate_source import processor, restart
from tools import fwdedit

ALONE, SHARED, TEXT, CAPTIONED, VIDEO, FIRST, SECOND = "7_21", "7_-22", "7_23", "7_-24", "7_25", "7_26", "7_-27"
LINK, CAPTION_LINK = "7_31", "7_-32"
LINES = {LINK: "The forward is at https://example.org/one", CAPTION_LINK: "The forward is at https://example.org/two"}
LIST = {
    "link": {LINK: ["-100.17", LINES[LINK]], CAPTION_LINK: ["-100.18", LINES[CAPTION_LINK]]},
    "fill": {ALONE: ["-100.11", 2], SHARED: ["-100.12", 3], TEXT: ["-100.13", 0], CAPTIONED: ["-100.14", 0],
             VIDEO: ["-100.15", 1], FIRST: ["-100.16", 1], SECOND: ["-100.16", 2]},
}
# The messages in Telegram: what QQ sent into each of them, and the bot that posted it.
MESSAGES = {
    11: ([ALONE], None),
    12: (["7_1", "7_2", SHARED, "7_3"], None),
    13: (["7_4", TEXT], None),
    14: (["7_5", CAPTIONED], None),
    15: ([VIDEO, "7_6"], "900"),
    16: ([FIRST, "7_7", SECOND], None),
    17: (["7_8", LINK, "7_9"], None),
    18: (["7_10", CAPTION_LINK], "900"),
}
PHOTOS = {"7_5": 14, "7_10": 18}  # These two messages are a photo with the texts as its caption.
PHOTO = "the photo that the message was sent as"
# What the QQ plugin makes of each forward: texts and files.
PARTS = {
    ALONE: ["start\nBob: one", "1.png", "Bob: two", "2.png", "end"],
    SHARED: ["start\nBob: three", "3.png", "4.png", "Bob: <four>", "5.png", "end"],
    TEXT: ["start\nBob: five\nend"],
    CAPTIONED: ["start\nBob: six\nend"],
    VIDEO: ["start\nBob: seven", "7.mp4", "end"],
    FIRST: ["start\nBob: eight", "8.png", "end"],
    SECOND: ["start\nBob: nine", "9.png", "10.png", "end"],
}
FORWARDS = {*PARTS, *LINES}
SENT = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc)
SENT_TEXT = "2026-01-02 11:04:05"  # In the time zone that ETM shows.
APPLIED, NOT_APPLIED = (1, 1), (0, 2)  # Lost answers, then lost requests: Telegram has made the edit or not.


def group():
    """The QQ group as the plugin gives it: without its members."""
    return GroupChat(channel=MagicMock(spec=SlaveChannel, channel_id="milkice.qq", channel_name="QQ",
                                       channel_emoji="Q"), uid="group_7", name="Group")


def message(uid, content, author="Ann", **fields):
    """A message in the QQ group: a text, or the file with this name."""
    chat = group()
    result = Message(uid=uid, chat=chat, author=chat.add_member(name=author, uid=author), type=MsgType.Text,
                     text=content, deliver_to=coordinator.master, **fields)
    if content.endswith((".png", ".mp4")):
        result.type, result.mime = (MsgType.Image, "image/png") if content.endswith("png") else (
            MsgType.Video, "video/mp4")
        result.text, result.filename, result.path, result.file = "", content, Path(content), io.BytesIO(b"video")
        if result.type == MsgType.Image:
            Image.new("RGB", (40, 40), (int(content[:-4]), 0, 0)).save(result.file, "PNG")
        result.file.seek(0)
    return result


class QQ:
    """The client of the QQ plugin, in a loop of its own: for the event of a forward it hands the parts over."""

    def __init__(self):
        self.is_logged_in = self.is_connected = True
        self.parts, self.author, self.segment = {uid: list(parts) for uid, parts in PARTS.items()}, "Ann", "forward"
        self.coolq_bot, self.loop = self, asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    async def coolq_api_query(self, name, message_id=None):
        if name == "get_login_info":
            return {"user_id": 1}
        assert name == "get_msg" and f"7_{message_id}" in self.parts
        return {"group_id": 7, "message_id": message_id, "message_seq": 1, "time": SENT.timestamp(),
                "sender": {"user_id": 2}, "message": [{"type": self.segment, "data": {}}]}

    async def _handle_event(self, event):
        uid = f"{event['group_id']}_{event['message_id']}"
        parts = self.parts[uid]
        for index, content in enumerate(parts):
            if content is None:
                continue
            vendor = {SlaveMessageProcessor.SOURCE_TIME_VENDOR_KEY: event["source_time"]}
            if len(parts) > 1:
                vendor[MESSAGE_PART_VENDOR_KEY] = {"id": event["message_id"], "number": index + 1, "total": len(parts)}
            part = message(f"{uid}_{index}" if index else uid, content, self.author, vendor_specific=vendor)
            coordinator.send_message(part)
            if part.file:
                part.file.close()


class Telegram:
    """Keeps what each message shows. Only edits are known to it."""

    def __init__(self):
        self.calls, self.shown = [], {}
        self.refusal, self.bad_file, self.lost_answers, self.lost_requests = None, None, 0, 0

    def __getattr__(self, method):
        if method.startswith("_"):
            raise AttributeError(method)

        def unknown(*args, **kwargs):
            self.calls.append(method)
            raise AssertionError(method)
        return unknown

    def _edit(self, message_id, html, files, reply_markup=None):
        if self.lost_requests and not self.lost_answers:  # The lost answers come first.
            self.lost_requests -= 1
            raise NetworkError("request lost")
        if self.refusal or self.bad_file in files:
            raise BadRequest(self.refusal or "IMAGE_PROCESS_FAILED")
        if reply_markup:  # ETM asks so which file is refused; nothing changes by it.
            raise BadRequest("BUTTON_DATA_INVALID")
        if self.shown[message_id] == (html, files):
            raise BadRequest("Message is not modified")
        self.calls.append("edit")
        self.shown[message_id] = html, files
        if self.lost_answers:
            self.lost_answers -= 1
            raise NetworkError("response lost")

    def do_api_request(self, method, api_kwargs, **_):
        assert method == "editMessageText", method
        rich, message_id, files = api_kwargs["rich_message"], api_kwargs["message_id"], []
        for entry in rich["media"]:
            source = entry["media"]["media"]
            file = api_kwargs.get(source.removeprefix("attach://"))
            files.append(file.filename if file else re.sub(r"^id \d+ of ", "", source))
        self._edit(message_id, rich["html"], files, api_kwargs.get("reply_markup"))
        # Telegram may name a file it has by a new ID in each answer.
        blocks = [{"type": "photo", "photo": [{"file_id": f"id {len(self.calls)} of {file}"}]} for file in files]
        return {"message_id": message_id, "date": 1, "chat": {"id": api_kwargs["chat_id"], "type": "supergroup"},
                "rich_message": {"blocks": blocks}}

    def edit_message_text(self, text, chat_id, message_id, **_):
        if self.shown[message_id][1] == [PHOTO]:
            raise BadRequest("There is no text in the message to edit")
        self._edit(message_id, text, [])
        return TelegramMessage(message_id, SENT, Chat(chat_id, "supergroup"), text=text)

    def edit_message_caption(self, chat_id, message_id, caption, **_):
        assert self.shown[message_id][1] == [PHOTO]
        self._edit(message_id, caption, [PHOTO])
        return TelegramMessage(message_id, SENT, Chat(chat_id, "supergroup"), caption=caption,
                               photo=[PhotoSize("a new ID", "same", 9, 9)])


def number(uid):
    """The message in Telegram that this one of QQ is in."""
    return next(number for number, (uids, _) in MESSAGES.items() if uid in uids)


def aggregate(uid):
    return MsgLog.get_by_id(f"-100.{number(uid)}").aggregate


def record(uid):
    """What ETM has stored of the message, with the entries of its members."""
    log = MsgLog.get_by_id(f"-100.{number(uid)}")
    entries = MsgLogMember.select().where(MsgLogMember.master_msg_id == log.master_msg_id)
    return {**log.__data__, "pickle": bytes(log.pickle)}, sorted(entry.slave_message_id for entry in entries)


def rendered(uid, members):
    """The HTML of these members, as it is in the message of ``uid``."""
    html = coordinator.middlewares[0]._render(members, aggregate(uid), MESSAGES[number(uid)][1]).html
    return html.replace(RICH_MEDIA_SLOT, "")


def store_messages(manager, telegram):
    """Put the messages into ETM's database and into Telegram, with the note in the place of each forward."""
    for position, (uids, bot) in MESSAGES.items():
        children = []
        for second, uid in enumerate(uids):
            content, author = (fwdedit.NOTE, "Ann") if uid in FORWARDS else (f"text <{uid}>", "Eve")
            source = ETMMsg.from_efbmsg(message(uid, content, author), manager.channel.chat_manager)
            if uid in PHOTOS:
                source.type, source.type_telegram, source.file_id = MsgType.Image, TGMsgType.Photo, "the first ID"
            children.append(make_source_member(source, display_prefix=f"🐱 {author}",
                                               received_time=datetime.datetime(2026, 1, 3, 0, 0, second)))
        whole, columns = make_aggregate(children, 1, admin_id=1), {"msg_type": "Text", "media_type": "Text"}
        if position in PHOTOS.values():
            whole["caption"] = True
            columns = {"msg_type": "Image", "media_type": "Photo", "file_id": "the first ID"}
        MsgLog.create(master_msg_id=f"-100.{position}", slave_message_id=uids[0], text=whole["confirmed_text"],
                      slave_origin_uid=children[0]["origin_uid"], slave_member_uid=children[0]["author_uid"],
                      sent_to="blueset.telegram", master_message_thread_id="3", sender_bot_id=bot,
                      pickle=pickle.dumps({"aggregate": whole}), **columns)
        for child in children:
            MsgLogMember.create(master_msg_id=f"-100.{position}", slave_origin_uid=child["origin_uid"],
                                slave_message_id=child["source_id"])
        telegram.shown[position] = None, [PHOTO] if "caption" in whole else []


@pytest.fixture
def bridge(tmp_path, monkeypatch, queue_backend, make_queue, request):
    def database_manager(channel):
        if queue_backend:
            channel.config["database"] = queue_backend
        return DatabaseManager(channel)

    monkeypatch.setattr(test_live_aggregate_runtime, "DatabaseManager", database_manager)
    manager = request.getfixturevalue("runtime")
    folder = tmp_path / "fwdedit"
    folder.mkdir()
    (folder / "targets.json").write_text(json.dumps(LIST))
    monkeypatch.setattr(fwdedit, "get_data_path", lambda _: folder)
    monkeypatch.setattr(fwdedit, "time", SimpleNamespace(sleep=lambda _: time.sleep(0.01), strftime=time.strftime))
    manager.TRANSPORT_RETRY_SECONDS = 0
    manager.transport = manager._bot = telegram = Telegram()
    channel = MagicMock(spec=MasterChannel, channel_id="blueset.telegram")
    channel.__dict__.update(vars(manager.channel))
    manager.channel = channel
    channel.slave_messages = processor(manager)
    channel.slave_messages.get_slave_msg_dest = lambda _: ("Eve:", (-100, "3"))  # ETM asks it at a recall.
    channel.custom_emoji.lookup = lambda uid: UserEmoji("5", "🐱")
    passed = []
    channel.send_message = passed.append
    qq = QQ()
    monkeypatch.setattr(coordinator, "master", channel, raising=False)
    slave = SimpleNamespace(QQClient=qq, get_chats=lambda: [group()])
    monkeypatch.setattr(coordinator, "slaves", {"milkice.qq": slave})
    monkeypatch.setattr(coordinator, "middlewares", [])
    store_messages(manager, telegram)
    # EFB has started since: ETM's cache has the group, but nobody has written in it yet.
    channel.chat_manager = channel.slave_messages.chat_manager = ChatObjectCacheManager(channel)

    def start():
        coordinator.middlewares[:] = [fwdedit.ForwardEdit()]

    def stop():
        manager._outbound_scheduler.stopping = True
        time.sleep(0.1)

    def again():
        stop()
        restart(manager, make_queue)
        start()

    start()
    yield SimpleNamespace(manager=manager, telegram=telegram, qq=qq, folder=folder, passed=passed, stop=stop,
                          start=start, restart=again)
    stop()
    qq.loop.call_soon_threadsafe(qq.loop.stop)
    qq.thread.join()


def pump(bridge):
    scheduler = bridge.manager._outbound_scheduler
    scheduler.dispatch_once()
    for submitted in list(scheduler.in_flight.values()):
        submitted.future.exception(timeout=5)
    scheduler.harvest_completed()
    assert scheduler.failure is None


def drain(bridge):
    while bridge.manager._outbound_queue.has_waiting_rows():
        pump(bridge)


def run(bridge, uid, name="go", etm=True):
    """Set the marker, let ETM's queue work until it is done, and give what is new in the log."""
    marker, log = bridge.folder / f"{uid}.{name}", bridge.folder / "log"
    known = len(log.read_text()) if log.exists() else 0
    marker.touch()
    end = time.monotonic() + 30
    while marker.exists():
        assert time.monotonic() < end
        if etm:
            pump(bridge)
        time.sleep(0.01)
    return log.read_text()[known:].strip()


def queued(bridge, uid, name="go"):
    """Set the marker and stop when the edit is in ETM's queue."""
    (bridge.folder / f"{uid}.{name}").touch()
    end = time.monotonic() + 30
    while not bridge.manager._outbound_queue.has_waiting_rows():
        assert time.monotonic() < end
        time.sleep(0.01)


def queue_rows(bridge):
    return bridge.manager._outbound_queue.connection.execute("SELECT * FROM outbound_queue ORDER BY id").fetchall()


def markers(bridge):
    return sorted(file.name for file in bridge.folder.iterdir() if file.suffix in (
        ".go", ".undo", ".incomplete", ".unsettled"))


def recall(bridge, uid):
    """Somebody takes back the last message of others that is in the message of this one."""
    taken = next(other for other in reversed(MESSAGES[number(uid)][0]) if other not in FORWARDS)
    bridge.manager.channel.slave_messages.send_status(
        MessageRemoval(MagicMock(spec=SlaveChannel), bridge.manager.channel, message(taken, "")))
    return taken


def assert_settled(bridge):
    """Telegram got edits only, and neither the queue nor the tool has anything left to do."""
    assert set(bridge.telegram.calls) <= {"edit"} and not bridge.passed
    assert not queue_rows(bridge) and not list(bridge.manager._outbound_queue.media_dir.iterdir())
    assert markers(bridge) == []


def assert_message(bridge, uid, name, old):
    """The forward or the link (``go``) or the note (``undo``) is in the message, and the others are as in ``old``."""
    new, (html, files), (row, entries) = aggregate(uid), bridge.telegram.shown[number(uid)], record(uid)
    strangers = [child for child in old["children"] if not fwdedit.is_own((None, child["source_id"]), uid)]
    kept = [child for child in new["children"] if not fwdedit.is_own((None, child["source_id"]), uid)]
    assert fwdedit.others(new, uid) == fwdedit.others(old, uid) and len(kept) == len(strangers)
    html = html.replace("<br/>", "\n").replace(RICH_MEDIA_SLOT, "")
    assert all(rendered(uid, [child]) in html for child in strangers)
    parts = PARTS.get(uid, [LINES.get(uid)]) if name == "go" else [fwdedit.NOTE]
    pictures = [part for part in parts if part.endswith((".png", ".mp4"))]
    texts = [part for part in parts if part not in pictures]
    assert files == ([PHOTO] if number(uid) in PHOTOS.values() else []) + pictures
    places = [row["text"].index(text) for text in texts]
    assert places == sorted(places) and row["text"].count(fwdedit.NOTE) == (name == "undo")
    before = [child["source_id"] for child in old["children"]].index(uid)
    assert [child["source_id"] for child in new["children"]] == [
        *(child["source_id"] for child in old["children"][:before]),
        uid, *(f"{uid}_{index}" for index in range(1, len(parts))),
        *(child["source_id"] for child in old["children"][before + 1:])]
    assert entries == sorted(child["source_id"] for child in new["children"])
    assert_settled(bridge)


@pytest.mark.parametrize("uid", [ALONE, SHARED, TEXT, CAPTIONED, VIDEO])
def test_a_forward_goes_in_and_out(bridge, uid):
    bot, senders, select = MESSAGES[number(uid)][1], set(), bridge.manager.select_sender
    bridge.manager.select_sender = lambda row, now: senders.add(row.required_sender_bot_id) or select(row, now)
    before, old = record(uid), aggregate(uid)
    old_html = rendered(uid, old["children"])
    assert old_html.count("<tg-emoji") == (0 if bot else len(old["children"]))  # Only the main bot may send them.
    for _ in range(2):
        pictures = LIST["fill"][uid][1]
        assert run(bridge, uid).endswith(f"edited: {len(PARTS[uid])} parts, {pictures} of {pictures} pictures, "
                                         "revision 1 to 2, everything else the same")
        assert_message(bridge, uid, "go", old)
        assert SENT_TEXT in record(uid)[0]["text"]
        assert "old text and row are back" in run(bridge, uid, "undo")
        assert record(uid) == before and bridge.telegram.shown[number(uid)][0] == old_html
        assert_message(bridge, uid, "undo", old)
    assert senders == {bot or "__main__"} and bridge.telegram.calls == ["edit"] * 4
    assert (bridge.folder / f"{uid}.before").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("uid", [LINK, CAPTION_LINK])
def test_a_link_goes_in_and_out(bridge, monkeypatch, uid):
    monkeypatch.setattr(fwdedit, "database", None)  # The tool writes nothing into ETM's tables itself.
    monkeypatch.setattr(fwdedit.ForwardEdit, "_remove_held", None)
    old, before = aggregate(uid), record(uid)
    old_html = rendered(uid, old["children"])
    for name, line, revision in (("go", LINES[uid], 2), ("undo", fwdedit.NOTE, 3)):
        assert run(bridge, uid, name).endswith(f"revision 1 to {revision}, everything else the same")
        assert_message(bridge, uid, name, old)
        assert bridge.telegram.shown[number(uid)][0] == old_html.replace(fwdedit.NOTE, line)
        assert record(uid)[0] == {
            **before[0], "text": before[0]["text"].replace(fwdedit.NOTE, line), "pickle": ANY}


def test_a_second_forward_comes_into_the_same_message(bridge):
    for uid in (SECOND, FIRST):
        assert run(bridge, uid).endswith("everything else the same")
    assert bridge.telegram.shown[number(FIRST)][1] == ["8.png", "9.png", "10.png"]
    assert [child["source_id"] for child in aggregate(FIRST)["children"]] == [
        FIRST, f"{FIRST}_1", f"{FIRST}_2", "7_7", SECOND, f"{SECOND}_1", f"{SECOND}_2", f"{SECOND}_3"]
    assert_settled(bridge)


@pytest.mark.parametrize("recorded", [True, False])
def test_undo_never_takes_the_pictures_of_others_out(bridge, recorded):
    run(bridge, FIRST)
    bridge.telegram.lost_answers = 0 if recorded else 2
    assert ("2 of 2 pictures" if recorded else "UNKNOWN") in run(bridge, SECOND)
    before = record(SECOND), dict(bridge.telegram.shown), queue_rows(bridge), markers(bridge)
    assert "left as it is: other pictures are in the message" in run(bridge, SECOND, "undo")
    assert (record(SECOND), bridge.telegram.shown, queue_rows(bridge), markers(bridge)) == before


@pytest.mark.parametrize(("fault", "reason"), [
    ({"parts": {SHARED: [fwdedit.NOTE]}}, "a failure text"),
    ({"parts": {SHARED: ["start", "3.png", "[Image download failed]", "5.png", "end"]}}, "a failure text"),
    ({"parts": {SHARED: ["start", None, "3.png", "4.png", "5.png"]}}, "a part is missing"),
    ({"parts": {SHARED: ["start", "3.png", "5.png", "end"]}}, "not all of the 3 pictures came"),
    ({"parts": {SHARED: ["long" * 2 ** 13, "3.png", "4.png", "5.png"]}}, "it does not fit into one message"),
    ({"author": "Eve"}, "the forward is from another chat or sender"),
    ({"segment": "text"}, "QQ has another message under this ID"),
    ({"is_connected": False}, "QQ is not connected"),
])
def test_a_doubt_leaves_the_message_untouched(bridge, fault, reason):
    before = record(SHARED)
    vars(bridge.qq).update(fault)
    log = run(bridge, SHARED)
    assert "left as it is" in log and reason in log
    assert record(SHARED) == before and bridge.telegram.calls == []
    assert_settled(bridge)


@pytest.mark.parametrize("uid", [SHARED, LINK])
def test_a_message_that_changes_already_is_left(bridge, uid):
    recall(bridge, uid)
    rows = queue_rows(bridge)
    assert "another change of the message waits" in run(bridge, uid, etm=False) and queue_rows(bridge) == rows
    drain(bridge)
    old = aggregate(uid)
    assert run(bridge, uid).endswith("everything else the same")
    assert_message(bridge, uid, "go", old)


def test_a_message_that_new_ones_still_join_is_left(bridge):
    bridge.manager.live_aggregation.streams["a chat", -100, "3"] = SimpleNamespace(base={"message_id": number(SHARED)})
    assert "new messages still join this one" in run(bridge, SHARED, etm=False) and not queue_rows(bridge)


def test_other_messages_pass_and_parts_of_the_listed_ones_never_do(bridge):
    others = ["7_22", "7_-221", "17_-22", "1_2_3"]
    for uid in (SHARED, f"{SHARED}_3", LINK, *others):
        for edit in (False, True):
            coordinator.send_message(message(uid, "text", edit=edit))
    assert [passed.uid for passed in bridge.passed] == [uid for uid in others for _ in range(2)]


def test_a_start_before_qq_is_connected_waits(bridge):
    bridge.qq.is_connected = False
    bridge.restart()
    (bridge.folder / f"{SHARED}.go").touch()
    time.sleep(0.2)
    assert markers(bridge) == [f"{SHARED}.go"] and not queue_rows(bridge)
    assert (bridge.folder / "log").read_text().count("QQ is not connected yet") == 1
    bridge.qq.is_connected = True
    assert "3 of 3 pictures" in run(bridge, SHARED)


@pytest.mark.parametrize("edits", [0, 1, 2])
@pytest.mark.parametrize(("uid", "name"), [(SHARED, "go"), (LINK, "go"), (LINK, "undo")])
def test_a_restart_before_during_or_after_the_edit(bridge, uid, name, edits):
    old, scheduler = aggregate(uid), bridge.manager._outbound_scheduler
    if name == "undo":
        run(bridge, uid)
    done = len(bridge.telegram.calls)
    queued(bridge, uid, name)
    if edits:
        scheduler.dispatch_once()
        for submitted in scheduler.in_flight.values():
            submitted.future.result(timeout=5)
    if edits == 2:  # ETM has written its row, and only the middleware is not done.
        with patch.object(fwdedit.ForwardEdit, "_save", side_effect=RuntimeError):
            scheduler.stopping = True
            scheduler.harvest_completed()
            time.sleep(0.1)
    bridge.stop()
    assert markers(bridge) == [f"{uid}.{name}"] and len(bridge.telegram.calls) == done + bool(edits)
    bridge.qq.parts.clear()  # QQ is not asked again.
    bridge.restart()
    time.sleep(0.1)  # The middleware looks before ETM's queue goes on.
    assert run(bridge, uid, name).endswith("everything else the same")
    assert_message(bridge, uid, name, old)
    # ETM repeats an edit with files whose answer it did not get, with an invisible character, for their IDs.
    assert len(bridge.telegram.calls) == done + (2 if uid == SHARED and edits == 1 else 1)


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("uid", [SHARED, LINK])
def test_a_recall_meanwhile_is_kept(bridge, uid, restarted):
    queued(bridge, uid)
    if restarted:
        bridge.restart()
    taken = recall(bridge, uid)
    run(bridge, uid)
    drain(bridge)
    statuses = {child["source_id"]: child["status"] for child in aggregate(uid)["children"]}
    assert statuses.pop(taken) == MemberStatus.REMOVED and set(statuses.values()) == {MemberStatus.ACTIVE}
    html, files = bridge.telegram.shown[number(uid)]
    assert html.count("<s>") == 1 and fwdedit.NOTE not in html and len(files) == (3 if uid == SHARED else 0)
    assert_settled(bridge)


def test_a_refused_edit_of_a_link_with_a_recall_in_it_stays_in_the_queue(bridge):
    queued(bridge, LINK)
    recall(bridge, LINK)
    held = queue_rows(bridge)
    assert len(held) == 1  # ETM has put the recall into the edit.
    bridge.telegram.refusal = "MESSAGE_ID_INVALID"
    assert "Telegram refused the edit" in run(bridge, LINK)
    held = queue_rows(bridge)
    for name in ("go", "undo"):
        assert "another change of the message waits" in run(bridge, LINK, name) and queue_rows(bridge) == held != []


@pytest.mark.parametrize("uid", [SHARED, LINK, CAPTION_LINK])
def test_one_lost_answer_does_not_stop_the_edit(bridge, uid):
    old, bridge.telegram.lost_answers = aggregate(uid), 1
    assert run(bridge, uid).endswith("everything else the same")
    assert_message(bridge, uid, "go", old)


def assert_the_others_wait(bridge, uid, state):
    """No other message is begun, and nothing is asked or sent for it."""
    shown, calls = dict(bridge.telegram.shown), list(bridge.telegram.calls)
    (bridge.folder / f"{ALONE}.go").touch()
    time.sleep(0.2)
    assert markers(bridge) == sorted([f"{uid}.{state}", f"{ALONE}.go"])
    assert (bridge.telegram.shown, bridge.telegram.calls) == (shown, calls)
    (bridge.folder / f"{ALONE}.go").unlink()


@pytest.mark.parametrize("way", ["go", "undo"])
@pytest.mark.parametrize("doubt", [APPLIED, NOT_APPLIED, "refused"])
@pytest.mark.parametrize(("uid", "name"), [(SHARED, "go"), (TEXT, "go"), (LINK, "go"), (LINK, "undo")])
def test_an_unsettled_edit_stops_the_run_until_it_is_repeated_or_undone(bridge, uid, name, doubt, way):
    old = aggregate(uid)
    if name == "undo":
        run(bridge, uid)
    before = record(uid)
    if doubt == "refused":
        bridge.telegram.refusal = "MESSAGE_ID_INVALID"
    else:
        bridge.telegram.lost_answers, bridge.telegram.lost_requests = doubt
    assert ("Telegram refused the edit" if doubt == "refused" else "UNKNOWN") in run(bridge, uid, name)
    assert record(uid) == before and len(queue_rows(bridge)) == (uid == SHARED and doubt != "refused")
    assert_the_others_wait(bridge, uid, "unsettled")
    bridge.telegram.refusal = "MESSAGE_CANNOT_BE_EDITED"
    assert "Telegram refused the " in run(bridge, uid, way)  # An attempt that fails settles nothing.
    assert_the_others_wait(bridge, uid, "unsettled")
    bridge.telegram.refusal = None
    log = run(bridge, uid, way)
    assert "edited" in log if way == "go" else "old text is back" in log
    assert_message(bridge, uid, way, old)


@pytest.mark.parametrize("restarted", [False, True])
def test_the_answer_to_the_repeated_edit_can_be_lost_too(bridge, restarted):
    old = aggregate(SHARED)
    for lost in (NOT_APPLIED, (1, 0)):
        bridge.telegram.lost_answers, bridge.telegram.lost_requests = lost
        assert "is held: uncertain" in run(bridge, SHARED) and len(queue_rows(bridge)) == 1
        if restarted:
            bridge.restart()
    assert "3 of 3 pictures" in run(bridge, SHARED)
    assert_message(bridge, SHARED, "go", old)


def test_a_go_after_a_lost_and_a_refused_answer_gets_every_picture(bridge, monkeypatch):
    old, edit = aggregate(SHARED), bridge.telegram._edit

    def refuse_the_second(*args, **kwargs):
        bridge.telegram.refusal = "MESSAGE_ID_INVALID" if bridge.telegram.calls else None
        edit(*args, **kwargs)

    bridge.telegram.lost_answers = 1
    with monkeypatch.context() as patched:
        patched.setattr(bridge.telegram, "_edit", refuse_the_second)
        assert "Telegram refused the edit" in run(bridge, SHARED)
    assert len(bridge.telegram.shown[number(SHARED)][1]) == 3 and not queue_rows(bridge)
    bridge.telegram.refusal = None
    assert "3 of 3 pictures" in run(bridge, SHARED)
    assert_message(bridge, SHARED, "go", old)


@pytest.mark.parametrize("way", ["go", "undo"])
@pytest.mark.parametrize("name", ["go", "undo"])
def test_a_link_goes_in_or_out_if_etm_holds_its_edit(bridge, monkeypatch, name, way):
    old, edit = aggregate(LINK), bridge.telegram._edit
    if name == "undo":
        run(bridge, LINK)

    def unreadable(*args):
        edit(*args)
        raise TelegramError("Invalid server response") from ValueError()
    with monkeypatch.context() as patched:
        patched.setattr(bridge.telegram, "_edit", unreadable)
        assert "is held: uncertain" in run(bridge, LINK, name)
    assert len(queue_rows(bridge)) == 1
    assert run(bridge, LINK, way).endswith("everything else the same")
    assert_message(bridge, LINK, way, old)


@pytest.mark.parametrize("lost", [APPLIED, NOT_APPLIED])
@pytest.mark.parametrize("name", ["go", "undo"])
def test_a_recall_behind_the_held_edit(bridge, name, lost):
    bridge.telegram.lost_answers, bridge.telegram.lost_requests = lost
    run(bridge, SHARED)
    recall(bridge, SHARED)
    held = queue_rows(bridge)
    assert "another change of the message waits" in run(bridge, SHARED, name, etm=False)
    assert len(held) == 2 and queue_rows(bridge) == held
    drain(bridge)  # ETM puts the note back with it, as its record has no forward.
    old = aggregate(SHARED)
    run(bridge, SHARED, name)
    assert_message(bridge, SHARED, name, old)
    assert bridge.telegram.shown[number(SHARED)][0].count("<s>") == 1


@pytest.mark.parametrize("other", [SHARED, ALONE])
def test_a_held_row_of_anybody_else_is_never_touched(bridge, other):
    bridge.telegram.lost_answers = 2
    run(bridge, SHARED)
    foreign = bridge.manager.live_aggregation.queue_container_update(
        f"-100.{number(other)}", [aggregate(other)["children"][0]])
    bridge.manager._outbound_queue.hold_uncertain_delivery(foreign, NetworkError("response lost"))
    rows = queue_rows(bridge)
    assert [entry[0] for entry in rows][1:] == [foreign]
    for name in ("undo", "go"):
        log = run(bridge, SHARED, name)
        if other == SHARED:
            assert "another change of the message waits" in log and queue_rows(bridge) == rows
        else:
            assert ("old text is back" if name == "undo" else "3 of 3") in log and queue_rows(bridge) == rows[1:]


@pytest.mark.parametrize("refused", [1, 3])
def test_a_message_with_too_few_pictures_stops_the_run(bridge, monkeypatch, refused):
    monkeypatch.setattr(bridge.manager, "REFUSED_PICTURE_WAITS", ())
    before, old = record(SHARED), aggregate(SHARED)
    bridge.telegram.bad_file = "4.png" if refused == 1 else ANY
    log = run(bridge, SHARED)
    assert "INCOMPLETE" in log and f"{3 - refused} of 3 pictures" in log and "edited" not in log
    assert_the_others_wait(bridge, SHARED, "incomplete")
    bridge.telegram.bad_file = None
    assert "old text and row are back" in run(bridge, SHARED, "undo") and record(SHARED) == before
    assert "2 of 2 pictures" in run(bridge, ALONE) and "3 of 3 pictures" in run(bridge, SHARED)
    assert_message(bridge, SHARED, "go", old)
