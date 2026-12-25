"""One-off EFB middleware: put a merged QQ forward into the Telegram message that says it could not be fetched.

To use it, copy this file into EFB's folder ``modules`` and put ``fwdedit.ForwardEdit`` first under ``middlewares`` in
the profile's ``config.yaml``. The messages to change are listed in ``targets.json`` in the middleware's data folder,
``local.fwdedit`` in the profile's folder. EFB reads the list when it starts, and does not start without it::

    {
      "link": {"<QQ ID>": ["<Telegram message>", "<line with a link>"]},
      "fill": {"<QQ ID>": ["<Telegram message>", <number of pictures and videos in the forward>]},
      "gone": {"<QQ ID>": ["<name of the picture's file at QQ>", ...]}
    }

A QQ ID is ``<group>_<message ID>``, a Telegram message is ``<chat ID>.<message ID>``, both as in ETM's database.
``link`` is for a forward that is in Telegram a second time, whole. There the text that says it could not be fetched
becomes the line with a link to that copy; QQ is not asked. ``gone`` can be left out. It names the pictures of a
forward in ``fill`` that QQ does not have any more: where one of them does not come, the forward says so.

The middleware does nothing until a file ``<QQ ID>.go`` is in its data folder. Then it lets the QQ plugin build the
forward once more, keeps every part for itself, and gives ETM's queue one edit of the old message, or several if it has
many pictures: each brings a few more, and the message reads right after each. It sends nothing. Any doubt leaves the
message as it is. ``<QQ ID>.undo`` puts the old text back. What happened is in the file ``log`` there; the rows before
and after are ``<QQ ID>.before`` and ``.after``.

Up to three Telegram chats are worked on at a time, and in each one message after the other, in the order of the list.
An edit that Telegram puts off holds up only the forwards of its own chat. ``<QQ ID>.incomplete`` is a message with too
few pictures, ``<QQ ID>.unsettled`` one whose edit Telegram refused or did not answer, or that has only the beginning
of its forward. While one is there, no other forward of its QQ group is begun.
"""
import asyncio
import copy
import json
import os
import pickle
import re
import threading
import time
import traceback

from ehforwarderbot import Middleware, coordinator
from ehforwarderbot.utils import get_data_path
from telegram.error import BadRequest

from efb_telegram_master.aggregate import (
    MemberEvent,
    MemberStatus,
    apply_member_event,
    make_aggregate,
    member_identity,
    member_message,
    render_members,
)
from efb_telegram_master.aggregation_states import ContextKind, _member_identities
from efb_telegram_master.db import MsgLog, MsgLogMember, database
from efb_telegram_master.delivery_states import RowState, classify
from efb_telegram_master.live_aggregate import _INPUT_MEDIA
from efb_telegram_master.msg_type import TGMsgType
from efb_telegram_master.outbound import (
    RICH_MEDIA_KEY,
    RICH_MEDIA_SLOT,
    QueueRequest,
    SenderSelection,
)
from efb_telegram_master.queued_log import (
    decode_aggregation,
    encode,
    encode_aggregation,
    message_part,
)

NOTE = "[合并转发消息无法获取]"
FAILED = (NOTE, "[Image ", "[Video ")
MARK = "[图片无法读取]"  # Instead of the plugin's text for a picture that is gone.
FETCH_SECONDS = 600
# So many new pictures go in with one edit. Telegram may put an edit with many off again and again, and each new try
# uploads them all.
PORTION = 4
AT_ONCE = 3  # So many messages are in work at the same time, without those that wait for Telegram or for live messages.
# ETM does not keep an edit without files after two lost answers.
DROPPED = "UNKNOWN whether the edit is in the message; ETM dropped it. Set .go again, or .undo"


class Left(Exception):
    """The message stays as it is; the text says why."""


class Busy(Left):
    """Another change of the message is still to come from ETM's queue."""


class NotYet(Exception):
    """EFB has just started and the QQ plugin is not connected; the marker stays."""


