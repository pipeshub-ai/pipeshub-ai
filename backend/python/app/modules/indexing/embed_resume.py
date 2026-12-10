"""Resuming an interrupted embedding run.

A large record can take longer to embed than one attempt is allowed to run. Its blocks are written
to the record blob before any vector is, and every vector point has an id derived from what it
holds, so a retry of the *same event* can load the stored blocks, see which points already exist
and embed only the rest, instead of parsing and embedding everything again.

What lets a retry trust the points it finds is a marker on the record node, written by the vector
store once it knows which points the record needs and before the first one is written. The marker
is a set of flat, top-level scalar fields so that a partial write leaves the others intact on every
graph provider (a nested object is merged on one provider and replaced on the others):

* ``embedVrid`` the virtual record the points were written under;
* ``embedRev`` the ``contentRev`` the blocks were parsed from;
* ``embedKey`` the embedding setup (provider, model, dimension, sparse model, point policy);
* ``embedDigest`` a digest of the sorted ids of the points the record needs;
* ``embedTotal`` how many points that is;
* ``embedDeliveryId`` the identity of the event being retried;
* ``embedStartedMs`` when the chain of attempts began;
* ``embedSeconds`` wall seconds of embedding spent by the attempts of this chain that were cut after
  making progress, and ``embedUncounted`` how many there were. They are the clock that ends a chain
  which keeps making progress, so they live on the node, not in a message or a process;
* ``embedDone`` how many points exist, for display only. Nothing reads it to decide.

A retry resumes only when it is a redelivery of the event that wrote the marker (the delivery id
matches), the bytes are the same revision, the node still names the vrid, and the digest was
written. A new event (a reindex, a connector update, an edit) has a new delivery id, so a marker
never makes it skip work. The marker is cleared when the record is indexed; one that outlives its
event is inert for that reason.
"""
from __future__ import annotations

import hashlib
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.services.parsing.wait_reason import clearing_fields

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

EMBED_VRID = "embedVrid"
EMBED_REV = "embedRev"
EMBED_KEY = "embedKey"
EMBED_DIGEST = "embedDigest"
EMBED_TOTAL = "embedTotal"
EMBED_DELIVERY_ID = "embedDeliveryId"
EMBED_STARTED_MS = "embedStartedMs"
EMBED_SECONDS = "embedSeconds"
EMBED_UNCOUNTED = "embedUncounted"
EMBED_DONE = "embedDone"

EMBED_FIELDS: tuple[str, ...] = (
    EMBED_VRID,
    EMBED_REV,
    EMBED_KEY,
    EMBED_DIGEST,
    EMBED_TOTAL,
    EMBED_DELIVERY_ID,
    EMBED_STARTED_MS,
    EMBED_SECONDS,
    EMBED_UNCOUNTED,
    EMBED_DONE,
)

#: Payload keys of a point written by an attempt that carries a marker (under ``metadata``).
POINT_REV = "contentRev"
POINT_KEY = "embedKey"
#: Which weights made a point: ``fp32`` or ``int8-w`` for a text point, ``image`` for an image point, ``stamp`` for a collection stamp.
POINT_PRECISION = "embedPrecision"

#: Payload key of the event payload where each consumer puts the identity of the delivery.
DELIVERY_ID_KEY = "_delivery_id"
#: Set by stale recovery on the event it republishes: the delivery id of the interrupted run.
RESUME_DELIVERY_ID_KEY = "_resume_delivery_id"
#: Set beside it from the verified envelope's event id; absent when the message had no envelope.
EVENT_ID_KEY = "_event_id"


def cleared_fields() -> dict[str, None]:
    """The write that ends a chain: every field of the marker set to null, and the parsing-capacity wait text with them.

    The wait text is only ever written while the run is in progress; the write that ends it takes it away, so a slow
    wait write cannot leave it on a finished record.
    """
    return {**dict.fromkeys(EMBED_FIELDS), **clearing_fields()}


#: Indexing statuses that end a chain of attempts: nothing will retry the event that wrote a marker.
_ENDS_A_CHAIN = frozenset({"COMPLETED", "EMPTY", "FAILED", "PASSWORD_PROTECTED", "FILE_TYPE_NOT_SUPPORTED"})


def chain_end_fields(indexing_status: str | None) -> dict[str, None]:
    """The marker clear that belongs in a write of ``indexing_status``; empty for a status a retry follows."""
    return cleared_fields() if indexing_status in _ENDS_A_CHAIN else {}


def marker_of(record: Mapping[str, Any] | None) -> dict[str, Any]:
    """The marker fields of a record node as read, or ``{}`` when it carries none."""
    if not record or not record.get(EMBED_VRID):
        return {}
    return {name: record.get(name) for name in EMBED_FIELDS}


def digest_of(point_ids: Iterable[str]) -> str:
    """Order-insensitive digest of a set of point ids."""
    h = hashlib.sha256()
    for point_id in sorted(set(point_ids)):
        h.update(point_id.encode())
        h.update(b"\n")
    return h.hexdigest()[:32]


