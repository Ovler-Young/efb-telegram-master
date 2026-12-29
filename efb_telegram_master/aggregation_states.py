"""Queued aggregation context kinds and states.

An aggregation queue row stores its workflow step in ``log_context``: the
marker byte ``\\x03`` and a pickled dict whose ``kind`` is one of the
``ContextKind`` spellings below, plus the ``frozen`` and ``handoff`` flags.
Those strings are written to existing queues and must keep their spelling;
contexts store plain ``str``, never these classes. ``context_state`` reads a
decoded context into a ``ContextState``.

The delivery columns of the same row (queued, in flight, held, sent_pending)
are a separate machine in ``delivery_states``.
"""
from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING, Optional, Tuple

from typing_extensions import NotRequired, TypedDict

if TYPE_CHECKING:
    from .aggregate import AggregatePayload, SourceMember
    from .message import ETMMsg
    from .utils import OldMsgID


AggregationKey = Tuple[str, int, Optional[str]]
"""The stream a row belongs to: source chat ID, Telegram chat ID, topic."""


class AggregateBase(TypedDict):
    """The confirmed container that a batch builds on."""

    message_id: int
    owner: str | None
    aggregate: AggregatePayload


class SourceSplit(TypedDict):
    """A batch to cut around one of its members, which is sent on its own. Never stored."""

    row_id: int
    before: AggregationContext | None
    after: AggregationContext | None
    tail: NotRequired[int | None]  # Only source_split() sets it.


class AggregationContext(TypedDict):
    """The dict in an aggregation row's ``log_context``, and in ``source_cancellations``.

    Every context has the first three keys. Which of the others it has depends
    on ``kind`` and on the version that wrote it, so read those with ``.get``
    unless the kind guarantees them.
    """

    format_version: int
    kind: str
    """One of the ``ContextKind`` spellings."""
    key: AggregationKey
    members: NotRequired[list[SourceMember]]  # The new members that the row delivers.
    updates: NotRequired[list[SourceMember]]  # member_update: newer versions of delivered members.
    member: NotRequired[SourceMember]  # source, redirect, cancellation.
    aggregate: NotRequired[AggregatePayload]  # aggregate: the frozen container.
    base: NotRequired[AggregateBase | None]
    inherit: NotRequired[bool]  # The base is the predecessor's container, once that is confirmed.
    generation: NotRequired[int]
    recent: NotRequired[list[float]]  # When the latest members arrived.
    last_new: NotRequired[float]
    waiting: NotRequired[bool]
    due: NotRequired[float]
    silent: NotRequired[bool | None]
    lead: NotRequired[SourceMember | None]  # A photo sent just before, which the batch may replace.
    incoming_boundary: NotRequired[bool]
    reply_to: NotRequired[int | None]
    appendable: NotRequired[bool]
    container_id: NotRequired[str | None]
    routing_hint: NotRequired[bool]
    retry_context: NotRequired[AggregationContext | None]  # The batch a frozen request was made from.
    replaces: NotRequired[str | None]
    keep_replaced: NotRequired[bool]
    handoff: NotRequired[bool]
    frozen: NotRequired[bool]
    message: NotRequired[ETMMsg]  # source, redirect: the output as sent.
    old_container_id: NotRequired[str | None]
    old_message_id: NotRequired[OldMsgID | None]
    legacy_context: NotRequired[bytes | None]  # boundary: the ordinary log context of the request.
    supplement_id: NotRequired[int]
    required_sender: NotRequired[str]
    split: NotRequired[SourceSplit]


class ContextKind:
    """Persisted spellings of an aggregation context's ``kind``; never change them."""

    LOGICAL = "logical"
    MEMBER_UPDATE = "member_update"
    AGGREGATE = "aggregate"
    SOURCE = "source"
    REDIRECT = "redirect"
    BOUNDARY = "boundary"
    # Stored in ``source_cancellations``, never in ``outbound_queue``.
    CANCELLATION = "cancellation"


class ContextState(Enum):
    """What an aggregation row is doing; derived from ``kind``, ``frozen`` and ``handoff``."""

    ABSENT = "absent"                    # no row: not yet enqueued, or removed
    LOGICAL = "logical"                  # unsent batch of new members, may still grow
    MEMBER_UPDATE = "member_update"      # pending edit of a confirmed container
    AGGREGATE = "aggregate"              # frozen container request awaiting its receipt
    SOURCE = "source"                    # independent output of one member, not yet frozen
    FROZEN_SOURCE = "frozen_source"      # frozen standalone send or edit of one member
    FROZEN_REDIRECT = "frozen_redirect"  # frozen output of a member that left its container
    HANDED_OFF = "handed_off"            # receipt applied to MsgLog and successors; awaits removal
    BOUNDARY = "boundary"                # ordinary request ordered between batches


def context_state(context: AggregationContext | None) -> ContextState:
    """Read a decoded context into its state. None means no aggregation row."""
    if context is None:
        return ContextState.ABSENT
    kind = context.get("kind")
    if kind in {ContextKind.AGGREGATE, ContextKind.SOURCE, ContextKind.REDIRECT} and context.get("handoff"):
        return ContextState.HANDED_OFF
    if kind in {ContextKind.SOURCE, ContextKind.REDIRECT}:
        if not context.get("frozen"):
            return ContextState.SOURCE
        return ContextState.FROZEN_SOURCE if kind == ContextKind.SOURCE else ContextState.FROZEN_REDIRECT
    try:
        return ContextState(kind)
    except ValueError:
        raise ValueError(f"Unknown aggregation context kind {kind!r}.") from None


def _member_identities(context: AggregationContext) -> set[tuple[str, str]]:
    members = list(context.get("members") or []) + list(context.get("updates") or [])
    if context.get("member"):
        members.append(context["member"])
    if context.get("aggregate"):
        members += context["aggregate"].get("children") or []
    return {(member["origin_uid"], member["source_id"]) for member in members}


def needs_delivered_predecessor(context: AggregationContext, predecessor: AggregationContext | None) -> bool:
    """Whether a row must wait until its predecessor is on Telegram, not only sent first.

    A predecessor that keeps failing stops being an ordering barrier, but an edit
    of a container, an append into the predecessor's container and another
    output of a member the predecessor carries need its Telegram message, so they
    keep waiting. Everything else only keeps order and may go first.
    ``predecessor`` is the predecessor's decoded context, None when it has none.
    """
    kind = context.get("kind")
    if kind == ContextKind.MEMBER_UPDATE:
        return True
    if kind == ContextKind.AGGREGATE:
        return bool(context.get("container_id"))
    if kind == ContextKind.LOGICAL:
        return bool(context.get("inherit")) and not context.get("incoming_boundary")
    if kind in {ContextKind.SOURCE, ContextKind.REDIRECT} and predecessor is not None:
        return bool(_member_identities(context) & _member_identities(predecessor))
    return False


class CloseReason:
    """Why a container closed; logged and counted, never persisted."""

    TELEGRAM_DESTINATION = "telegram-destination"  # a new Telegram message in the destination
    ROUTE_CHANGED = "route-changed"                # the source now delivers to another chat or topic
    IDLE = "idle"                                  # no new member for text_aggregation_idle_seconds
    CAPACITY = "capacity"                          # the pending batch is full
    INDEPENDENT_DELIVERY = "independent-delivery"  # a non-text or command message is sent on its own
    SPLIT_TAIL = "split-tail-"                     # prefix; followed by the kind of the new tail row

    @classmethod
    def split_tail(cls, kind: str) -> str:
        return cls.SPLIT_TAIL + kind