def read_list(file):
    """Telegram message and number of pictures and videos of each forward, the lines with a link, the lost pictures."""
    entries = json.loads(file.read_text(encoding="utf-8"))
    targets = {uid: (container, 0) for uid, (container, _) in entries["link"].items()}
    targets.update((uid, (container, pictures)) for uid, (container, pictures) in entries["fill"].items())
    return targets, {uid: line for uid, (_, line) in entries["link"].items()}, entries.get("gone", {})


def pieces(aggregate):
    """The text of each member in the message."""
    text = aggregate["confirmed_text"].encode("utf-16-le")
    return {(item["origin_uid"], item["source_id"]): text[item["start"] * 2:item["end"] * 2].decode("utf-16-le")
            for item in aggregate["confirmed_ranges"]}


def has_forward(aggregate, uid):
    """Whether the forward is among the members, in place of the note."""
    return bool(aggregate) and any(
        member["source_id"] == uid and member_message(member).text != NOTE for member in aggregate["children"])


def own_parts(aggregate, uid):
    """The parts of the forward that are in the message."""
    return [member for member in aggregate["children"] if is_own(member_identity(member), uid)] if has_forward(
        aggregate, uid) else []


def marks(parts):
    """How many pictures of the forward have the mark in their place."""
    return sum(member_message(part).text == MARK for part in parts)


def count_of_all(parts):
    """How many parts the forward has, from the first of those that are in the message."""
    return (message_part(member_message(parts[0])) or {"total": 1})["total"]


def changes_only(context, aggregate, uid):
    """Whether a queued change of the message is an edit of this member and of no other."""
    known = {member_identity(member): member["source_revision"] for member in aggregate["children"]}
    newer = [member for member in context.get("updates") or context["aggregate"]["children"]
             if member["source_revision"] > known.get(member_identity(member), 0)]
    return [(member["source_id"], member["status"]) for member in newer] == [(uid, MemberStatus.ACTIVE)]


def is_own(identity, uid):
    return identity[1] == uid or identity[1].startswith(uid + "_")


def others(aggregate, uid):
    """Entry and text of every member that is not of the forward, in order."""
    texts, found = pieces(aggregate), []
    for member in aggregate["children"]:
        if not is_own(member_identity(member), uid):
            message = member_message(member)
            if message.file_id:  # Telegram may give the same file a new ID at each edit.
                message.file_id = "a file"
                member = {**member, "snapshot": encode(message, None)}
            found.append((member, texts[member_identity(member)]))
    return found


