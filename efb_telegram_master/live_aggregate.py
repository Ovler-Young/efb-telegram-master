"""Logical live text batches executed by the existing outbound worker."""

from __future__ import annotations

import copy
import datetime
import inspect
import logging
import math
import pickle
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Optional, cast

from telegram import InputMedia

from .aggregate import (
    ANIMATION_LIMIT, INPUT_MEDIA, AggregatePayload, MemberEvent, MemberStatus, SourceMember, aggregate_fits, apply_member_event,
    is_rich, length_limit, make_aggregate, member_identity, member_message, render_members, room_to_leave,
    shown_media, within_length,
)
from .aggregation_states import (
    AggregateBase, AggregationContext, AggregationKey, CloseReason, ContextKind, ContextState, SourceSplit,
    needs_delivered_predecessor,
)
from .msg_type import TGMsgType
from .outbound import (
    RICH_MEDIA_KEY, RICH_MEDIA_LIMIT, RICH_MEDIA_SLOT, IllegalAggregationTransitionError,
    QueueRequest, SchedulerStoppedError, _StoredMediaSnapshot, check_receipt,
)
from .queued_log import MESSAGE_PART_VENDOR_KEY, decode_aggregation, encode, encode_aggregation, message_part
from .utils import TgChatMsgIDStr, removal_edit

if TYPE_CHECKING:
    import telegram

    from .bot_manager import TelegramBotManager
    from .db import MsgLog
    from .message import ETMMsg
    from .outbound import QueuedCall, SenderSelection
    from .utils import OldMsgID


@dataclass
class _Stream:
    tail: Optional[int] = None
    base: Optional[AggregateBase] = None
    recent: list[float] = field(default_factory=list)
    last_new: float = 0
    generation: int = 0
    # The (base, generation) the latest close replaced. Only a close overwrites it
    # and only a reopen consumes it; an append leaves it alone.
    closed: Optional[tuple[AggregateBase | None, int]] = None
    # The photo just sent independently, whose caption the next text may join. Memory only.
    lead: SourceMember | None = None
    # The hash of the image just sent independently, which an identical image joins as "(+1)". Memory only.
    digest: bytes | None = None
    # The queue row of the last independent send: the row of that image while there is a digest.
    image_row: int | None = None
    # The sender of the pictures the next one may join, and when the first and last of them were sent. Memory only.
    run: tuple[str, int, int] | None = None
    # The last delivered low row: no message above it takes new members. Memory only.
    low_message_id: int = 0
    # A low delivery has begun, which ends the container only if it queues a row that is not low. Memory only.
    low_delivery: bool = False

    def close(self) -> None:
        self.low_delivery = False
        self.closed = (self.base, self.generation)
        self.base = None
        self.lead = None
        self.digest = None
        self.run = None
        self.generation += 1

    def reopen(self) -> None:
        if self.closed is not None:
            self.base, self.generation = self.closed
            self.closed = None


# How a file goes into the text of a message; a file is a file ID or what the queue stored for it.
# A picture sent at most this many seconds after the one before it, by the same sender, joins its message.
RUN_GAP_SECONDS = 15
# A photo sent longer ago than this is not replaced by a message with the pictures after it.
REPLACEMENT_SECONDS = 60


def _in_order(members: list[SourceMember], added: list[SourceMember]) -> list[SourceMember]:
    """Add members; a picture that came late goes before those sent after it."""
    members = list(members)
    for member in added:
        index = len(members)
        while index and members[index - 1].get("sent_time", 0) > member.get("sent_time", math.inf):
            index -= 1
        members.insert(index, member)
    return members


def _keep_files_in_text(parts: list[SourceMember]) -> None:
    """Mark the parts of a source message with several files that is cut for its length as ``rich``.

    A piece with a single file would otherwise be a photo, whose caption holds 1024 characters.
    """
    for member in parts:
        message = member_message(member)
        part = message_part(message)
        if part and not part.get("rich"):
            message.vendor_specific[MESSAGE_PART_VENDOR_KEY] = {**part, "rich": True}
            member["snapshot"] = encode(message, None)


def _context(payload: bytes | None) -> AggregationContext:
    """Decode the log context of an aggregation row, as ``aggregation_rows`` and ``aggregation_context`` give it."""
    context = decode_aggregation(payload)
    assert context is not None
    return context


# Rows that end a container: later members of the source start a new one.
_INDEPENDENT_KINDS = frozenset({ContextKind.BOUNDARY, ContextKind.SOURCE, ContextKind.REDIRECT})


