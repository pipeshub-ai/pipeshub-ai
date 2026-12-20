"""Reading a source's time for the content version a record holds, without ever failing the item.

A connector that reads version times implements, beside its sync:

- ``read_version_time(record_doc) -> VersionRead``: the read for one stored record (its records-collection
  document), made through ``read_version_time`` below so it never raises;
- ``version_time_budget_key() -> str``: the source credential the reads spend (an app registration, a service
  account, a token's owner), so instances that share one credential share one hourly budget.

Records the connector writes without a read (a full listing) are written pending, and the runner
(``app.connectors.core.sync.version_time_runner``) reads them after each sync. A record someone opened or that a
chat put in front of the model is read first (``note_version_time_demand``).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.models.source_dates import (
    SOURCE_VERSION_PENDING_FIELD,
    SOURCE_VERSION_REVISION_FIELD,
    SOURCE_VERSION_TIME_FIELD,
    VersionTimeState,
    version_time,
    version_time_state,
)
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping

    from app.models.entities import Record

logger = logging.getLogger(__name__)

# The ids of owed records someone asked for since the last run, per connector: ids only, capped, and dropped when unused.
DEMAND_KEY = "version_time:hot:{connector_id}"
DEMAND_CAP = 10_000
DEMAND_TTL_S = 7 * 24 * 3600
# The longest a demand note holds the request it sits beside (the record details, a chat answer): a Redis that does not answer
# loses the note, never the request.
DEMAND_NOTE_TIMEOUT_S = 1.0

_REFUSED = frozenset({401, 403, 404, 410})
_THROTTLED = frozenset({429, 503})


@dataclass(frozen=True)
class VersionRead:
    """The outcome of one read. ``throttled``: the source asked to slow down, so reads on its credential stop for the hour."""

    state: VersionTimeState
    at_ms: int | None = None
    throttled: bool = False


def _status_of(error: BaseException) -> int | None:
    for holder in (error, getattr(error, "response", None), getattr(error, "resp", None)):
        for name in ("status_code", "status", "code"):
            value = getattr(holder, name, None)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
    return None


# A read that takes longer than this is abandoned as pending: one slow item never holds the runner.
READ_TIMEOUT_S = 30.0


def _status_or_none(error: BaseException) -> int | None:
    try:
        return _status_of(error)
    except Exception:  # an error's own accessor may raise; the read is then owed, never the caller's failure
        return None


async def read_version_time(
    call: Callable[[], Awaitable[object]],
    *,
    throttled: Callable[[BaseException], bool] | None = None,
    timeout_s: float | None = None,
) -> VersionRead:
    """Run ``call`` (which returns the source's time in epoch ms, or None when the source keeps none for the item)
    and map what happens to one of three outcomes. Never raises, except a cancel.

    A refusal (401/403/404/410) is none: the source will not give one. A throttle (429/503, or ``throttled(error)``
    for a source that signals it otherwise) and every other failure (timeout, 5xx, transport, parse) is pending: read
    again later, and so is a call that takes longer than ``timeout_s`` (default ``READ_TIMEOUT_S``). A value that is no
    plausible time in epoch ms (``version_time``: one that reads as seconds included) is pending too.
    """
    try:
        value = await asyncio.wait_for(call(), timeout_s if timeout_s is not None else READ_TIMEOUT_S)
    except asyncio.CancelledError:
        raise
    except Exception as error:  # every failure of an optional field is a read owed, never the item's failure
        status = _status_or_none(error)
        try:
            slow_down = status in _THROTTLED or bool(throttled and throttled(error))
        except Exception:
            slow_down = False
        if slow_down:
            outcome = VersionRead(VersionTimeState.PENDING, None, throttled=True)
        elif status in _REFUSED:
            outcome = VersionRead(VersionTimeState.NONE)
        else:
            outcome = VersionRead(VersionTimeState.PENDING)
        log_event(
            logger, "version_time.read_failed", level=logging.DEBUG,
            error_class=type(error).__name__, status=status, outcome=outcome.state.value,
        )
        return outcome
    if value is None:
        return VersionRead(VersionTimeState.NONE)
    at = version_time(value)
    return VersionRead(VersionTimeState.TIME, at) if at is not None else VersionRead(VersionTimeState.PENDING)


def _pending_order(record: Record, stored: Record | None) -> int:
    """A marker's value orders the runner's reads, most recently changed first."""
    for value in (record.source_updated_at, getattr(stored, "source_updated_at", None), record.created_at):
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return 1


def mark_version_time_pending(record: Record) -> None:
    """For a connector: this record is written without a read (a full listing, a failed read), and one is owed."""
    record.source_version_at = None
    record.source_version_revision = None
    record.source_version_pending_at = _pending_order(record, None)


def rebind_version_time(record: Record, stored: Record | None, *, unchanged: bool) -> None:
    """For a connector whose revision id also moves on metadata (an eTag): give ``record`` the stored pair under its new
    revision, only when the content check positively shows the content unchanged (a hash present on both sides and equal).
    Anything short of that (``False`` or unknown) leaves the record to owe a read."""
    if unchanged is not True or stored is None or not record.external_revision_id:
        return
    if stored.version_time_state() not in (VersionTimeState.TIME, VersionTimeState.NONE):
        return
    record.source_version_at = stored.source_version_at
    record.source_version_revision = record.external_revision_id
    record.source_version_pending_at = None


def _stored_view(stored: Record | Mapping[str, Any] | None) -> Record | None:
    """``stored`` as the fields the carry reads: a record, or a records-collection document (a row stored under the
    record's id), or None. Anything else reads as nothing stored."""
    if stored is None or hasattr(stored, "source_version_at"):
        return stored  # type: ignore[return-value]
    if isinstance(stored, dict):
        from types import SimpleNamespace

        return SimpleNamespace(  # type: ignore[return-value]
            external_revision_id=stored.get("externalRevisionId"),
            source_version_at=stored.get(SOURCE_VERSION_TIME_FIELD),
            source_version_revision=stored.get(SOURCE_VERSION_REVISION_FIELD),
            source_version_pending_at=stored.get(SOURCE_VERSION_PENDING_FIELD),
            source_updated_at=stored.get("sourceLastModifiedTimestamp"),
        )
    return None


def carry_version_time(record: Record, stored: Record | Mapping[str, Any] | None) -> None:
    """The version-time fields of a record about to be written over ``stored`` (None for a new record).

    A pair the connector read for this revision is stored and the marker cleared. Without one, the stored pair and
    marker stay only for the same non-empty revision; on another revision, or an empty one, the time is dropped and a
    read is owed. A record whose connector never read a version time (no pair or marker here or stored) is left alone,
    so its write carries none of the keys.
    """
    view = _stored_view(stored)
    rev = record.external_revision_id
    # A pair whose time is no plausible epoch ms (seconds, garbage) is no read: the record owes one instead.
    fresh = bool(rev) and record.source_version_revision == rev and (
        record.source_version_at is None or version_time(record.source_version_at) is not None
    )
    stored_part = view is not None and any(
        getattr(view, name, None) is not None
        for name in ("source_version_at", "source_version_revision", "source_version_pending_at")
    )
    own_part = record.source_version_at is not None or record.source_version_revision is not None
    if not (fresh or own_part or record.source_version_pending_at is not None or stored_part):
        return
    record.mark_version_time_written()
    if fresh:
        record.source_version_pending_at = None
        return
    same_rev = view is not None and bool(rev) and rev == getattr(view, "external_revision_id", None)
    settled = same_rev and view.source_version_revision == rev and view.source_version_pending_at is None and (
        view.source_version_at is None or version_time(view.source_version_at) is not None
    )
    if settled:
        # A settled pair for this very revision is the content's own, whatever the writer says (a full listing marks every
        # record it writes without a read): it stays, and nothing is owed.
        record.source_version_at = view.source_version_at
        record.source_version_revision = rev
        record.source_version_pending_at = None
    elif record.source_version_pending_at is None and same_rev:
        record.source_version_at = view.source_version_at
        record.source_version_revision = view.source_version_revision
        record.source_version_pending_at = view.source_version_pending_at
    else:
        record.source_version_at = None
        record.source_version_revision = None
    if not rev:
        # No revision a read could be bound to: nothing is owed until the record has one (an empty revision never matches).
        record.source_version_pending_at = None
    elif record.version_time_state() is VersionTimeState.PENDING and record.source_version_pending_at is None:
        # A pair the record cannot use (another revision, an older writer's) owes a read: the runner finds it by its marker.
        record.source_version_pending_at = _pending_order(record, view)


def _redis() -> tuple[Any, str]:
    """The shared Redis client and the deployment's key namespace (``REDIS_KEY_NAMESPACE``), which callers prepend."""
    from app.services.redis.connection_provider_factory import get_redis_provider

    provider = get_redis_provider()
    return provider.get_client(), provider.key_namespace or ""


# The notes' own client (no retry, short socket limits), one per event loop, and what remembers a Redis that stopped answering,
# so the notes after a failed one are skipped at once instead of each waiting out its limit.
_note_clients: dict[Any, Any] = {}
_note_outage: list[Any] = []


def _note_redis() -> tuple[Any, str]:
    from app.services.redis.advisory import ADVISORY_OPTIONS
    from app.services.redis.connection_provider_factory import get_redis_provider
    from app.utils.loop_local import LoopLocal

    provider = get_redis_provider()
    clients = _note_clients.get(provider)
    if clients is None:
        clients = _note_clients[provider] = LoopLocal(lambda: provider.create_client(ADVISORY_OPTIONS))
    return clients.get(), provider.key_namespace or ""


def _outage() -> Any:  # noqa: ANN401
    if not _note_outage:
        from app.services.redis.advisory import Outage

        _note_outage.append(Outage(logger, "Version-time demand notes"))
    return _note_outage[0]


# Adds ids to a lane, up to the cap, and sets its expiry, in one step: a lane is never left without its TTL. ARGV: TTL, cap, ids.
_ADD_TO_LANE = """
local room = tonumber(ARGV[2]) - redis.call('SCARD', KEYS[1])
local added = 0
local i = 3
while i <= #ARGV and room > 0 do
  local n = redis.call('SADD', KEYS[1], ARGV[i])
  added = added + n
  room = room - n
  i = i + 1
end
redis.call('EXPIRE', KEYS[1], ARGV[1])
return added
"""


async def add_to_lane(client: Any, lane: str, keys: Iterable[str]) -> None:  # noqa: ANN401
    ids = list(keys)
    if ids:
        await client.register_script(_ADD_TO_LANE)(keys=[lane], args=[DEMAND_TTL_S, DEMAND_CAP, *ids])


def demand_key(connector_id: str, namespace: str = "") -> str:
    key = DEMAND_KEY.format(connector_id=connector_id)
    return f"{namespace}:{key}" if namespace else key


async def note_version_time_demand(docs: Iterable[Mapping[str, Any]], *, redis: Any = None, namespace: str = "") -> None:  # noqa: ANN401
    """Put the owed records among ``docs`` (records-collection documents) first in line for their connector's next run.
    Only records with a marker are noted, so a connector that reads no version times costs nothing. Never raises, and waits at most
    DEMAND_NOTE_TIMEOUT_S (on its own client, which skips Redis for a while after it failed to answer).

    Fed only from records the caller has already admitted for its reader (the record route after its access check, the
    chat header after retrieval's): the lane holds record ids, no user, and its only effect is the order of the next
    run's reads, which the runner still checks against the stored record (connector, marker, trash)."""
    owed: dict[str, list[str]] = {}
    for doc in docs:
        key, connector_id = doc.get("_key") or doc.get("id"), doc.get("connectorId")
        if (
            isinstance(key, str) and isinstance(connector_id, str) and key and connector_id
            and doc.get(SOURCE_VERSION_PENDING_FIELD) is not None
            and version_time_state(doc) is VersionTimeState.PENDING
        ):
            owed.setdefault(connector_id, []).append(key)
    if not owed:
        return
    from app.services.redis.advisory import RedisAdvisoryDown

    outage = _outage() if redis is None else None

    async def note(client: Any, namespace: str) -> None:  # noqa: ANN401
        for connector_id, keys in owed.items():
            await add_to_lane(client, demand_key(connector_id, namespace), keys)

    try:
        if outage is not None:
            outage.check()
        client, namespace = (redis, namespace) if redis is not None else _note_redis()
        await asyncio.wait_for(note(client, namespace), DEMAND_NOTE_TIMEOUT_S)
    except RedisAdvisoryDown:
        return
    except Exception as error:
        if outage is not None:
            outage.failed(error)
        log_event(logger, "version_time.demand_not_noted", level=logging.DEBUG, error_class=type(error).__name__)
        return
    if outage is not None:
        outage.ok()


async def drop_version_time_demand(connector_ids: Iterable[str], *, redis: Any = None, namespace: str = "") -> bool:  # noqa: ANN401
    """Remove the demand lanes of ``connector_ids`` (a deleted connector's, or every connector of an org being erased).
    Returns whether the delete was confirmed; never raises (a lane left behind expires with its TTL)."""
    ids = [c for c in connector_ids if isinstance(c, str) and c]
    if not ids:
        return True
    try:
        client, namespace = (redis, namespace) if redis is not None else _redis()
        await client.delete(*[demand_key(c, namespace) for c in ids])
        return True
    except Exception as error:
        log_event(logger, "version_time.demand_not_dropped", level=logging.DEBUG, error_class=type(error).__name__)
        return False