class ForwardEdit(Middleware):
    middleware_id = "local.fwdedit"
    middleware_name = "Forward edit"
    __version__ = "1"

    def __init__(self, instance_id=None):
        super().__init__(instance_id)
        self.folder = get_data_path(self.middleware_id)
        self.folder.chmod(0o700)
        self.targets, self.links, self.gone = read_list(self.folder / "targets.json")
        self.lock = threading.Lock()
        self.fetching = None  # QQ ID of the forward that is being fetched, and the member it replaces.
        self.parts, self.faults = [], []
        self.told = False
        self.manager = coordinator.master.bot_manager
        self.live = self.manager.live_aggregation
        self.queue = self.live.queue
        self.db = coordinator.master.db
        self.qq_was_there = self._qq_is_there()
        threading.Thread(target=self._watch, name="forward edit", daemon=True).start()

    # What the other middlewares and ETM must never see

    def process_message(self, message):
        found = re.fullmatch(r"(\d+_-?\d+)(?:_\d+)?", str(message.uid))
        uid = found and found[1]
        if uid not in self.targets:
            return message
        with self.lock:  # The plugin closes the file of a part as soon as this returns.
            if self.fetching and self.fetching[0] == uid:
                try:
                    self.parts.append(self._member(message, self.fetching[1]))
                except Exception as error:
                    self.faults.append(type(error).__name__)
        return None

    def _member(self, message, old):
        slaves = coordinator.master.slave_messages
        part = message_part(message) or {"number": 1, "total": 1}  # The plugin does not number a single part.
        if part.get("number") != len(self.parts) + 1:
            self.faults.append("a part is missing")
        failed = (message.text or "").startswith("[Image download failed")
        if failed and message.filename in self.gone.get(self.fetching[0], ()):
            message.text = MARK
        elif any(text in (message.text or "") for text in FAILED):
            self.faults.append("a failure text")
        self.total = part.get("total")
        # As ETM does for a message it sends: its cached chat knows only who has written since EFB started.
        message.chat = slaves.chat_manager.update_chat_obj(message.chat)
        message.author = slaves.chat_manager.get_or_enrol_member(message.chat, message.author)
        member = slaves._part_member(slaves._with_smaller_picture(message), "", received_time=old["received_time"],
                                     source_time=slaves._source_time(message))
        return {**member, "display_prefix": old["display_prefix"], "author_name": old["author_name"]}

    # The work, one message at a time in each Telegram chat

    @staticmethod
    def _qq_is_there():
        qq = coordinator.slaves["milkice.qq"].QQClient
        return qq.is_logged_in and qq.is_connected

    def _watch(self):
        works, resting = {}, set()  # By Telegram chat: QQ ID, name of the marker and work; where the bot has to wait.
        while not self.live.scheduler.stopping:
            time.sleep(1)
            self.qq_was_there = self.qq_was_there or self._qq_is_there()
            for uid, (container, _) in self.targets.items():
                chat = container.split(".")[0]
                for name, action in (("go", self._edit), ("undo", self._undo)):
                    if (chat not in works and len(works.keys() - resting) < AT_ONCE
                            and (self.folder / f"{uid}.{name}").exists() and not (name == "go" and self._stopped(uid))):
                        works[chat] = uid, name, self._swap(uid, name) if uid in self.links else action(uid)
            for chat in sorted(works, key=resting.__contains__):
                if chat in resting and len(works.keys() - resting) >= AT_ONCE:
                    continue  # A wait of the bot can end for many chats at the same time.
                rests = self._go_on(*works[chat])
                resting.discard(chat)
                if rests is None:
                    del works[chat]
                elif rests:
                    resting.add(chat)

    def _go_on(self, uid, name, work):
        """Go on with the work until it has to wait. Gives whether it is for the bot's rest, or None at the end."""
        marker, settled = self.folder / f"{uid}.{name}", False
        try:
            return next(work)
        except StopIteration as end:
            outcome = end.value
            settled = not outcome.startswith(("UNKNOWN", "PARTLY"))
        except NotYet:
            if not self.told:
                self._log(uid, name, "waits: QQ is not connected yet")
            self.told = True
            return None
        except Left as reason:
            outcome = f"left as it is: {reason}"
        except Exception:
            outcome = "stopped by an error\n" + traceback.format_exc()
        if self.live.scheduler.stopping:
            return False  # The marker stays, so that the next start goes on.
        self._log(uid, name, outcome)
        if settled:
            for state in ("incomplete", "unsettled"):
                (self.folder / f"{uid}.{state}").unlink(missing_ok=True)
        if outcome.startswith("INCOMPLETE"):
            marker.rename(self.folder / f"{uid}.incomplete")
        elif outcome.startswith(("UNKNOWN", "PARTLY", "left as it is: Telegram refused the edit")):
            marker.rename(self.folder / f"{uid}.unsettled")
        else:
            marker.unlink()
        return None

    def _stopped(self, uid):
        """Whether a message of the group has too few pictures, or the last edit of another one is not settled."""
        return any(file.suffix == ".incomplete" or file.suffix == ".unsettled" and file.stem != uid
                   for file in self.folder.glob(uid.split("_")[0] + "_*"))

    def _rests(self, log, gif=False):
        """Whether the bot must not send in the chat now, as Telegram told it to wait: there, or with GIFs in any."""
        return self.manager._select_available_sender(SenderSelection(None, log.sender_bot_id), int(
            log.master_msg_id.split(".")[0]), time.monotonic(), gif, 0).selection is None

    def _turn(self, log, parts=()):
        """Wait until the bot may send these in the chat and the live messages that wait there are gone."""
        gif = TGMsgType.Animation in [part["media"][0] for part in parts if "media" in part][:PORTION]
        while self._rests(log, gif) or any(
                row.telegram_chat_id == int(log.master_msg_id.split(".")[0])
                for row in self.queue.heads(include_payload=False, ready_only=True)):
            yield True

    def _log(self, uid, name, outcome):
        self._write("log", f"{time.strftime('%F %T%z')} {uid} {name}: {outcome}\n".encode(), os.O_APPEND)

    def _write(self, name, content, mode=os.O_TRUNC):
        with open(os.open(self.folder / name, os.O_WRONLY | os.O_CREAT | mode, 0o600), "wb") as file:
            file.write(content)

    def _save(self, name, log):
        members = MsgLogMember.select().where(MsgLogMember.master_msg_id == log.master_msg_id)
        row = {**log.__data__, "pickle": bytes(log.pickle)}  # PostgreSQL gives a memoryview.
        self._write(name, pickle.dumps({"row": row, "members": [dict(member.__data__) for member in members]}))

    def _there(self, uid):
        log = self.db.get_msg_log(master_msg_id=self.targets[uid][0])
        return log, own_parts(log and log.aggregate, uid)

    def _edit(self, uid):
        """Bring the forward in, a few pictures with each edit. ETM's record says how far it is, after a restart too."""
        parts = []
        try:
            while True:
                log, there = self._there(uid)
                if there and len(there) >= count_of_all(there):
                    return self._report(uid)
                row_id = self._own_row(uid, log)
                if row_id is None or self.queue.held(row_id):  # Held: the same edit once more, as asked.
                    log, placed, _ = self._placeholder(uid)
                    if not there:
                        self._check_nothing_waits(uid, log)
                    yield from self._turn(log, parts[len(there):])
                    if not parts:
                        parts = self._fetch(uid, placed[0])
                        if sum("media" in part for part in parts) + marks(parts) != self.targets[uid][1]:
                            raise Left(f"not all of the {self.targets[uid][1]} pictures came")
                        continue  # That took a while.
                    try:
                        with self.live.scheduler._lock:
                            row_id = self._enqueue(uid, parts)
                    except Busy:  # Between two edits it goes first.
                        if not there:
                            raise
                        yield True
                        continue
                unanswered = yield from self._unanswered(uid, row_id)
                if unanswered:
                    return unanswered
                if len(self._there(uid)[1]) == len(there):
                    return DROPPED
        except NotYet:
            raise
        except Exception as error:
            _, there = self._there(uid)
            if not there:
                raise
            reason = error if isinstance(error, Left) else traceback.format_exc()
            return f"PARTLY edited, {len(there)} of {count_of_all(there)} parts. Set .go again, or .undo: {reason}"
        finally:
            self._drop(parts)

    def _unanswered(self, uid, row_id):
        """Wait for the end of the edit. Gives None if ETM is done with it, else that Telegram's answers were lost."""
        log = self.db.get_msg_log(master_msg_id=self.targets[uid][0])
        while self.queue.contains(row_id) and not self.queue.held(row_id):
            # Whatever ETM keeps the edit back for: also to try it again, for example after a refused picture.
            yield (self.live.scheduler._row_not_before.get(row_id, 0) > time.monotonic()
                   or self._rests(log, row_id in self.queue.gif_rows))
        with self.queue._lock:
            row = self.queue.connection.execute(
                "SELECT delivery_state, delivery_hold, hold_reason FROM outbound_queue WHERE id=?", (row_id,),
            ).fetchone()
        if row is None:
            return None
        state, hold, reason = row
        if classify(state, hold) is RowState.AGGREGATION_FAILED:
            container, _ = self.targets[uid]
            # ETM puts a recall of another part that comes at once after a link into the same row: then it stays.
            if self._own_row(uid, self.db.get_msg_log(master_msg_id=container)) == row_id:
                self._remove_held(row_id, container)
            raise Left(f"Telegram refused the edit: {reason or hold}")
        # The answer was lost twice.
        return (f"UNKNOWN whether the edit is in the message; queue row {row_id} is held: {hold}. "
                "Set .go again, or .undo; no /confirm_send for this row")

    def _swap(self, uid, name):
        """Put the link where the note is, or for ``undo`` the note back: ETM's own edit of one part to one part.

        The edit is made also if the record has this text already: after lost answers Telegram may show the other one.
        """
        log = self._placeholder(uid)[0]
        row_id = self._own_row(uid, log)
        if row_id is None or self.queue.held(row_id):
            self._check_nothing_waits(uid, log)
            yield from self._turn(log)
        with self.live.scheduler._lock:
            log, (member,), _ = self._placeholder(uid)
            row_id = self._own_row(uid, log)
            if row_id is None or self.queue.held(row_id):
                message = member_message(member)
                message.text = self.links[uid] if name == "go" else NOTE
                row_id = self._enqueue(uid, [{**member, "snapshot": encode(message, None)}])
        unanswered = yield from self._unanswered(uid, row_id)
        if unanswered:
            return unanswered
        log, (new,), _ = self._placeholder(uid)
        if new["source_revision"] == member["source_revision"]:
            return DROPPED
        self._save(f"{uid}.after", log)
        done = "edited: the link is in the message" if has_forward(log.aggregate, uid) else "the old text is back"
        return f"{done}, {self._compared(uid, log)}"

    def _placeholder(self, uid):
        """The stored message, the member with the note or link in it, or the first parts of the forward, and where."""
        container, _ = self.targets[uid]
        log = self.db.get_msg_log(master_msg_id=container)
        if log is None or not log.aggregate:
            raise Left("not a message with a list of members")
        for position, member in enumerate(log.aggregate["children"]):
            if member["source_id"] == uid:
                message, part, placed = member_message(member), None, [member]
                if uid not in self.links and message.text != NOTE:
                    part, placed = message_part(message), own_parts(log.aggregate, uid)
                if (not part and (message.text not in (NOTE, self.links.get(uid, NOTE)) or message_part(message))
                        or any(member["status"] != MemberStatus.ACTIVE for member in placed) or member["reply"]
                        or log.aggregate["children"][position:position + len(placed)] != placed):
                    raise Left("the note is not there any more")
                return log, placed, position
        raise Left("the forward is not in this message")

    def _fetch(self, uid, old):
        """The parts that the QQ plugin makes of the forward now, with their files stored for ETM's queue."""
        qq = coordinator.slaves["milkice.qq"].QQClient
        if not self._qq_is_there():
            raise Left("QQ is not connected") if self.qq_was_there else NotYet
        group, message_id = map(int, uid.split("_"))

        async def feed():
            account = await qq.coolq_api_query("get_login_info")
            stored = await qq.coolq_api_query("get_msg", message_id=message_id)
            if ((stored["group_id"], stored["message_id"]) != (group, message_id)
                    or [segment["type"] for segment in stored["message"]] != ["forward"]):
                raise Left("QQ has another message under this ID")
            await qq.coolq_bot._handle_event({
                "post_type": "message", "message_type": "group", "sub_type": "normal", "anonymous": None, "font": 0,
                "raw_message": "", "self_id": account["user_id"], "group_id": group, "message_id": message_id,
                "message_seq": stored["message_seq"], "message": stored["message"], "time": stored["time"],
                "source_time": stored["time"], "user_id": stored["sender"]["user_id"],
                "sender": {"age": 0, "area": "", "card": "", "level": "", "role": "member", "sex": "unknown",
                           "title": "", **stored["sender"]},
            })

        with self.lock:
            self.fetching, self.parts, self.faults, self.total = (uid, old), [], [], None
        decorator, plugins_own = qq.msg_decorator, type(qq.msg_decorator).fits_telegram
        if uid in self.gone:  # With one picture left, the plugin leaves the times out to fit a photo's caption.
            decorator.fits_telegram = lambda parts: (
                any(part.filename in self.gone[uid] for part in parts) or plugins_own(decorator, parts))
        try:
            asyncio.run_coroutine_threadsafe(feed(), qq.loop).result(FETCH_SECONDS)
        finally:
            vars(decorator).pop("fits_telegram", None)
            with self.lock:
                self.fetching, parts = None, self.parts
                complete = parts and len(parts) == self.total and not self.faults
            if not complete:
                self._drop(parts)
        if not complete:
            raise Left(f"{len(parts)} of {self.total} parts came; {self.faults}")
        return parts

    def _drop(self, parts):
        for part in parts:
            self.live.drop_file(part, {})

    def _own_row(self, uid, log):
        """The edit that ETM still has in its queue, waiting or held; what it brings is not in the message yet."""
        there = len(own_parts(log and log.aggregate, uid))
        for row in self.queue.aggregation_rows():
            context = decode_aggregation(row.log_context)
            if context.get("container_id") == self.targets[uid][0] and (
                    changes_only(context, log.aggregate, uid) if uid in self.links
                    else context["kind"] == ContextKind.AGGREGATE
                    and len(own_parts(context["aggregate"], uid)) > there):
                return row.id
        return None

    def _check_nothing_waits(self, uid, log):
        """ETM must have no other change of this message, and nothing that joins it. Gives our own held edit."""
        own = self._own_row(uid, log)
        held = own if self.queue.held(own) else None
        chat_id, message_id = map(int, log.master_msg_id.rsplit(".", 1))
        members = {member_identity(member) for member in log.aggregate["children"]}
        for row in self.queue.aggregation_rows():
            if row.id == held:
                continue
            context = decode_aggregation(row.log_context)
            base = context.get("base") or {}
            if (log.master_msg_id in [context.get(name) for name in ("container_id", "replaces", "old_container_id")]
                    or row.telegram_chat_id == chat_id and base.get("message_id") == message_id
                    or members & _member_identities(context)):
                raise (Left if self.queue.held(row.id) else Busy)("another change of the message waits in the queue")
        if any(stream.base and key[1] == chat_id and stream.base["message_id"] == message_id
               for key, stream in self.live.streams.items()):
            raise Left("new messages still join this one")
        return held

    def _render(self, members, confirmed, sender_bot_id):
        sender = SenderSelection(None, sender_bot_id)
        emoji = coordinator.master.custom_emoji.lookup if self.manager._sender_can_send_custom_emoji(sender) else None
        return render_members(members, admin_id=self.live.admin_id, display_timezone=self.live.display_timezone,
                              confirmed=confirmed, author_emoji=emoji)

    @staticmethod
    def _request(log, rendered, context=None):
        """The edit of the stored message."""
        chat_id, message_id = map(int, log.master_msg_id.rsplit(".", 1))
        operation, content = "edit_message_text", {"text": rendered.html, "parse_mode": "HTML"}
        if log.aggregate.get("caption"):  # The photo stays as it is.
            operation = "edit_message_caption"
            content = {"caption": rendered.html.replace(RICH_MEDIA_SLOT, ""), "parse_mode": "HTML"}
        elif rendered.media:
            # With a parse mode, ETM would make a photo of a message with one picture. That can neither go back to text
            # nor take the pictures of a second forward.
            content = {"text": rendered.html,
                       RICH_MEDIA_KEY: [_INPUT_MEDIA[kind](file) for kind, file in rendered.media]}
        if context:
            content["_live_aggregate"] = True
        return QueueRequest(operation, (), {
            "chat_id": chat_id, "message_id": message_id, **content,
            # Not as a low row: ETM would send a recall that waits behind one before it.
            "_required_sender_bot_id": log.sender_bot_id or "__main__", "_send_mode": "eventual",
        }, encode_aggregation(context) if context else None)

    def _enqueue(self, uid, parts):
        """Put the next edit into ETM's queue. The caller holds the lock of the queue's scheduler."""
        log, placed, position = self._placeholder(uid)
        note, there = placed[0], 0 if uid in self.links else len(own_parts(log.aggregate, uid))
        held = self._check_nothing_waits(uid, log)
        if any((part["origin_uid"], part["author_uid"]) != (note["origin_uid"], note["author_uid"]) for part in parts):
            raise Left("the forward is from another chat or sender")
        old = log.aggregate
        if there:
            if count_of_all(placed) != len(parts):
                raise Left("QQ gives the forward in other parts than before")
            own = [*placed, *parts[there:]]
        else:
            parts[0]["source_revision"] = note["source_revision"] + 1
            own = [apply_member_event(note, MemberEvent.NEW_REVISION, parts[0]).member, *parts[1:]]
        before, after = old["children"][:position], old["children"][position + len(placed):]
        if not self.live.fits([*before, *own, *after], updating=True, confirmed=old):
            raise Left("it does not fit into one message")
        pictures = [index for index in range(there, len(parts)) if "media" in parts[index]]
        if len(pictures) > PORTION:  # Up to a picture: a name without the picture after it would read wrong.
            own = own[:pictures[PORTION - 1] + 1]
        children = copy.deepcopy([*before, *own, *after])
        new = make_aggregate(children, old["revision"] + 1, admin_id=self.live.admin_id,
                             display_timezone=self.live.display_timezone, confirmed=old)
        for whole, inner in ((old["children"], placed), (children, own)):
            rendered = self._render(whole, old, log.sender_bot_id)
            blocks = [self._render(part, old, log.sender_bot_id).html for part in (before, inner, after) if part]
            if rendered.html != "\n\n".join(blocks):
                raise Left("the HTML of the other members would change")
        if others(old, uid) != others(new, uid):
            raise Left("the text of the other members would change")

        if not has_forward(old, uid):
            self._save(f"{uid}.before", log)
        if held:
            self._remove_held(held, log.master_msg_id)
        if uid in self.links:
            return self.live.queue_container_update(log.master_msg_id, own)
        chat_id = int(log.master_msg_id.rsplit(".", 1)[0])
        context = dict(format_version=1, kind=ContextKind.AGGREGATE, aggregate=new, container_id=log.master_msg_id,
                       key=(note["origin_uid"], chat_id, log.master_message_thread_id), generation=-1, recent=[],
                       # With this, later changes of the message also wait for the edit after a restart.
                       routing_hint=True,
                       last_new=0, retry_context=None, members=[], appendable=False, replaces=None, handoff=False)
        row_id, _ = self.queue.enqueue_many([self._request(log, rendered, context)],
                                            lambda name: lambda *, chat_id, **kwargs: None)
        if held or (self.folder / f"{uid}.unsettled").exists():
            # Telegram may have made the edit already. Only with this does ETM then ask for the file IDs, and not
            # record the message without them.
            with self.queue._lock, self.queue.connection as connection:
                connection.execute("UPDATE outbound_queue SET unconfirmed_at=created_at WHERE id=?", (row_id,))
        for part in parts[there:len(own)]:
            part.pop("media", None)  # The file is the queue's now.
        self.live.container_tails[log.master_msg_id] = row_id
        self.live.scheduler.wake_event.set()
        return row_id

    def _remove_held(self, row_id, container):
        """Take our own edit, which ETM keeps but sends no more, out of the queue: nothing else removes it."""
        with self.live.scheduler._lock, self.queue._lock:
            if not self.queue.held(row_id):
                raise RuntimeError(f"queue row {row_id} is not held any more")
            with self.queue.connection as connection:
                payload, = connection.execute("SELECT payload FROM outbound_queue WHERE id=?", (row_id,)).fetchone()
                connection.execute("DELETE FROM outbound_queue WHERE id=?", (row_id,))
            self.queue.cleanup_payload_media(payload)
            if self.live.container_tails.get(container) == row_id:
                del self.live.container_tails[container]

    def _report(self, uid):
        container, pictures = self.targets[uid]
        log = self.db.get_msg_log(master_msg_id=container)
        self._save(f"{uid}.after", log)
        own = own_parts(log.aggregate, uid)
        shown, gone = sum(bool(member_message(member).file_id) for member in own), marks(own)
        done = "edited" if shown + gone == pictures else "INCOMPLETE"
        lost = f"{gone} marked as gone, " if gone else ""
        return f"{done}: {len(own)} parts, {shown} of {pictures} pictures, {lost}{self._compared(uid, log)}"

    def _compared(self, uid, log):
        """The stored message against the one before the edit, in words."""
        with open(self.folder / f"{uid}.before", "rb") as file:
            row = pickle.load(file)["row"]
        old, new = pickle.loads(row["pickle"])["aggregate"], log.aggregate
        same = others(old, uid) == others(new, uid) and all(
            row[name] == getattr(log, name) for name in ("master_msg_id", "master_message_thread_id", "sender_bot_id"))
        return (f"revision {old['revision']} to {new['revision']}, "
                f"everything else {'the same' if same else 'NOT THE SAME'}")

    def _undo(self, uid):
        """Edit the old text back, then put back the row and take out the entries of the added parts.

        If ETM has no answer to the edit, the row was never changed, and only our held edit goes from the queue.
        """
        container, _ = self.targets[uid]
        with open(self.folder / f"{uid}.before", "rb") as file:
            saved = pickle.load(file)["row"]
        old = pickle.loads(saved["pickle"])["aggregate"]
        log = self.db.get_msg_log(master_msg_id=container)
        self._check_nothing_waits(uid, log)
        yield from self._turn(log)
        with self.live.scheduler._lock:
            log = self.db.get_msg_log(master_msg_id=container)
            held = self._check_nothing_waits(uid, log)
            recorded = own_parts(log.aggregate, uid)
            if not recorded:
                old = log.aggregate  # With what ETM changed in it since.
            else:
                note, = (member for member in old["children"] if member["source_id"] == uid)
                revisions = [note["source_revision"] + 1, *[1] * (len(recorded) - 1)]
                if others(old, uid) != others(log.aggregate, uid) or [
                        (MemberStatus.ACTIVE, revision) for revision in revisions] != [
                        (member["status"], member["source_revision"]) for member in recorded]:
                    raise Left("the message was changed after the edit")
            rendered = self._render(old["children"], old, log.sender_bot_id)
            if rendered.media and not old.get("caption"):
                # ETM would leave out a picture that Telegram refuses, so they are not sent again with the old text.
                raise Left("other pictures are in the message, and the old text alone would take them out")
            _, answer = self.queue.enqueue_many([self._request(log, rendered)],
                                                lambda name: lambda *, chat_id, **kwargs: None)
            self.live.scheduler.wake_event.set()
        end = time.monotonic() + FETCH_SECONDS
        while not answer.done() and time.monotonic() < end:
            yield self._rests(log)
        try:
            answer.result(0)
        except BadRequest as error:
            if "message is not modified" not in str(error).lower():
                raise Left(f"Telegram refused the old text: {error}") from error
        if held:
            self._remove_held(held, container)
        if not recorded:
            return "the old text is back; the row never had the forward"
        known = {member_identity(member) for member in old["children"]}
        added = [member["source_id"] for member in log.aggregate["children"] if member_identity(member) not in known]
        changed = {name: value for name, value in saved.items() if getattr(log, name) != value}
        with database.atomic():
            counts = (MsgLog.update(changed).where((MsgLog.master_msg_id == container)
                                                   & (MsgLog.pickle == log.pickle)).execute(),
                      MsgLogMember.delete().where((MsgLogMember.master_msg_id == container)
                                                  & MsgLogMember.slave_message_id.in_(added)).execute())
            if counts != (1, len(added)):
                raise RuntimeError(f"the rows changed meanwhile: {counts}")
        return f"old text and row are back, entries of {len(added)} added parts removed"