class LiveTextAggregation:
    # Members delivered this much later than they arrived are part of a backfill
    # rather than live traffic; their containers are held so the run can join.
    BACKFILL_LATENESS_SECONDS = 5.0
    """Keep append eligibility in memory and every unpublished member durable."""

    def __init__(self, manager: TelegramBotManager) -> None:
        self.manager = manager
        self.display_timezone = manager.channel.flag.timezone
        self.queue = manager._outbound_queue
        self.scheduler = manager._outbound_scheduler
        self.streams: dict[AggregationKey, _Stream] = {}
        self.pending_sources: dict[tuple[str, str], int] = {}
        self.container_tails: dict[str, int] = {}
        self._source_delivery: ContextVar[AggregationContext | None] = ContextVar("aggregate_source_delivery",
                                                                                 default=None)
        # The key, the row to be ordered behind, and whether the scheduler lock is still held.
        self._independent: ContextVar[Optional[tuple[AggregationKey, int | None, list[bool]]]] = ContextVar(
            "aggregate_independent", default=None)
        self._close_counts: dict[str, int] = {}
        self._close_logged_at = 0.0
        rows = self.queue.aggregation_rows()
        publication_rows: dict[AggregationKey, list[tuple[QueuedCall, AggregationContext]]] = {}
        predecessors: dict[AggregationKey, set[int]] = {}
        for row in rows:
            context = _context(row.log_context)
            logical = context.get("retry_context") or context
            if context.get("routing_hint"):
                self.container_tails[cast("str", context["container_id"])] = row.id  # A routing hint names it.
                continue
            key = tuple(logical["key"])
            stream = self.streams.setdefault(key, _Stream())
            stream.generation = max(stream.generation, logical.get("generation", 0))
            if row.priority < 0:
                continue  # Nothing is ordered behind a low row.
            publication_rows.setdefault(key, []).append((row, logical))
            if row.predecessor_id is not None:
                predecessors.setdefault(key, set()).add(row.predecessor_id)
            container_id = context.get("container_id") or logical.get("container_id")
            if container_id:
                self.container_tails[container_id] = row.id
            for member in context.get("members", []):
                self.pending_sources[member_identity(member)] = row.id
        # Splitting an older batch inserts rows ahead of already queued media.
        # The terminal dependency, rather than its insertion ID, ends the stream.
        for key, candidates in publication_rows.items():
            terminal = [(row, context) for row, context in candidates if row.id not in predecessors.get(key, set())]
            row, logical = max(terminal or candidates, key=lambda item: item[0].id)
            stream = self.streams[key]
            stream.tail = row.id
            stream.base = (logical.get("base") if logical.get("appendable", True) and logical["kind"] not in _INDEPENDENT_KINDS
                           and logical.get("generation", 0) == stream.generation else None)
            stream.recent = logical.get("recent", [])
            stream.last_new = logical.get("last_new", row.created_at)
            if logical["kind"] in _INDEPENDENT_KINDS and logical.get("generation", 0) < stream.generation:
                # Earlier split rows cannot reopen a container beyond this boundary.
                stream.generation += 1

    @property
    def admin_id(self) -> int | None:
        admins = self.manager.channel.config.get("admins", [])
        return admins[0] if admins else None

    def fits(self, members: list[SourceMember], *, updating: bool = False,
             confirmed: AggregatePayload | None = None) -> bool:
        flag = self.manager.channel.flag
        return aggregate_fits(members, max_members=int(flag("text_aggregation_max_members")),
                              max_payload_bytes=int(flag("text_aggregation_max_payload_bytes")),
                              # A change of a delivered message is not cut.
                              max_animations=RICH_MEDIA_LIMIT if updating else ANIMATION_LIMIT,
                              admin_id=self.admin_id, include_redirected_payload=not updating,
                              display_timezone=self.display_timezone, confirmed=confirmed,
                              author_emoji=self.manager.channel.custom_emoji.lookup)

    def _tail_context(self, stream: _Stream) -> AggregationContext | None:
        if stream.tail is None:
            return None
        payload = self.queue.aggregation_context(stream.tail)
        return decode_aggregation(payload) if payload else None

    def _existing_tail(self, stream: _Stream) -> int | None:
        return stream.tail if stream.tail is not None and self.queue.contains(stream.tail) else None

    def close(self, key: AggregationKey, reason: str) -> None:
        """End the current container for one source.

        Every caller states why (a ``CloseReason``): a silently closed container
        splits the run, and the observable blocks of two or three messages give
        no clue which rule did it.
        """
        stream = self.streams.get(tuple(key))
        if stream is None:
            logging.getLogger(__name__).debug("No live aggregation stream to close for %s (%s).", key, reason)
        else:
            stream.close()
            # One line a minute, with a tally: every container close splits a run,
            # and which rule did it is the only way to tell why. Unthrottled, this
            # would flood an active chat.
            self._close_counts[reason] = self._close_counts.get(reason, 0) + 1
            now = time.monotonic()
            if now - self._close_logged_at >= 60.0:
                self._close_logged_at = now
                logging.getLogger(__name__).warning(
                    "Live aggregation container closes in the last interval: %s (latest %s)",
                    dict(self._close_counts), reason,
                )
                self._close_counts.clear()

    def reopen(self, row: QueuedCall) -> None:
        """Rejoin the text run a discarded media row had ended.

        An undeliverable media row is removed without ever reaching Telegram, so
        the boundary it created was phantom: restore the container it closed
        instead of starting a new one.
        """
        from .queued_log import decode_aggregation
        context = decode_aggregation(row.log_context) if row.log_context else None
        if not context:
            return
        stream = self.streams.get(tuple(context["key"]))
        if stream is not None:
            # Even with repeats queued behind it, the image never arrived: later copies must not join it.
            stream.digest = None
        if stream is None or stream.tail != row.id:
            # A later row already continued the run, or there is no stream.
            logging.getLogger(__name__).debug("Discarded queue row %s is not a live aggregation tail.", row.id)
            return
        predecessor = row.predecessor_id
        stream.tail = predecessor if predecessor and self.queue.contains(predecessor) else None
        stream.reopen()
        self.scheduler.wake_event.set()

    def close_destination(self, chat_id: int, topic: str | None, replied_to: int | None = None) -> None:
        """New Telegram messages end every source stream in their destination; a photo they reply to stays."""
        with self.scheduler._lock:
            self.queue.close_aggregation_destination(chat_id, topic)
            if replied_to is not None:
                self.queue.keep_message(f"{chat_id}.{replied_to}")
            for key in self.streams:
                if int(key[1]) == chat_id and key[2] == topic:
                    self.close(key, CloseReason.TELEGRAM_DESTINATION)
            self.scheduler.wake_event.set()

    def close_source_routes(self, key: AggregationKey) -> int | None:
        """End former target chats/topics when normal source delivery changes route."""
        key = tuple(key)
        prior_tail = None
        for old_key, old_stream in self.streams.items():
            if old_key[0] == key[0] and old_key != key:
                prior_tail = self._existing_tail(old_stream) or prior_tail
                self.close(old_key, CloseReason.ROUTE_CHANGED)
        return prior_tail

    def is_queued(self, identity: tuple[str, str]) -> bool:
        """Whether a queued row is going to deliver this source; a held row is not."""
        row_id = self.pending_sources.get(identity)
        return row_id is not None and not self.queue.held(row_id)

    def append(self, key: AggregationKey, member: SourceMember, *, silent: bool = False) -> bool:
        """Return False only when this single source needs independent delivery."""
        key = tuple(key)
        identity = member_identity(member)
        with self.scheduler._lock:
            if self.scheduler.stopping:
                raise SchedulerStoppedError("Outbound scheduler stopped.")
            if self.queue.cancelled_source(identity):
                return True
            if self.is_queued(identity):
                pending = self.queue.aggregation_context(self.pending_sources[identity])
                if pending and tuple(_context(pending)["key"]) == key:
                    return True
            if self.manager.channel.db.resolve_source_member(identity[0], identity[1], str(key[1]), key[2]):
                return True
            if not self.fits([member]):
                return False
            now = member["received_time"].timestamp()
            prior_tail = self.close_source_routes(key)
            stream = self.streams.setdefault(key, _Stream())
            if stream.last_new and now - stream.last_new >= float(self.manager.channel.flag("text_aggregation_idle_seconds")):
                self.close(key, CloseReason.IDLE)
            if stream.run:
                author, first, last = stream.run
                sent_time = member.get("sent_time", first)
                stream.run = (author, min(first, sent_time), max(last, sent_time)) if author == member["author_uid"] else None
            self._add(stream, key, [member], prior_tail, silent)
            return True

    def _add(self, stream: _Stream, key: AggregationKey, added: list[SourceMember], prior_tail: int | None,
             silent: bool) -> None:
        """Add new members to the batch that is not sent yet, or queue them as the next one."""
        now = added[0]["received_time"].timestamp()
        stream.recent = [stamp for stamp in stream.recent if now - stamp < 3][-2:] + [now]
        stream.last_new = now
        context = self._tail_context(stream)
        if (context and stream.tail is not None
                and context["kind"] == ContextKind.LOGICAL and context["generation"] == stream.generation
                and not context.get("incoming_boundary")):
            members = _in_order(context["members"], added)
            if self.fits(members):
                context.update(members=members, recent=stream.recent, last_new=now)
                if not context.get("waiting") and len(stream.recent) > 2:
                    context.update(waiting=True, due=context["members"][0]["received_time"].timestamp()
                                   + float(self.manager.channel.flag("text_aggregation_window_seconds")))
                if self.queue.replace_logical_aggregation(stream.tail, encode_aggregation(context)):
                    for member in added:
                        self.pending_sources[member_identity(member)] = stream.tail
                        self.queue.observe_metrics(lambda metrics: metrics.record_aggregation_source())
                    self.scheduler.wake_event.set()
                    return
            # Pending capacity becomes a publication boundary, but GIFs that are too many for one call join by the next edit.
            if not self.fits(members, updating=True):
                self.close(key, CloseReason.CAPACITY)
        predecessor = self._existing_tail(stream) or prior_tail
        inherit = bool(predecessor and context and context.get("generation") == stream.generation and not context.get("incoming_boundary"))
        # The window applies from the first member: otherwise the container is
        # dispatched before it can absorb the run, and every later member starts
        # a new container instead of joining this one.
        window = float(self.manager.channel.flag("text_aggregation_window_seconds"))
        # A member that is already late when it reaches the aggregator belongs
        # to a backfill: hold its container for the window so the rest of the
        # run can join it. Fresh traffic still publishes immediately, except
        # pictures in quick succession, which would need an edit each.
        waiting = ((time.time() - now) >= self.BACKFILL_LATENESS_SECONDS
                   or "media" in added[0] and len(stream.recent) > 2)
        context = AggregationContext(
            format_version=1, kind=ContextKind.LOGICAL, key=key, members=added,
            base=stream.base, inherit=inherit, generation=stream.generation,
            recent=stream.recent, last_new=now, waiting=waiting,
            due=(now + window) if waiting else now,
            silent=silent, lead=stream.lead)
        stream.lead = None
        self._enqueue_batch(stream, context, predecessor)

    def in_run(self, key: AggregationKey, author_uid: str, sent_time: int) -> bool:
        """Whether a picture sent then belongs to the pictures its sender is posting in this chat."""
        stream = self.streams.get(tuple(key))
        author, first, last = stream.run if stream and stream.run else (None, 0, 0)
        return author == author_uid and first - RUN_GAP_SECONDS <= sent_time <= last + RUN_GAP_SECONDS

    def join_run(self, key: AggregationKey, members: list[SourceMember], *, silent: bool = False,
                 digest: bytes | None = None) -> bool:
        """Add the pictures of one source message to the message with the pictures its sender posted just before.

        Returns False if they do not belong to these or need more than one message.
        """
        key = tuple(key)
        with self.scheduler._lock:
            if self.scheduler.stopping:
                raise SchedulerStoppedError("Outbound scheduler stopped.")
            author, sent_time = members[0]["author_uid"], members[0].get("sent_time")
            if (sent_time is None or not any("media" in member for member in members)
                    or not self.in_run(key, author, sent_time)
                    or self._fitting_parts(members) < len(members)):
                return False
            stream = self.streams[key]
            assert stream.run is not None
            _, first, last = stream.run
            self._batch_unsent_photo(stream, key)
            self._add(stream, key, members, self.close_source_routes(key), silent)
            stream.run = author, min(first, sent_time), max(last, sent_time)
            stream.digest, stream.image_row = digest, stream.tail
            return True

    def _batch_unsent_photo(self, stream: _Stream, key: AggregationKey) -> None:
        """Turn a photo that still waits in the queue into a batch, so that the next picture goes out with it."""
        lead, row_id = stream.lead, stream.image_row
        if lead is None or row_id is None or row_id != stream.tail:
            return

        def batch(request: dict[str, Any]) -> bytes | None:
            file = request["photo"]
            return encode_aggregation({
                "format_version": 1, "kind": ContextKind.LOGICAL, "key": key,
                "members": [{**lead, "media": (TGMsgType.Photo, file)}], "base": None, "inherit": False,
                "generation": stream.generation, "recent": stream.recent, "last_new": stream.last_new, "waiting": False,
                "due": stream.last_new, "silent": request.get("disable_notification"), "lead": None,
            }) if isinstance(file, _StoredMediaSnapshot) else None

        if self.queue.batch_waiting_photo(row_id, batch):
            stream.lead = None
            self.pending_sources[member_identity(lead)] = row_id
            self.manager._run_database_update_callback(self.manager._pop_queued_completion_callback(row_id))

    def keep_photo(self, key: AggregationKey, identity: tuple[str, str]) -> None:
        """Leave a photo that changes, or that somebody reacted to, out of the message with the pictures after it."""
        with self.scheduler._lock:
            stream = self.streams.get(tuple(key))
            if stream and stream.lead and member_identity(stream.lead) == identity:
                stream.lead = stream.run = None
            for row in self.queue.aggregation_rows():
                context = _context(row.log_context)
                lead = context.get("lead")
                if context["kind"] == ContextKind.LOGICAL and lead and member_identity(lead) == identity:
                    context["lead"] = None
                    self.queue.replace_logical_aggregation(row.id, encode_aggregation(context))
                elif context.get("replaces") and identity in map(member_identity, context["members"]):
                    self.queue.keep_message(context["replaces"])

    def _enqueue_batch(self, stream: _Stream, context: AggregationContext, predecessor: int | None) -> None:
        key = context["key"]
        kwargs: dict[str, object] = {"chat_id": key[1], "text": "", "_slave_id": key[0], "_send_mode": "eventual"}
        answered = context.get("reply_to")
        if answered is not None:
            log = self.manager.channel.db.get_msg_log(master_msg_id=TgChatMsgIDStr(f"{key[1]}.{answered}"),
                                                      include_managed_alt=True)
            if log:
                # Also in the context: a row that is tried again is restored from it.
                context["required_sender"] = log.sender_bot_id or "__main__"
                kwargs["_required_sender_bot_id"] = context["required_sender"]
        request = QueueRequest("send_message", (), kwargs,
                               encode_aggregation(context), predecessor_id=predecessor)
        stream.tail, _ = self.queue.enqueue_many([request], self.manager._queue_operation)
        for member in context["members"]:
            self.pending_sources[member_identity(member)] = stream.tail
            self.queue.observe_metrics(lambda metrics: metrics.record_aggregation_source())
        self.scheduler.wake_event.set()

    def send_parts(self, key: AggregationKey, parts: list[SourceMember], *, silent: bool = False,
                   digest: bytes | None = None, reply_to: int | None = None) -> int:
        """Queue the first parts of a source message as one Telegram message, as many as it can hold.

        Returns how many these are, 0 if the first part needs independent delivery. ``digest`` is the
        hash of the last part's picture, which an identical picture joins as "(+1)". A message that
        replies to ``reply_to`` takes no later messages.
        """
        size = self._fitting_parts(parts)
        if not size:
            return 0
        key = tuple(key)
        now = parts[0]["received_time"].timestamp()
        with self.scheduler._lock:
            if self.scheduler.stopping:
                raise SchedulerStoppedError("Outbound scheduler stopped.")
            prior_tail = self.close_source_routes(key)
            stream = self.streams.setdefault(key, _Stream())
            self.close(key, CloseReason.INDEPENDENT_DELIVERY)
            stream.recent, stream.last_new = [now], now
            context = AggregationContext(
                format_version=1, kind=ContextKind.LOGICAL, key=key, members=parts[:size], base=None, inherit=False,
                generation=stream.generation, recent=stream.recent, last_new=now, waiting=False, due=now,
                silent=silent, lead=None)
            if reply_to is not None:
                # What came after would read as part of the reply.
                context.update(reply_to=reply_to, appendable=False, incoming_boundary=True)
            self._enqueue_batch(stream, context, self._existing_tail(stream) or prior_tail)
            if size == len(parts) and reply_to is None:
                stream.digest, stream.image_row = digest, stream.tail
                if any("media" in part for part in parts):
                    self._start_run(stream, parts[0])
        return size

    @staticmethod
    def _start_run(stream: _Stream, member: SourceMember) -> None:
        sent_time = member.get("sent_time")
        stream.run = (member["author_uid"], sent_time, sent_time) if sent_time is not None else None

    def _fitting_parts(self, parts: list[SourceMember]) -> int:
        """How many of the first parts one Telegram message can hold."""
        rendered = render_members(parts, admin_id=self.admin_id, display_timezone=self.display_timezone)
        if len(rendered.media) > 1 and not within_length(rendered, None, room_to_leave(rendered, len(parts))):
            _keep_files_in_text(parts)
        ranges = rendered.ranges
        sizes: list[int] = []
        files, rich = 0, False
        for size, (part, text) in enumerate(zip(parts, ranges), 1):
            files += "media" in part
            rich = rich or is_rich(member_message(part))
            if files <= RICH_MEDIA_LIMIT and text["end"] <= length_limit(None, files, rich):
                sizes.append(size)
        most = next((size for size in reversed(sizes) if self.fits(parts[:size])), 0)
        if most < len(parts):
            # A forwarded record has a line of dashes between two senders; what follows it is another sender's.
            most = max((size for size in sizes if size <= most
                        and (member_message(parts[size]).text or "").lstrip().startswith("- - -")), default=most)
        return most

    @contextmanager
    def independent(self, key: AggregationKey, *, low: bool = False) -> Generator[None]:
        """Order the existing independent send between this topic's text batches.

        A ``low`` send may reach the chat after later texts, so it ends the container only once it is there.
        """
        key = tuple(key)
        # Reserve the ordering boundary until the first independent request is
        # durable. The enqueue hook releases this lock before any blocking wait.
        self.scheduler._lock.acquire()
        reserved = [True]
        try:
            stream = self.streams.setdefault(key, _Stream())
            stream.low_delivery = low
            stream.digest = None
            if not low:
                self.close(key, CloseReason.INDEPENDENT_DELIVERY)
            token = self._independent.set((key, self._existing_tail(stream), reserved))
            try:
                yield
            finally:
                self._independent.reset(token)
        finally:
            if reserved[0]:
                self.scheduler._lock.release()

    def follow_image(self, key: AggregationKey, member: SourceMember, digest: bytes | None, *, lead: bool) -> None:
        stream = self.streams[tuple(key)]
        stream.digest = digest
        stream.last_new = member["received_time"].timestamp()
        if not stream.low_delivery:
            stream.lead = member if lead else None
            self._start_run(stream, member)

    def low_delivered(self, key: AggregationKey, message_id: int) -> None:
        """A low row stands in the chat now: later texts go below it."""
        stream = self.streams.get(tuple(key))
        if stream is not None:
            stream.low_message_id = max(stream.low_message_id, message_id)

    def repeat(self, key: AggregationKey, digest: bytes | None, member: SourceMember, *, silent: bool = False) -> bool:
        """Add an image identical to the one just sent as a text member instead of sending it again."""
        with self.scheduler._lock:
            stream = self.streams.get(tuple(key))
            idle = float(self.manager.channel.flag("text_aggregation_idle_seconds"))
            return bool(stream and digest == stream.digest and not self.queue.held(stream.image_row, or_low=True)
                        and member["received_time"].timestamp() - stream.last_new < idle
                        and self.append(key, member, silent=silent))

    def bind_independent_requests(self, requests: list[QueueRequest]) -> list[QueueRequest]:
        boundary = self._independent.get()
        if boundary is None:
            return requests
        key, predecessor, _ = boundary
        source = self._source_delivery.get()
        stream = self.streams[key]
        if stream.low_delivery and any(request.kwargs.get("_send_mode") != "low" for request in requests):
            self.close(key, CloseReason.INDEPENDENT_DELIVERY)
        contexts: list[QueueRequest] = []
        for request in requests:
            if source is not None:
                context = copy.deepcopy(source)
                context.pop("split", None)
                if request.log_context:
                    from .queued_log import decode
                    context["message"] = decode(request.log_context)[0]
                context.setdefault("message", member_message(context["member"]))
            else:
                context = AggregationContext(
                    format_version=1, kind=ContextKind.BOUNDARY, key=key, generation=stream.generation,
                    recent=stream.recent, last_new=stream.last_new, members=[], legacy_context=request.log_context)
            contexts.append(replace(request, predecessor_id=predecessor, log_context=encode_aggregation(context)))
        return contexts

    def note_independent_enqueued(self, row_id: int, *, low: bool = False) -> None:
        boundary = self._independent.get()
        if boundary is not None:
            key, predecessor, reserved = boundary
            source = self._source_delivery.get()
            split = source.get("split") if source else None
            if source and split:
                for row in self.queue.aggregation_rows():
                    context = _context(row.log_context)
                    if tuple(context["key"]) == key and context["kind"] == ContextKind.LOGICAL:
                        for member in context["members"]:
                            self.pending_sources[member_identity(member)] = row.id
                self.pending_sources.pop(member_identity(source["member"]), None)
                if split["tail"] == split["row_id"]:
                    self.streams[key].tail = max(row.id for row in self.queue.aggregation_rows()
                                                 if tuple(_context(row.log_context)["key"]) == key)
                else:
                    self.streams[key].tail = split["tail"]
                    tail = self._tail_context(self.streams[key])
                    if tail and tail["kind"] in _INDEPENDENT_KINDS:
                        self.close(key, CloseReason.split_tail(str(tail["kind"])))
            else:
                self.streams[key].image_row = int(row_id)
                if not low:
                    self.streams[key].tail = int(row_id)
            if source is not None:
                source.pop("split", None)
            # Additional operations in the same independent delivery stay ordered, but wait for no low row.
            self._independent.set((key, predecessor if low else int(row_id), reserved))
            if reserved[0]:
                reserved[0] = False
                self.scheduler._lock.release()

    def deadline(self, row: QueuedCall) -> float | None:
        # Scheduler heads deliberately omit contexts until a worker is available.
        if row.log_context is None:
            return None
        payload = self.queue.aggregation_context(row.id)
        context = decode_aggregation(payload) if payload else None
        if context is None:
            return None
        failing = self.queue.failing_predecessor(row.id)
        if failing is not None:
            predecessor = decode_aggregation(failing[1]) if failing[1] else None
            if needs_delivered_predecessor(context, predecessor):
                return math.inf
        return context.get("due") if context["kind"] in {ContextKind.LOGICAL, ContextKind.MEMBER_UPDATE} else None

    def materialize(self, row: QueuedCall, selection: SenderSelection) -> QueuedCall:
        context = decode_aggregation(row.log_context) if row.log_context else None
        # The context of an independent output, None for any other row.
        independent = context if context and context["kind"] in {ContextKind.SOURCE, ContextKind.REDIRECT} else None
        if independent and independent["member"]["status"] == MemberStatus.REMOVED:
            context = independent
            member = context["member"]
            resolved = self.manager.channel.db.resolve_source_member(*member_identity(member),
                str(context["key"][1]), context["key"][2])
            if resolved and not resolved[0].aggregate:
                return self._send_removal(row, context, resolved[0], member, selection)
            raise IllegalAggregationTransitionError(row.id, context["kind"], "materialize",
                                                    "A removal edit requires its confirmed standalone message.")
        if independent and not independent.get("frozen"):
            context = independent
            member = context["member"]
            resolved = self.manager.channel.db.resolve_source_member(*member_identity(member),
                str(context["key"][1]), context["key"][2])
            operation = row.operation
            args, kwargs = self.queue.decode_payload_raw(row.payload)
            from telegram import Bot
            kwargs = dict(inspect.signature(getattr(Bot, operation)).bind(None, *args, **kwargs).arguments)
            kwargs.pop("self")
            if resolved:
                log = resolved[0]
                if log.aggregate:
                    context["kind"] = ContextKind.REDIRECT
                    context["old_container_id"] = log.master_msg_id
                else:
                    context["kind"] = ContextKind.SOURCE
                    context["old_container_id"] = None
                    context["old_message_id"] = cast(
                        "OldMsgID", tuple(int(value) for value in log.master_msg_id.rsplit(".", 1)))
                    if operation == "send_message" and log.media_type == "Text":
                        operation = "edit_message_text"
                        kwargs = {name: value for name, value in kwargs.items()
                                  if name in {"chat_id", "text", "parse_mode", "reply_markup", "link_preview_options"}}
                        kwargs["message_id"] = int((log.master_msg_id_alt or log.master_msg_id).rsplit(".", 1)[1])
            context["frozen"] = True
            return self.queue.materialize_aggregation(row.id, operation, kwargs, encode_aggregation(context), selection)
        if context is None or context["kind"] not in {ContextKind.LOGICAL, ContextKind.MEMBER_UPDATE}:
            # Frozen requests are sent as stored.
            return self._quoting_replacement(row) if context and context["kind"] == ContextKind.BOUNDARY else row
        if context["kind"] == ContextKind.MEMBER_UPDATE:
            if not context.get("container_id"):
                member = context["updates"][0]
                resolved = self.manager.channel.db.resolve_source_member(*member_identity(member), str(context["key"][1]), context["key"][2])
                if resolved and not resolved[0].aggregate and member["status"] == MemberStatus.REMOVED:
                    # The message with this picture went out without it, so the photo stays and shows the removal.
                    return self._send_removal(row, context, resolved[0], member, selection)
                if not resolved or not resolved[0].aggregate and resolved[0].media_type not in [
                        kind.value for kind in INPUT_MEDIA]:
                    raise IllegalAggregationTransitionError(
                        row.id, context["kind"], "materialize",
                        "Deferred source update requires its confirmed container.")
                context["container_id"] = resolved[0].master_msg_id
            log = self.manager.channel.db.get_msg_log(
                master_msg_id=TgChatMsgIDStr(context["container_id"]), include_managed_alt=True)
            assert log is not None
            # A photo that the new message went out without shows its change itself.
            saved = log.aggregate or self._photo_aggregate({**context["updates"][0], "source_revision": 0}, log)
            children, apart = copy.deepcopy(saved["children"]), None
            updates = {member_identity(member): member for member in context["updates"]}
            for index, previous in enumerate(children):
                update = updates.get(member_identity(previous))
                if update and update["source_revision"] > previous["source_revision"]:
                    children[index] = apply_member_event(previous, MemberEvent.RECEIPT, update).member
                    if update["status"] == MemberStatus.REMOVED and shown_media(previous, member_message(previous)):
                        # Only the delivered member has the file ID.
                        children[index]["snapshot"] = previous["snapshot"]
                    if (log.aggregate and update["status"] == MemberStatus.ACTIVE and saved.get("caption")
                            and not self.fits(children, updating=True, confirmed=saved)):
                        # The message took this change before it became a photo, which has no room for it.
                        children[index], apart = previous, update
                elif update:  # The message was sent with a later change already.
                    self.drop_file(update, previous)
            if apart:
                return self._send_apart(row, context, log.master_msg_id, apart, selection)
            if not self.fits(children, updating=True, confirmed=saved):
                raise IllegalAggregationTransitionError(
                    row.id, context["kind"], "materialize",
                    "Source changes require independent output before container update.")
            base = AggregateBase(message_id=int(log.master_msg_id.rsplit(".", 1)[1]), owner=log.sender_bot_id,
                                 aggregate=saved)
            members: list[SourceMember] = []
        else:
            if not self.fits(context["members"]):
                self._split_batch(row, context)
            base = self._batch_base(context)
            if base and context.get("base"):
                # An update confirmed after this batch was queued is the state to build on.
                log = self.manager.channel.db.get_msg_log(
                    master_msg_id=TgChatMsgIDStr(f"{context['key'][1]}.{base['message_id']}"))
                if log and log.aggregate and log.aggregate["revision"] > base["aggregate"]["revision"]:
                    base = AggregateBase({**base, "aggregate": log.aggregate})
            members = context["members"]
            children = None
        owner = base["owner"] if base else None
        # The delivered message that this row edits, None if it sends a new one.
        edited = base if (
            base is not None and owner == selection.sender_bot_id
            and (context["kind"] == ContextKind.MEMBER_UPDATE
                 or self.fits(base["aggregate"]["children"] + members, confirmed=base["aggregate"]))) else None
        if context["kind"] == ContextKind.MEMBER_UPDATE and not edited:
            raise IllegalAggregationTransitionError(row.id, context["kind"], "materialize",
                                                    "Existing aggregate updates require the original owner.")
        replaced = None
        if children is None:
            children = edited["aggregate"]["children"] + members if edited else members
            if base and not edited and owner == selection.sender_bot_id:
                replaced = self._with_photo(context["key"], base, members)
                children = replaced or members
        revision = edited["aggregate"]["revision"] + 1 if edited else 1
        confirmed = edited["aggregate"] if edited else None
        # The emoji lookup reads only memory; an author whose emoji is not ready keeps the plain header.
        author_emoji = (self.manager.channel.custom_emoji.lookup
                        if self.manager._sender_can_send_custom_emoji(selection) else None)
        aggregate = make_aggregate(children, revision, admin_id=self.admin_id, display_timezone=self.display_timezone,
                                   confirmed=confirmed, author_emoji=author_emoji)
        rendered = render_members(children, admin_id=self.admin_id, display_timezone=self.display_timezone,
                                  confirmed=confirmed, author_emoji=author_emoji)
        kwargs: dict[str, object] = dict(
            chat_id=context["key"][1], text=rendered.html, parse_mode="HTML",
            disable_notification=bool(replaced) or context["silent"], _live_aggregate=True)
        operation = "send_message"
        if edited:
            operation = "edit_message_text"
            kwargs.pop("disable_notification")
            kwargs["message_id"] = edited["message_id"]
            if aggregate.get("caption") and not any("media" in child for child in children):
                operation = "edit_message_caption"
                kwargs["caption"] = str(kwargs.pop("text")).replace(RICH_MEDIA_SLOT, "")
        elif context["key"][2] is not None:
            kwargs["message_thread_id"] = int(context["key"][2])
        answered = context.get("reply_to")
        if answered is not None and operation == "send_message":
            kwargs.update(reply_to_message_id=answered, allow_sending_without_reply=True)
        if rendered.media and operation != "edit_message_caption":
            kwargs[RICH_MEDIA_KEY] = [INPUT_MEDIA[kind](file) for kind, file in rendered.media]
            if rendered.rich:
                del kwargs["parse_mode"]  # With it, a single file goes out as a normal photo or video.
        frozen = AggregationContext(
            format_version=1, kind=ContextKind.AGGREGATE, key=context["key"], aggregate=aggregate,
            generation=context["generation"], recent=context["recent"], last_new=context["last_new"],
            retry_context=copy.deepcopy(context) if context["kind"] == ContextKind.LOGICAL else None,
            container_id=f"{context['key'][1]}.{edited['message_id']}" if edited else None,
            routing_hint=context.get("routing_hint", False),
            members=replaced or context.get("members", []), appendable=context.get("appendable", True),
            replaces=f"{context['key'][1]}.{base['message_id']}" if base and replaced else None, handoff=False)
        result = self.queue.materialize_aggregation(row.id, operation, kwargs, encode_aggregation(frozen), selection)
        if edited:
            self.container_tails[f"{context['key'][1]}.{edited['message_id']}"] = row.id
        for member in replaced or ():
            self.pending_sources[member_identity(member)] = row.id
        return result

    def _with_photo(self, key: AggregationKey, base: AggregateBase,
                    members: list[SourceMember]) -> list[SourceMember] | None:
        """The members of a photo just sent with the pictures after it, for one new message that takes its place.

        Telegram cannot add a picture to a photo. None if the photo stays: one that is older, that somebody
        reacted to, or that gets only text.
        """
        log = self.manager.channel.db.get_msg_log(master_msg_id=TgChatMsgIDStr(f"{key[1]}.{base['message_id']}"))
        children = _in_order(copy.deepcopy(base["aggregate"]["children"]), members)
        return children if (
            log and base["aggregate"].get("caption") and not log._misc().get("reactions")
            and any("media" in member for member in members)
            # The photo's row has just been written, with its time.
            and (datetime.datetime.now() - cast("datetime.datetime", log.time)).total_seconds() <= REPLACEMENT_SECONDS
            and self.fits(children)) else None

    def _send_removal(self, row: QueuedCall, context: AggregationContext, log: MsgLog, member: SourceMember,
                      selection: SenderSelection) -> QueuedCall:
        """Show the removal of a member in its own message."""
        operation, kwargs = self._removal_edit(log, member)
        message = self._with_file(member_message(member), log)
        context.update(kind=ContextKind.SOURCE, old_container_id=None, frozen=True, member=member, handoff=False,
                       old_message_id=cast("OldMsgID", tuple(int(value) for value in log.master_msg_id.rsplit(".", 1))),
                       message=message)
        return self.queue.materialize_aggregation(row.id, operation, kwargs, encode_aggregation(context), selection)

    @staticmethod
    def _with_file(message: ETMMsg, log: MsgLog) -> ETMMsg:
        message.type_telegram = TGMsgType(log.media_type)
        message.file_id, message.file_unique_id = log.file_id, log.file_unique_id
        message.mime, message.file_bot_id = log.mime, log.file_bot_id
        return message

    def _quoting_replacement(self, row: QueuedCall) -> QueuedCall:
        """Let a queued message quote the message with several pictures that took the place of a quoted photo."""
        args, kwargs = self.queue.decode_payload_raw(row.payload)
        quoted = kwargs.get("reply_to_message_id")
        log = self.manager.channel.db.get_msg_log(
            master_msg_id=TgChatMsgIDStr(f"{row.telegram_chat_id}.{quoted}"),
            include_managed_alt=True) if quoted else None
        if log is None or not log.aggregate or log.master_msg_id.endswith(f".{quoted}"):
            return row
        kwargs["reply_to_message_id"] = int(log.master_msg_id.rsplit(".", 1)[1])
        return replace(row, payload=self.queue.encode_payload(args, kwargs))

    def will_share(self, key: AggregationKey, message_id: int) -> bool:
        """Whether a queued message will add others to a Telegram message."""
        container = f"{key[1]}.{message_id}"
        with self.scheduler._lock:
            for row in self.queue.aggregation_rows():
                context = decode_aggregation(row.log_context)
                if context is None or tuple(context["key"]) != key or not context.get("members"):
                    continue
                base = context.get("base")
                if base and base["message_id"] == message_id or context.get("container_id") == container:
                    return True
        return False

    def _split_batch(self, row: QueuedCall, context: AggregationContext) -> None:
        """Keep the first members in the row, as many as one message can hold, and queue the others right behind it."""
        size = self._fitting_parts(context["members"])
        if not size:
            return
        rest = AggregationContext({**context, "members": context["members"][size:], "base": None, "inherit": False,
                                   "lead": None, "reply_to": None})
        rest.pop("required_sender", None)
        # Later texts join the rest, not this message.
        context.update(members=context["members"][:size], appendable=False)
        rest_id, _ = self.queue.enqueue_many([], self.manager._queue_operation,
                                             logical_split={"row_id": row.id, "before": context, "after": rest})
        for member in rest["members"]:
            self.pending_sources[member_identity(member)] = rest_id
        stream = self.streams[tuple(context["key"])]
        if stream.tail == row.id:
            stream.tail = rest_id
        if stream.image_row == row.id:
            stream.image_row = rest_id

    def _send_apart(self, row: QueuedCall, context: AggregationContext, container_id: str, member: SourceMember,
                    selection: SenderSelection) -> QueuedCall:
        """Send a changed member as a message of its own, and queue the other changes of the row behind it."""
        key = context["key"]
        others = [update for update in context["updates"] if update is not member]
        if others:
            self.queue.enqueue_many([QueueRequest("edit_message_text", (), {
                "chat_id": key[1], "message_id": int(container_id.rsplit(".", 1)[1]), "text": "",
                "_required_sender_bot_id": selection.sender_bot_id or "__main__",
            }, encode_aggregation({**context, "updates": others}), predecessor_id=row.id)], self.manager._queue_operation)
        self.close(key, CloseReason.INDEPENDENT_DELIVERY)
        rendered = render_members([member], admin_id=self.admin_id, history=True)
        member.pop("media", None)
        kwargs: dict[str, object] = dict(
            chat_id=key[1], text=rendered.html, parse_mode="HTML", disable_notification=True)
        if key[2] is not None:
            kwargs["message_thread_id"] = int(key[2])
        if rendered.media:
            kwargs[RICH_MEDIA_KEY] = [INPUT_MEDIA[kind](file) for kind, file in rendered.media]
        frozen = AggregationContext(
            format_version=1, kind=ContextKind.REDIRECT, key=key, member=member, message=member_message(member),
            old_container_id=container_id, generation=context["generation"], members=[], handoff=False, frozen=True)
        return self.queue.materialize_aggregation(row.id, "send_message", kwargs, encode_aggregation(frozen), selection)

    def _batch_base(self, context: AggregationContext) -> AggregateBase | None:
        """The delivered message that a batch joins, None if there is none or if a low row stands below it."""
        base = context.get("base")
        if not base and context.get("lead") and not context.get("incoming_boundary"):
            base = self._image_base(context)
        stream = self.streams.get(tuple(context["key"]))
        return None if base and stream and base["message_id"] < stream.low_message_id else base

    def base_to_join(self, row_id: int) -> AggregateBase | None:
        """The delivered message that a queued batch joins: only the bot that sent it can add to it."""
        payload = self.queue.aggregation_context(row_id)
        context = decode_aggregation(payload) if payload else None
        return self._batch_base(context) if context and context["kind"] == ContextKind.LOGICAL else None

    def _image_base(self, context: AggregationContext) -> AggregateBase | None:
        lead = cast("SourceMember", context["lead"])  # The caller checked it.
        resolved = self.manager.channel.db.resolve_source_member(*member_identity(lead),
                                                                 str(context["key"][1]), context["key"][2])
        log = resolved[0] if resolved else None
        kinds = INPUT_MEDIA if any("media" in member for member in context["members"]) else (TGMsgType.Photo,)
        if (log is None or log.aggregate or log.source_member or log.media_type not in [kind.value for kind in kinds]
                or log.master_msg_id_alt or (log.text or "") != (member_message(lead).text or "")
                or log._misc().get("reactions")):
            return None  # Not sent as a photo, moved, edited or reacted to: what follows starts its own message.
        return {"message_id": int(log.master_msg_id.rsplit(".", 1)[1]), "owner": log.sender_bot_id,
                "aggregate": self._photo_aggregate(lead, log)}

    def _photo_aggregate(self, lead: SourceMember, log: MsgLog) -> AggregatePayload:
        """A photo as a message whose caption has room for others."""
        lead = {**lead, "snapshot": encode(self._with_file(member_message(lead), log), None)}
        aggregate = make_aggregate([lead], 0, admin_id=self.admin_id, display_timezone=self.display_timezone)
        aggregate["caption"] = True
        return aggregate

    def reconcile(self, row: QueuedCall, receipt: telegram.Message | bool, sender_bot_id: str | None,
                  file_bot_id: str | None = None) -> bool:
        context = decode_aggregation(row.log_context)
        if context is None:
            return False
        state = check_receipt(row.id, context)
        if state is ContextState.BOUNDARY:
            raise IllegalAggregationTransitionError(row.id, context["kind"], "receipt",
                                                    "A boundary row is reconciled through its own MsgLog context.")
        if context["kind"] in {ContextKind.SOURCE, ContextKind.REDIRECT}:
            return self._reconcile_source(row, receipt, sender_bot_id, context, file_bot_id)
        assert not isinstance(receipt, bool)  # Only the edit of an independent output can be answered with True.
        complete = self._confirm_media(context["aggregate"], receipt, sender_bot_id)
        current_payload = self.queue.aggregation_context(row.id)
        current = decode_aggregation(current_payload) if current_payload else None
        # The photo stays if somebody replied or reacted to it meanwhile, or if its picture is missing in the new message.
        keep_replaced = not complete or bool((current or {}).get("keep_replaced"))
        replaces = context.get("replaces")
        db = self.manager.channel.db
        saved = db.finalize_aggregate_message(receipt, context["aggregate"], sender_bot_id, replaces=replaces,
                                              keep_replaced=keep_replaced)
        confirmed = cast("AggregatePayload", saved.aggregate)  # finalize_aggregate_message has just written it.
        base = AggregateBase(message_id=receipt.message_id, owner=sender_bot_id, aggregate=confirmed)

        def update_successor(payload: bytes) -> bytes:
            successor = _context(payload)
            if successor.get("inherit") and not successor.get("incoming_boundary") and tuple(successor["key"]) == tuple(context["key"]):
                successor["base"] = base
                successor["inherit"] = False
            if successor["kind"] == ContextKind.MEMBER_UPDATE and not successor.get("container_id"):
                container, identity = saved, member_identity(successor["updates"][0])
                if identity not in map(member_identity, confirmed["children"]):
                    # Its member is in an earlier message if the batch was split meanwhile, or in a photo that stayed.
                    resolved = db.resolve_source_member(*identity, str(context["key"][1]), context["key"][2])
                    container = resolved[0] if resolved else saved
                if container.aggregate:
                    successor["container_id"] = container.master_msg_id
                successor["required_sender"] = container.sender_bot_id or "__main__"
            return encode_aggregation(successor)

        if current and current.get("incoming_boundary"):
            context.update(appendable=False, incoming_boundary=True)
        context["handoff"] = True
        requests = []
        if replaces and not keep_replaced:
            chat_id, message_id = map(int, replaces.rsplit(".", 1))
            requests.append(QueueRequest("delete_message", (), {
                "chat_id": chat_id, "message_id": message_id, "_send_mode": "eventual",
                "_required_sender_bot_id": sender_bot_id or "__main__"}))
        _, changed = self.queue.handoff_aggregation(row.id, encode_aggregation(context), update_successor,
                                                    requests=requests, operation_resolver=self.manager._queue_operation)
        if changed:
            if row.operation == "send_message":
                self.queue.observe_metrics(lambda metrics: metrics.record_aggregation_container())
            members = context.get("members", [])
            if members:
                self.queue.observe_metrics(lambda metrics: metrics.record_aggregation_batch(len(members)))
                confirmed_at = time.time()
                for member in members:
                    self.queue.observe_metrics(lambda metrics: metrics.record_aggregation_confirmation(
                        max(0.0, confirmed_at - member["received_time"].timestamp())))
            self.queue.observe_metrics(lambda metrics: metrics.record_aggregation_payload(
                len(pickle.dumps(confirmed["children"], protocol=5))))
        stream = self.streams.get(tuple(context["key"]))
        if stream and context.get("appendable", True) and stream.generation == context["generation"]:
            stream.base = base
        # A confirmed container update no longer orders later updates of that container.
        if context.get("container_id") and self.container_tails.get(context["container_id"]) == row.id:
            del self.container_tails[context["container_id"]]
        for identity in [identity for identity, row_id in self.pending_sources.items() if row_id == row.id]:
            del self.pending_sources[identity]
        return True

    @staticmethod
    def _confirm_media(aggregate: AggregatePayload, receipt: telegram.Message, sender_bot_id: str | None) -> bool:
        """Keep the file IDs from Telegram's answer in the members: a later edit names every file again.

        Returns whether every file that Telegram had before is in the message.
        """
        complete = True
        api_kwargs = getattr(receipt, "api_kwargs", None) or {}
        file_ids = iter(api_kwargs.get(RICH_MEDIA_KEY, ()))
        for member in aggregate["children"]:
            message = member_message(member)
            media = shown_media(member, message)
            new = member.pop("media", None)
            if media and RICH_MEDIA_KEY in api_kwargs:
                message.type_telegram, message.file_id = media[0], next(file_ids)
                complete = complete and bool(new or message.file_id)
                message.sender_bot_id = message.file_bot_id = sender_bot_id
                member["snapshot"] = encode(message, None)
        if RICH_MEDIA_KEY in api_kwargs and "rich_message" not in api_kwargs:
            aggregate["caption"] = True
        return complete

    def _reconcile_source(self, row: QueuedCall, receipt: telegram.Message | bool, sender_bot_id: str | None,
                          context: AggregationContext, file_bot_id: str | None) -> bool:
        from .msg_type import get_msg_type
        member = context["member"]
        message = context["message"]
        if isinstance(receipt, bool):
            from types import SimpleNamespace
            old_id = context["old_message_id"]
            assert old_id is not None  # Only the edit of a delivered message is answered with True.
            receipt = cast("telegram.Message", SimpleNamespace(chat_id=old_id[0], message_id=old_id[1],
                                                               message_thread_id=context["key"][2]))
        elif member["status"] != MemberStatus.REMOVED:
            message.type_telegram = get_msg_type(receipt)
            message.put_telegram_file(receipt)
        message.sender_bot_id = sender_bot_id
        if member["status"] != MemberStatus.REMOVED:
            message.file_bot_id = file_bot_id or sender_bot_id
        member = copy.deepcopy(member)
        # Telegram file metadata belongs to this output; the complete source stays in its member snapshot.
        source = member_message(member)
        source.file_id, source.file_unique_id = message.file_id, message.file_unique_id
        source.type_telegram, source.mime = message.type_telegram, message.mime
        source.file_bot_id = file_bot_id or sender_bot_id
        if member["status"] != MemberStatus.REMOVED:
            member["snapshot"] = encode(source, None)
        db = self.manager.channel.db
        if context["kind"] == ContextKind.REDIRECT:
            saved = db.finalize_member_redirect(cast("str", context["old_container_id"]), member, message, receipt,
                                                sender_bot_id)
        else:
            saved = db.finalize_source_message(message, receipt, member, sender_bot_id,
                                               old_message_id=context.get("old_message_id"))
        requests = []
        if context["kind"] == ContextKind.REDIRECT:
            old = db.get_msg_log(master_msg_id=TgChatMsgIDStr(cast("str", context["old_container_id"])))
            assert old is not None and old.aggregate is not None  # finalize_member_redirect requires it.
            redirected = next(child for child in old.aggregate["children"] if member_identity(child) == member_identity(member))
            chat_id, message_id = old.master_msg_id.rsplit(".", 1)
            hint = AggregationContext(
                format_version=1, kind=ContextKind.MEMBER_UPDATE, key=context["key"], container_id=old.master_msg_id,
                updates=[redirected], members=[], due=time.time(), appendable=False,
                generation=-1, recent=[], last_new=0, silent=False, routing_hint=True)
            requests.append(QueueRequest("edit_message_text", (), {"chat_id": int(chat_id), "message_id": int(message_id),
                "text": "", "_required_sender_bot_id": old.sender_bot_id or "__main__"}, encode_aggregation(hint),
                predecessor_id=self.container_tails.get(old.master_msg_id)
                    if self.container_tails.get(old.master_msg_id) and self.queue.contains(self.container_tails[old.master_msg_id]) else None))
        context["handoff"] = True
        def update_successor(payload: bytes) -> bytes:
            successor = _context(payload)
            if successor.get("member") and member_identity(successor["member"]) == member_identity(member):
                successor["old_message_id"] = cast(
                    "OldMsgID", tuple(int(value) for value in saved.master_msg_id.rsplit(".", 1)))
                successor["required_sender"] = sender_bot_id or "__main__"
            return encode_aggregation(successor)
        identifiers, _ = self.queue.handoff_aggregation(row.id, encode_aggregation(context), update_successor,
                requests=requests, operation_resolver=self.manager._queue_operation)
        if identifiers:
            self.container_tails[cast("str", context["old_container_id"])] = identifiers[-1]
        if message.commands and member["status"] == MemberStatus.ACTIVE:
            from ehforwarderbot import coordinator
            from .commands import ETMCommandMsgStorage
            module = coordinator.get_module_by_id(message.author.module_id)
            self.manager.channel.commands.register_command(receipt,
                ETMCommandMsgStorage(message.commands, module, member.get("display_prefix") or "", message.text))
        return True

    @staticmethod
    def _removal_edit(log: MsgLog, member: SourceMember) -> tuple[str, dict[str, object]]:
        from ehforwarderbot.message import LinkAttribute
        source = member_message(member)
        prefix = member.get("display_prefix") or ""
        if prefix and not prefix.endswith(":"):
            prefix += ":"
        operation, kwargs = removal_edit(log.media_type, source.text or "", prefix=prefix,
            link=source.attributes if isinstance(source.attributes, LinkAttribute) else None)
        chat_id, message_id = (log.master_msg_id_alt or log.master_msg_id).rsplit(".", 1)
        kwargs.update(chat_id=int(chat_id), message_id=int(message_id))
        return operation, kwargs

    def removal_failed(self, row: QueuedCall, sender_bot_id: str | None) -> None:
        """Keep an uneditable source output and record its removal with a notice."""
        context = decode_aggregation(row.log_context) if row.log_context else None
        if not context or context["kind"] != ContextKind.SOURCE or context["member"]["status"] != MemberStatus.REMOVED:
            return
        _, kwargs = self.queue.decode_payload_raw(row.payload)
        self.manager._enqueue_requests([QueueRequest("send_message", (), dict(
            chat_id=kwargs["chat_id"], text=self.manager._("Message is removed in remote chat."),
            reply_to_message_id=kwargs["message_id"], disable_notification=True, _send_mode="eventual"))])
        self._reconcile_source(row, True, sender_bot_id, context, context["message"].file_bot_id)

    def remove_source_member(self, key: AggregationKey, identity: tuple[str, str]) -> bool:
        """Apply a confirmed source removal to one member, retaining its full saved source."""
        with self.scheduler._lock:
            log, previous, predecessor = self.source_state(key, identity)
            if previous is None:
                self.keep_photo(key, identity)
                return False
            change = apply_member_event(previous, MemberEvent.REMOVE)
            if not change.changed:
                return True
            member = change.member
            member.pop("media", None)
            if self.update_pending_member(key, member):
                return True
            payload = self.queue.aggregation_context(predecessor) if predecessor else None
            pending = decode_aggregation(payload) if payload else None
            independent_pending = pending and pending["kind"] in {ContextKind.SOURCE, ContextKind.REDIRECT}
            if independent_pending and log is None:
                cancelled = self.queue.cancel_pending_source(tuple(key), member)
                if cancelled:
                    for row_id in cancelled:
                        # A withdrawn output finishes its source's delivery, as a discarded one does.
                        self.manager._run_database_update_callback(
                            self.manager._pop_queued_completion_callback(row_id))
                    for stream in self.streams.values():
                        if stream.tail in cancelled:
                            stream.tail = cancelled[stream.tail]
                    self.scheduler.wake_event.set()
                    return True
            if independent_pending:
                context = AggregationContext(
                    format_version=1, kind=ContextKind.SOURCE, key=tuple(key), member=member,
                    message=member_message(member), old_message_id=None, old_container_id=None,
                    generation=-1, members=[], handoff=False)
                request = QueueRequest("send_message", (), {"chat_id": key[1], "text": "[message removed]"},
                                       encode_aggregation(context), predecessor_id=predecessor)
                row_id, _ = self.queue.enqueue_many([request], self.manager._queue_operation)
            elif log and log.aggregate:
                self.queue_container_update(log.master_msg_id, [member], key=key)
            elif log is None:
                self.queue_deferred_update(key, member, predecessor)
            else:
                old_id = cast("OldMsgID", tuple(int(value) for value in
                                                (log.master_msg_id_alt or log.master_msg_id).rsplit(".", 1)))
                context = AggregationContext(
                    format_version=1, kind=ContextKind.SOURCE, key=tuple(key), member=member,
                    message=member_message(member), old_message_id=old_id, old_container_id=None,
                    generation=-1, members=[], handoff=False, frozen=True)
                operation, kwargs = self._removal_edit(log, member)
                kwargs["_required_sender_bot_id"] = log.sender_bot_id or "__main__"
                request = QueueRequest(operation, (), kwargs, encode_aggregation(context), predecessor_id=predecessor)
                row_id, _ = self.queue.enqueue_many([request], self.manager._queue_operation)
            self.scheduler.wake_event.set()
            return True

    def source_state(self, key: AggregationKey,
                     identity: tuple[str, str]) -> tuple[MsgLog | None, SourceMember | None, int | None]:
        """Resolve the newest saved source version in this destination, including queued changes."""
        key = tuple(key)
        resolved = self.manager.channel.db.resolve_source_member(*identity, str(key[1]), key[2])
        log, member = resolved if resolved else (None, None)
        cancellation = self.queue.cancelled_source(identity)
        if cancellation and (member is None or cancellation["member"]["source_revision"] > member["source_revision"]):
            member = cancellation["member"]
        predecessor = None
        for row in self.queue.aggregation_rows():
            context = _context(row.log_context)
            if tuple(context["key"]) != key:
                continue
            if log is not None and (log.master_msg_id == context.get("replaces") or not log.aggregate and (
                    log.master_msg_id == context.get("container_id")
                    or not context.get("container_id") and identity in map(member_identity, context.get("updates", [])))):
                # A change waits while it is replaced, gets its first caption with a text, or has an earlier change waiting.
                log = None
            if log is not None and log.aggregate is None and context["kind"] in {
                    ContextKind.AGGREGATE, ContextKind.MEMBER_UPDATE, ContextKind.LOGICAL}:
                continue
            candidates = list(context.get("members", [])) + list(context.get("updates", []))
            if context.get("member"):
                candidates.append(context["member"])
            if context.get("aggregate"):
                candidates += context["aggregate"]["children"]
            for candidate in candidates:
                if member_identity(candidate) == identity:
                    if member is None or candidate["source_revision"] >= member["source_revision"]:
                        predecessor = row.id
                        member = candidate
        return log, member, predecessor

    def prospective_members(self, container_id: str, key: AggregationKey) -> list[SourceMember]:
        """Account for predecessor snapshots when checking whether a source edit still fits."""
        children = copy.deepcopy(self.manager.channel.db.get_container_members(container_id))
        indexed = {member_identity(member): member for member in children}
        message_id = int(container_id.rsplit(".", 1)[1])
        stream = self.streams.get(tuple(key))
        for row in self.queue.aggregation_rows():
            context = _context(row.log_context)
            if tuple(context["key"]) != tuple(key):
                continue
            candidates: list[SourceMember] = []
            if context.get("container_id") == container_id:
                candidates = context.get("updates", [])
                if context.get("aggregate"):
                    candidates = context["aggregate"]["children"]
            elif context["kind"] == ContextKind.LOGICAL:
                base = context.get("base") or (stream.base if stream and context.get("inherit") else None)
                if base and base["message_id"] == message_id:
                    candidates = context["members"]
            for candidate in candidates:
                identity = member_identity(candidate)
                previous = indexed.get(identity)
                if previous is None:
                    previous = copy.deepcopy(candidate)
                    children.append(previous)
                    indexed[identity] = previous
                elif candidate["source_revision"] > previous["source_revision"]:
                    previous.update(copy.deepcopy(candidate))
        return children

    def queue_deferred_update(self, key: AggregationKey, member: SourceMember, predecessor: int | None, *,
                              sender: str = "__main__", mode: str = "eventual") -> int:
        """Save an edit of a first-send member until its parent has a real receipt."""
        with self.scheduler._lock:
            context = AggregationContext(
                format_version=1, kind=ContextKind.MEMBER_UPDATE, key=tuple(key), container_id=None,
                updates=[member], members=[], due=time.time(), appendable=False,
                generation=-1, recent=[], last_new=0, silent=False)
            request = QueueRequest("edit_message_text", (), {"chat_id": key[1], "message_id": 0, "text": "",
                                   "_required_sender_bot_id": sender, "_send_mode": mode},
                                   encode_aggregation(context), predecessor_id=predecessor)
            row_id, _ = self.queue.enqueue_many([request], self.manager._queue_operation)
            self.scheduler.wake_event.set()
            return row_id

    @contextmanager
    def source_delivery(self, key: AggregationKey, member: SourceMember, *, old_container_id: str | None = None,
                        old_message_id: OldMsgID | None = None, predecessor: int | None = None) -> Generator[None]:
        """Attach durable source finalization to the existing independent dispatch path."""
        with self.independent(key):
            boundary = self._independent.get()
            assert boundary is not None  # independent() has just set it.
            boundary_key, stream_predecessor, reserved = boundary
            if old_message_id and stream_predecessor:
                payload = self.queue.aggregation_context(stream_predecessor)
                tail = decode_aggregation(payload) if payload else None
                if tail and tail.get("routing_hint"):
                    stream_predecessor = None
            parents = [identifier for identifier in (predecessor, stream_predecessor) if identifier is not None and self.queue.contains(identifier)]
            self._independent.set((boundary_key, max(parents) if parents else None, reserved))
            context = AggregationContext(
                format_version=1, kind=ContextKind.SOURCE, key=tuple(key), member=member,
                old_container_id=old_container_id, old_message_id=old_message_id,
                generation=self.streams[tuple(key)].generation, members=[], handoff=False,
                recent=self.streams[tuple(key)].recent, last_new=self.streams[tuple(key)].last_new)
            pending_id = self.pending_sources.get(member_identity(member))
            payload = self.queue.aggregation_context(pending_id) if pending_id else None
            pending = decode_aggregation(payload) if payload else None
            # A photo that the batch was about to replace when Telegram refused it is not one of its members.
            if (pending_id and pending and pending["kind"] == ContextKind.LOGICAL
                    and tuple(pending["key"]) == tuple(key)
                    and member_identity(member) in map(member_identity, pending["members"])):
                index = next(index for index, child in enumerate(pending["members"]) if member_identity(child) == member_identity(member))
                before, after = copy.deepcopy(pending), copy.deepcopy(pending)
                before["members"] = pending["members"][:index]
                after.update(members=pending["members"][index + 1:], base=None, inherit=False, lead=None,
                             generation=self.streams[tuple(key)].generation)
                context["split"] = SourceSplit(
                    row_id=pending_id, before=before if before["members"] else None,
                    after=after if after["members"] else None, tail=self.streams[tuple(key)].tail)
            token = self._source_delivery.set(context)
            try:
                yield
            finally:
                self._source_delivery.reset(token)

    def source_split(self) -> SourceSplit | None:
        source = self._source_delivery.get()
        return source.get("split") if source else None

    def update_pending_member(self, key: AggregationKey, member: SourceMember) -> bool:
        """Merge a source edit/removal only while its request remains unsubmitted."""
        with self.scheduler._lock:
            row_id = self.pending_sources.get(member_identity(member))
            if row_id is None:
                return False
            payload = self.queue.aggregation_context(row_id)
            context = decode_aggregation(payload) if payload else None
            if context is None:
                return False
            if context["kind"] != ContextKind.LOGICAL or tuple(context["key"]) != tuple(key):
                return False
            for position, previous in enumerate(context["members"]):
                if member_identity(previous) == member_identity(member):
                    if member["source_revision"] <= previous["source_revision"]:
                        return True
                    if member["status"] == MemberStatus.REMOVED:
                        context["members"].pop(position)
                        self.pending_sources.pop(member_identity(member), None)
                        if not context["members"]:
                            predecessor = self.queue.cancel_logical_aggregation(row_id, cancelled_member=member)
                            for stream in self.streams.values():
                                if stream.tail == row_id:
                                    stream.tail = predecessor
                            self.drop_file(previous, member)
                            self.scheduler.wake_event.set()
                            return True
                    else:
                        context["members"][position] = member
                    if member["status"] != MemberStatus.REMOVED and not self.fits(context["members"], updating=True):
                        return False
                    saved = self.queue.replace_logical_aggregation(row_id, encode_aggregation(context),
                        cancelled_member=member if member["status"] == MemberStatus.REMOVED else None)
                    if saved:
                        self.drop_file(previous, member)
                    return saved
            return False

    def drop_file(self, member: Mapping[str, object], other: Mapping[str, object]) -> None:
        """Delete the stored file of a version of a member that is not sent, unless the other version has it too."""
        if member.get("media") != other.get("media"):
            self.queue.cleanup_payload_media(self.queue.encode_payload((member.get("media"),), {}))

    def queue_container_update(self, container_id: str, updates: list[SourceMember], *,
                               key: AggregationKey | None = None) -> int:
        """Queue merged source changes with the container's fixed Telegram owner."""
        with self.scheduler._lock:
            log = self.manager.channel.db.get_msg_log(master_msg_id=TgChatMsgIDStr(container_id))
            if not log or not log.aggregate:
                raise ValueError("A container update requires an existing aggregate.")
            chat_id, message_id = container_id.rsplit(".", 1)
            if key is None:
                key = (log.aggregate["children"][0]["origin_uid"], int(chat_id), log.master_message_thread_id)
            key = tuple(key)
            stream = self.streams.get(key)
            # The stream, if this container is still the one its new members join.
            appended = stream if stream and stream.base and stream.base["message_id"] == int(message_id) else None
            predecessor = self._existing_tail(appended) if appended else self.container_tails.get(container_id)
            if predecessor and not self.queue.contains(predecessor):
                predecessor = None
            if predecessor:
                payload = self.queue.aggregation_context(predecessor)
                context = decode_aggregation(payload) if payload else None
                if context and context["kind"] == ContextKind.MEMBER_UPDATE and context["container_id"] == container_id:
                    merged = {member_identity(member): member for member in context["updates"]}
                    outdated: list[tuple[Mapping[str, object], SourceMember]] = []
                    for member in updates:
                        previous = merged.get(member_identity(member))
                        if previous is None or member["source_revision"] > previous["source_revision"]:
                            merged[member_identity(member)] = member
                            outdated.append((previous or {}, member))
                    context["updates"] = list(merged.values())
                    if self.queue.replace_logical_aggregation(predecessor, encode_aggregation(context)):
                        for change in outdated:
                            self.drop_file(*change)
                        self.scheduler.wake_event.set()
                        return predecessor
            context = AggregationContext(
                format_version=1, kind=ContextKind.MEMBER_UPDATE, key=key, container_id=container_id,
                updates=list(updates), members=[], due=time.time(), appendable=appended is not None,
                generation=appended.generation if appended else -1,
                recent=stream.recent if stream else [], last_new=stream.last_new if stream else 0,
                silent=False)
            request = QueueRequest("edit_message_text", (), {"chat_id": int(chat_id), "message_id": int(message_id),
                                   "text": "", "_required_sender_bot_id": log.sender_bot_id or "__main__"},
                                   encode_aggregation(context), predecessor_id=predecessor)
            row_id, _ = self.queue.enqueue_many([request], self.manager._queue_operation)
            self.container_tails[container_id] = row_id
            if appended:
                appended.tail = row_id
            self.scheduler.wake_event.set()
            return row_id