def stamp_delivery_id(payload: dict[str, Any], stable_message_id: str, org_ctx: object | None = None) -> None:
    """Put the identity of this delivery in the event payload, before the handler reads it.

    ``stable_message_id`` is what the consumer already uses to follow one event across its own
    re-queues. A republish by stale recovery continues an interrupted run, so it names that run's
    delivery id in ``_resume_delivery_id`` and that wins.

    ``org_ctx`` is the message's verified context: when it came from an envelope it carries the producer's
    event id, which goes in ``_event_id`` beside the delivery id. A key the sender put there itself is never
    kept, so only a verified envelope can name an event id.
    """
    resumed = payload.get(RESUME_DELIVERY_ID_KEY)
    payload[DELIVERY_ID_KEY] = str(resumed) if resumed else str(stable_message_id)
    payload.pop(EVENT_ID_KEY, None)
    event_id = getattr(org_ctx, "event_id", None)
    if isinstance(event_id, str) and event_id:
        payload[EVENT_ID_KEY] = event_id


def may_resume(
    marker: Mapping[str, Any],
    *,
    delivery_id: str | None,
    rev: str,
    node_vrid: str | None,
    force_reindex: bool,
) -> bool:
    """Whether this attempt continues the run that wrote ``marker``.

    Every condition fails closed: a marker without a digest was written by an attempt that died
    before it knew which points the record needs, so nothing it left can be trusted.
    """
    return bool(
        marker
        and delivery_id
        and not force_reindex
        and marker.get(EMBED_DELIVERY_ID) == delivery_id
        and marker.get(EMBED_REV) == rev
        and marker.get(EMBED_VRID)
        and marker.get(EMBED_VRID) == node_vrid
        and marker.get(EMBED_DIGEST)
    )


@dataclass
class EmbedAttempt:
    """What the vector store needs to know about the attempt it runs inside."""

    delivery_id: str | None
    rev: str
    vrid: str
    #: The marker the node carried before this attempt began (``{}`` when none).
    prior: dict[str, Any] = field(default_factory=dict)
    #: The handler skipped the parse and loaded the stored blocks.
    resume: bool = False
    #: False for record kinds whose stored blocks are not the whole content (code, SQL tables).
    eligible: bool = True
    #: Set by the vector store while it writes: the payload fields every point of this run carries.
    stamp: dict[str, str] | None = None


_attempt: ContextVar[EmbedAttempt | None] = ContextVar("embed_attempt", default=None)


def current_attempt() -> EmbedAttempt | None:
    return _attempt.get()


def begin_attempt(attempt: EmbedAttempt) -> None:
    _attempt.set(attempt)


def end_attempt() -> None:
    # Set back rather than reset by token: an async generator closed from another context cannot reset.
    _attempt.set(None)
    _fresh_vrid.set(None)
    _fresh_token.set(None)


#: The virtual record id this attempt minted for a record that had none and no marker: nothing can hold points under it.
_fresh_vrid: ContextVar[str | None] = ContextVar("embed_fresh_vrid", default=None)


#: What the attempt holds for the membership resync after its write: the token it opened for ``_fresh_vrid`` and the refused mark it read
#: before opening (see ``app.services.vector_db.membership_seq``). Set beside the fresh vrid, so it can only name the vrid it was opened for.
_fresh_token: ContextVar[tuple[str, str] | None] = ContextVar("embed_fresh_token", default=None)


def mark_fresh_vrid(vrid: str | None, *, token: str | None = None, mark: str | None = None) -> None:
    """Say that ``vrid`` was minted by this attempt for a record's first index, so no point exists under it.

    The full replace of a record's points (delete by virtual record id, then write) starts with a delete that can
    only match points written earlier; a vrid minted just now has none, and the delete is a round trip (with the
    precision check in front of it) spent on nothing. Only a vrid the attempt itself minted may be named: a vrid
    read from the record, from the event, or from a marker may have points (an interrupted attempt, a duplicate)."""
    _fresh_vrid.set(vrid or None)
    _fresh_token.set((token, mark) if vrid and token and mark else None)


def is_first_index_vrid(
    *,
    minted_here: bool,
    stored_vrid: str | None,
    marker: Mapping[str, Any] | None,
    resumed: bool,
    store_only: bool,
    rebuild_shared: bool,
    twin_vrid: str | None,
    swap_old_vrid: str | None,
    prev_vrid: str | None,
    abandoned_vrid: str | None,
) -> bool:
    """Whether the vrid an attempt is about to index under is one no point can exist under: it minted the id itself
    (the event and the record named none), for a record that never named one, with no marker of an interrupted run, and
    nothing resumed, swapped, rebuilt, shared with a twin or left behind by a replaced copy. Every doubt answers False,
    which keeps the delete."""
    return bool(
        minted_here
        and not stored_vrid
        and not marker
        and not resumed
        and not store_only
        and not rebuild_shared
        and not twin_vrid
        and not swap_old_vrid
        and not prev_vrid
        and not abandoned_vrid
    )


def is_fresh_vrid(vrid: str | None) -> bool:
    return bool(vrid) and _fresh_vrid.get() == vrid


def fresh_vrid_token(vrid: str | None) -> tuple[str, str] | None:
    """``(token, refused mark)`` the attempt opened for ``vrid``, only while ``vrid`` is the fresh one; None otherwise."""
    return _fresh_token.get() if is_fresh_vrid(vrid) else None
