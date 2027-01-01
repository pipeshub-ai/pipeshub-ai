"""When a record event is skipped because its connector is off or gone.

``RecordEventHandler.process_event`` and the consumers' read-time filter both
decide with the functions here, so the rule cannot drift between them: the
handler applies them one step at a time while it processes an event, and
``read_time_outcome`` replays the same steps, in the same order, to tell
whether an event would end in nothing but that skip. Only those events are
settled at read time; anything the handler would do more with goes through
the normal path.
"""
from __future__ import annotations

import asyncio
import time
from collections import Counter
from contextvars import ContextVar
from enum import Enum
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import (
    RECONCILIATION_ENABLED_EXTENSIONS,
    RECONCILIATION_ENABLED_MIME_TYPES,
    CollectionNames,
    Connectors,
    EventTypes,
    OriginTypes,
    ProgressStatus,
)
from app.modules.indexing import replay_set
from app.modules.indexing.parse_now_marker import store_only_active
from app.services.graph_db.common.record_visibility import is_live_record
from app.services.graph_db.entity_index_queries import APP_STATUS_DELETING
from app.services.messaging.connector_off import ConnectorOffResult
from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
from app.utils.user_errors import CONNECTOR_OFF, INDEXING_STOPPED

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from logging import Logger

    from app.models.entities import Record
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.messaging.config import StreamMessage

_CONNECTOR_GATED_EVENTS = frozenset({
    EventTypes.NEW_RECORD.value,
    EventTypes.REINDEX_RECORD.value,
    EventTypes.UPDATE_RECORD.value,
})
# After a removed connector's skip the handler's finally block promotes the
# record's queued copies when it reads one of these, so such an event is not
# only a skip.
_STATUSES_THAT_RELEASE_COPIES = frozenset({
    ProgressStatus.COMPLETED.value,
    ProgressStatus.EMPTY.value,
    ProgressStatus.ENABLE_MULTIMODAL_MODELS.value,
})


class ConnectorState(Enum):
    ACTIVE = "active"
    OFF = "off"
    REMOVED = "removed"
    # Its app is marked DELETING. Not REMOVED: a delete can be put back (a graph delete that failed
    # before it removed anything), so its events are held, unless a put-back queues their record again.
    DELETING = "deleting"
    UNKNOWN = "unknown"


# How long an event held for a connector delete waits before it is delivered again.
HELD_FOR_DELETE_DELAY_S = 60.0


class RecordHeldForDelete(RequeueWithoutAttempt):
    """The record's connector is being deleted: handed back before anything is written or taken
    out of the vector store. Once the delete sticks the redelivery finds the record gone; after a
    revert it is indexed as it would have been. Only this message waits, and waiting is never charged."""

    counts_toward_backstop = False
    pauses_consumer = False


class RecordOnHold(RecordHeldForDelete):
    """The record's organisation or connector is on hold (``services/messaging/work_hold.py``): handed back the same way."""


# How long a same-bytes update whose skip could not finish waits before it is delivered again.
SAME_BYTES_SKIP_RETRY_DELAY_S = 30.0


# Names a give-up on a same-bytes update in the reason the consumer abandons it with.
SAME_BYTES_GIVE_UP_LABEL = "same-bytes update could not apply its membership sync"


class SameBytesSkipPending(RequeueWithoutAttempt):
    """An update of the bytes a record is already indexed from could not finish its cheap work (the membership
    sync, the stage re-dispatch, the stage-state read): handed back with the record left exactly as it is, still
    COMPLETED, and no paid re-index. The hand-backs count toward the delivery backstop, which ends them: a message
    handed back that many times is given up on with a reason naming the count, so a store that stays down is
    neither a silent loop nor a re-parse of an indexed record."""

    counts_toward_backstop = True
    pauses_consumer = False
    give_up_label = SAME_BYTES_GIVE_UP_LABEL
    # Logged once, at WARNING, by the code that raised it; not a fault for the handler to log again.
    expected_outcome = True


class ReadTimeOutcome(Enum):
    PASS = "pass"
    # The handler acknowledges without writing anything.
    SETTLE = "settle"
    # The handler writes AUTO_INDEX_OFF / CONNECTOR_OFF and acknowledges.
    SETTLE_CONNECTOR_OFF = "settle_connector_off"


def connector_state(instance: Mapping[str, Any] | None) -> ConnectorState:
    """State of a connector app document read with ``raise_on_error=True``."""
    if not instance:
        return ConnectorState.REMOVED
    if instance.get("status") == APP_STATUS_DELETING:
        return ConnectorState.DELETING
    return ConnectorState.ACTIVE if instance.get("isActive", False) else ConnectorState.OFF


def connector_gated_event(event_type: str, payload: Mapping[str, Any]) -> bool:
    """Whether the handler checks the record's connector before indexing this
    event. vectorDbOnly opts out: the vector-store rebuild deliberately
    re-embeds disabled connectors from blob."""
    return event_type in _CONNECTOR_GATED_EVENTS and not payload.get("vectorDbOnly")


def clears_embeddings_first(event_type: str, payload: Mapping[str, Any]) -> bool:
    """Whether an update or reindex is of a type that is not reconciled block by block: its re-parse
    replaces the whole record under a new vrid. The handler no longer takes the old points out first
    (they go with the old vrid once the record has moved); the read-time filter still leaves these
    events to the handler."""
    if payload.get("vectorDbOnly") or event_type not in (
        EventTypes.UPDATE_RECORD.value,
        EventTypes.REINDEX_RECORD.value,
    ):
        return False
    return not (
        payload.get("mimeType", "unknown") in RECONCILIATION_ENABLED_MIME_TYPES
        or payload.get("extension", "unknown") in RECONCILIATION_ENABLED_EXTENSIONS
    )


def enrichment_cut_short(record: Mapping[str, Any]) -> bool:
    return record.get("extractionStatus") == ProgressStatus.IN_PROGRESS.value


def resuming_enrichment(record: Mapping[str, Any]) -> bool:
    return (
        enrichment_cut_short(record)
        and record.get("indexingStatus") == ProgressStatus.COMPLETED.value
    )


INDEXED_REVISION_FIELD = "indexedRevisionId"

#: Connectors whose externalRevisionId changes whenever the content does, and that publish an update only when it moved.
#: Any other connector can send an update at an unchanged revision on purpose (comments, inlined images, a weak mtime),
#: so its updates always run and the same-bytes check after the download decides.
REVISION_TRACKS_CONTENT = frozenset({
    Connectors.GOOGLE_DRIVE.value, Connectors.GOOGLE_DRIVE_WORKSPACE.value, Connectors.ONEDRIVE.value,
    Connectors.SHAREPOINT_ONLINE.value, Connectors.DROPBOX.value, Connectors.DROPBOX_PERSONAL.value, Connectors.BOX.value,
    Connectors.S3.value, Connectors.MINIO.value, Connectors.CLOUDFLARE_R2.value, Connectors.GCS.value,
    Connectors.AZURE_BLOB.value,
})


#: What an event can ask for besides the content of its record. Such an event has its own rules for a record that is indexed.
_ASKS_FOR_MORE = ("vectorDbOnly", "stages", "parseNow", "refreshPaidOutputs", "firstUse")


def revision_indexed(payload: Mapping[str, Any], record: Mapping[str, Any]) -> bool:
    """The record's current revision is the one its indexed copy was built from, and the event asks for nothing more.

    Read from the graph, not the event: a connector writes the record before it publishes, so an older or repeated
    event finds the newer revision there, and the event of that revision runs whatever came first."""
    revision = record.get("externalRevisionId")
    return (
        record.get("connectorName") in REVISION_TRACKS_CONTENT
        and isinstance(revision, str) and bool(revision)
        and revision == record.get(INDEXED_REVISION_FIELD)
        and not any(payload.get(k) for k in _ASKS_FOR_MORE)
    )


def saved_since_indexed(payload: Mapping[str, Any], record: Mapping[str, Any]) -> bool:
    """The record names another revision than the one its indexed copy was built from: it was saved again while that copy
    was being made, and the run that made it has marked it COMPLETED since. The event is that save's, or one behind it, so
    it must run: the next sync finds the saved revision unchanged and sends nothing more.

    False for a record without the stamp (indexed before it existed, or a source that gives no revision): nothing says
    that its copy is an older one."""
    revision, indexed = record.get("externalRevisionId"), record.get(INDEXED_REVISION_FIELD)
    return (
        isinstance(revision, str) and bool(revision)
        and isinstance(indexed, str) and bool(indexed)
        and revision != indexed
        and not any(payload.get(k) for k in _ASKS_FOR_MORE)
    )


def already_indexed(event_type: str, payload: Mapping[str, Any], record: Mapping[str, Any]) -> bool:
    """The guard that stops a replayed newRecord from re-running the pipeline
    over an indexed corpus; an explicit forceReindex opts out of it, and so does
    a save made while an earlier revision was being indexed (``saved_since_indexed``).
    An update is skipped too when the revision it would index is already indexed
    (``revision_indexed``), before anything is downloaded."""
    if (
        payload.get("forceReindex")
        or enrichment_cut_short(record)
        or record.get("indexingStatus") != ProgressStatus.COMPLETED.value
    ):
        return False
    if event_type in (EventTypes.NEW_RECORD.value, EventTypes.REINDEX_RECORD.value):
        return not saved_since_indexed(payload, record)
    return event_type == EventTypes.UPDATE_RECORD.value and revision_indexed(payload, record)


def indexing_stopped(payload: Mapping[str, Any], record: Mapping[str, Any]) -> bool:
    """The event was queued before its record was stopped by hand, whatever kind of index event it is. A reindex asked
    for later never looks like this: every one sets the record NOT_STARTED before it publishes."""
    return (
        record.get("indexingStatus") == ProgressStatus.AUTO_INDEX_OFF.value
        and record.get("reason") == INDEXING_STOPPED
        and not payload.get("vectorDbOnly")
    )


def auto_indexing_turned_off(
    event_type: str, payload: Mapping[str, Any], record: Mapping[str, Any], *, held_for_manual: bool = False,
) -> bool:
    """A newRecord or updateRecord published while the record was queued, read after a save turned automatic
    indexing off for it (manual indexing, an indexing filter): running it indexes, and bills, what nobody asked for.

    A record parked while its connector was off (reason CONNECTOR_OFF) only when ``held_for_manual``: otherwise the
    turn-on re-queue and the stranded sweep send those as they stand, and with manual indexing on its release may not
    have reached it yet. Not a reindexRecord: it is published before its record is marked QUEUED. Nor an
    event that asks for the run itself: a forced reindex, a first use, a vector-store rebuild. An ``automatic`` forced
    reindex is one nobody asked for, sent only for records that were not switched off then, so it counts.
    """
    unasked = bool(payload.get("automatic")) or (
        event_type in (EventTypes.NEW_RECORD.value, EventTypes.UPDATE_RECORD.value)
        and not payload.get("forceReindex")
        and not payload.get("firstUse")
        and not payload.get("vectorDbOnly")
    )
    return (
        unasked
        and record.get("indexingStatus") == ProgressStatus.AUTO_INDEX_OFF.value
        and (record.get("reason") != CONNECTOR_OFF or held_for_manual)
    )


_REPLAYABLE_EVENTS = frozenset({
    EventTypes.NEW_RECORD.value,
    EventTypes.UPDATE_RECORD.value,
    EventTypes.REINDEX_RECORD.value,
})


def replay_candidate(event_type: str, payload: Mapping[str, Any], record: Mapping[str, Any]) -> bool:
    """Whether the replay set is worth asking about: the record is indexed, enrichment was not cut short,
    the event is not a vector-store rebuild, and it carries an envelope event id, the identity the set knows."""
    return (
        replay_set.enabled()
        and event_type in _REPLAYABLE_EVENTS
        and not payload.get("vectorDbOnly")
        and not enrichment_cut_short(record)
        and record.get("indexingStatus") == ProgressStatus.COMPLETED.value
        and bool(payload.get(replay_set.EVENT_ID_KEY))
    )


def replayed_delivery(
    event_type: str,
    payload: Mapping[str, Any],
    record: Mapping[str, Any],
    entries: Mapping[str, replay_set.StoredDelivery] | None,
) -> bool:
    """An exact replay of an event that completed this record, which needs no work.

    ``entries`` is what the replay set holds for the record (``replay_set.read_entries``). The replay is
    exact when the set holds the event's envelope event id, the delivery id the replay carries (if any) is
    the stored one, and the stored flags cover the replay's: a forced replay needs a forced completion, and
    a replay naming ``stages`` needs the same stage set. A delivery id alone never makes a replay: after a
    broker offset reset it can repeat for a different event. The record must also still show a remembered
    completion that the event does not postdate (``replay_set.not_older_than_the_record``): an older event
    that ran again since may have indexed older bytes. An optimisation only (the set may be empty, evicted
    or unreachable).
    """
    if not entries or not replay_candidate(event_type, payload, record):
        return False
    event_id = str(payload.get(replay_set.EVENT_ID_KEY))
    stored = entries.get(event_id)
    if stored is None:
        return False
    delivery_id = payload.get(replay_set.DELIVERY_ID_KEY)
    if delivery_id and stored.delivery_id != str(delivery_id):
        return False
    return replay_set.covers(stored.flags, replay_set.flags_of(payload)) and replay_set.not_older_than_the_record(
        event_id, entries, record.get("lastIndexTimestamp")
    )


def gating_connector_id(record: Mapping[str, Any]) -> str | None:
    """The connector whose state decides whether this record is indexed."""
    connector_id = record.get("connectorId")
    if connector_id and record.get("origin") == OriginTypes.CONNECTOR.value:
        return str(connector_id)
    return None


_NON_NULL_STATUS_FIELDS = frozenset({"indexingStatus", "extractionStatus", "parsingStatus"})


def connector_off_updates(record: Mapping[str, Any]) -> dict[str, Any]:
    """The fields the handler writes on a record whose connector is off."""
    updates: dict[str, Any] = {
        "indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value,
        "extractionStatus": record.get("extractionStatus") or ProgressStatus.NOT_STARTED.value,
        "processingStartedAt": None,
        "reason": CONNECTOR_OFF,
    }
    if record.get("parsingStatus") == ProgressStatus.IN_PROGRESS.value:
        updates["parsingStatus"] = ProgressStatus.AUTO_INDEX_OFF.value
    return updates


def _parked_while_off(record: Mapping[str, Any]) -> bool:
    return record.get("indexingStatus") == ProgressStatus.AUTO_INDEX_OFF.value and record.get("reason") == CONNECTOR_OFF


def read_time_outcome(
    event_type: str,
    payload: Mapping[str, Any],
    record: Mapping[str, Any] | None,
    state_of: Callable[[str], ConnectorState],
) -> ReadTimeOutcome:
    """What the handler would do with an event of a connector known to be off
    or gone, given the record as it stands; PASS unless that is only the skip.

    The steps are the handler's own, in its order. An IN_PROGRESS record is
    left to the normal path: a delivery elsewhere may hold its lease, and only
    the handler takes that lease before writing. So is one whose status
    another event of the same record may still depend on (see below).

    An exact replay of a delivery that completed the record (``replayed_delivery``) is the handler's: the
    record is COMPLETED, a status that releases queued copies, so it is passed below like any such event.
    """
    if not connector_gated_event(event_type, payload):
        return ReadTimeOutcome.PASS
    if payload.get("parseNow") is True:      # the handler also writes the outcome a parse-now reader waits for
        return ReadTimeOutcome.PASS
    if record is None:
        # The handler acknowledges a missing record either way; settling it
        # here is kept to removed connectors, whose records are deleted with
        # them, so a record read that silently misses cannot drop live work.
        connector_id = payload.get("connectorId")
        removed = bool(connector_id) and state_of(str(connector_id)) is ConnectorState.REMOVED
        return ReadTimeOutcome.SETTLE if removed else ReadTimeOutcome.PASS
    if not is_live_record(record):
        return ReadTimeOutcome.SETTLE
    connector_id = gating_connector_id(record)
    state = None if connector_id is None else state_of(connector_id)
    if state is ConnectorState.DELETING:
        # The delete's request turns the connector off, which parks its queued records. Held, their events would come
        # back every HELD_FOR_DELETE_DELAY_S until the delete ends, and the waiting ones fill the lane for every other
        # connector on it. A delete that is put back queues parked records again, as turning the connector on does.
        return ReadTimeOutcome.SETTLE if _parked_while_off(record) else ReadTimeOutcome.PASS
    if clears_embeddings_first(event_type, payload) or already_indexed(event_type, payload, record):
        return ReadTimeOutcome.PASS
    if indexing_stopped(payload, record):     # the handler keeps its reason; CONNECTOR_OFF would have it indexed at the turn-on
        return ReadTimeOutcome.PASS
    if state not in (ConnectorState.OFF, ConnectorState.REMOVED) or resuming_enrichment(record):
        return ReadTimeOutcome.PASS
    status = record.get("indexingStatus")
    if state is ConnectorState.REMOVED:
        return (
            ReadTimeOutcome.PASS
            if status in _STATUSES_THAT_RELEASE_COPIES
            else ReadTimeOutcome.SETTLE
        )
    # An event of the same record still buffered here, or behind this one,
    # may need the status as it is: a COMPLETED record's newRecord releases
    # its queued copies. Overwriting it first would lose that, so only a status
    # no other path keys on is overwritten here.
    if (
        not isinstance(status, str)
        or status == ProgressStatus.IN_PROGRESS.value
        or status in _STATUSES_THAT_RELEASE_COPIES
    ):
        return ReadTimeOutcome.PASS
    return ReadTimeOutcome.SETTLE_CONNECTOR_OFF


class GraphConnectorOffFilter:
    """``ConnectorOffFilter`` backed by ``IGraphDBProvider``.

    Only "this connector is on" is remembered, for ``refresh_seconds``: it is
    what lets a batch of live connectors' events through with no graph call.
    Off or removed is read afresh for every batch that has such events, so
    turning a connector back on takes effect at once. Per batch with candidates
    that is one connector read, one record read, and for the turned-off ones
    one conditional write and one more connector read to confirm they are
    still off.

    A failed or slow read settles nothing and pauses the filter for
    ``refresh_seconds`` (at least ``_MIN_PAUSE_SECONDS``), so an unreachable
    graph costs the read loop one timeout per pause rather than one per batch.
    """

    _MIN_PAUSE_SECONDS = 30.0

    def __init__(
        self,
        graph_provider: IGraphDBProvider,
        logger: Logger,
        refresh_seconds: float,
        *,
        read_timeout_seconds: float = 3.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._graph = graph_provider
        self._logger = logger
        self._refresh_seconds = refresh_seconds
        self._read_timeout_seconds = read_timeout_seconds
        self._clock = clock
        self._active_until: dict[str, float] = {}
        self._paused_until = 0.0

    def _known_active(self, connector_id: str) -> bool:
        until = self._active_until.get(connector_id)
        return until is not None and until > self._clock()

    def _pause(self, what: str, error: Exception) -> None:
        pause = max(self._refresh_seconds, self._MIN_PAUSE_SECONDS)
        self._paused_until = self._clock() + pause
        self._logger.warning(
            "Could not %s; queued events of turned-off connectors go through the "
            "normal path for the next %.0fs: %r", what, pause, error,
        )

    async def _read_states(self, connector_ids: set[str]) -> dict[str, ConnectorState]:
        docs = await asyncio.wait_for(
            self._graph.get_nodes_by_field_in(
                CollectionNames.APPS.value,
                "id",
                sorted(connector_ids),
                return_fields=["id", "isActive", "status"],
                raise_on_error=True,
            ),
            timeout=self._read_timeout_seconds,
        )
        found = {str(doc["id"]): doc for doc in docs or [] if doc and doc.get("id")}
        states = {c: connector_state(found.get(c)) for c in connector_ids}
        now = self._clock()
        for connector_id, state in states.items():
            if state is ConnectorState.ACTIVE:
                self._active_until[connector_id] = now + self._refresh_seconds
            else:
                self._active_until.pop(connector_id, None)
        return states

    async def settle(self, messages: Sequence[StreamMessage]) -> ConnectorOffResult:
        if self._paused_until > self._clock():
            return ConnectorOffResult()
        candidates: list[int] = []
        for i, message in enumerate(messages):
            payload = message.payload or {}
            connector_id = payload.get("connectorId")
            if (
                connector_gated_event(message.eventType, payload)
                and payload.get("recordId")
                and connector_id
                and not self._known_active(str(connector_id))
            ):
                candidates.append(i)
        if not candidates:
            return ConnectorOffResult()

        try:
            states = await self._read_states(
                {str(messages[i].payload["connectorId"]) for i in candidates}
            )
        except Exception as e:
            self._pause("read the state of the queued events' connectors", e)
            return ConnectorOffResult()
        candidates = [
            i for i in candidates
            if states[str(messages[i].payload["connectorId"])]
            in (ConnectorState.OFF, ConnectorState.REMOVED, ConnectorState.DELETING)
        ]
        if not candidates:
            return ConnectorOffResult()

        record_ids = sorted({str(messages[i].payload["recordId"]) for i in candidates})
        try:
            docs = await asyncio.wait_for(
                self._graph.get_nodes_by_field_in(
                    CollectionNames.RECORDS.value, "id", record_ids, raise_on_error=True
                ),
                timeout=self._read_timeout_seconds,
            )
            records: dict[str, Mapping[str, Any]] = {}
            for doc in docs or []:
                key = (doc.get("_key") or doc.get("id")) if doc else None
                if key:
                    records[str(key)] = doc
            # A record the handler would judge by another connector than its
            # event names (one moved between connectors) is judged by that one.
            others = {
                c for c in (gating_connector_id(r) for r in records.values())
                if c and c not in states
            }
            if others:
                states.update(await self._read_states(others))
        except Exception as e:
            self._pause("read the records of turned-off connectors", e)
            return ConnectorOffResult()

        def state_of(connector_id: str) -> ConnectorState:
            return states.get(connector_id, ConnectorState.UNKNOWN)

        outcomes: dict[int, ReadTimeOutcome] = {}
        for i in candidates:
            message = messages[i]
            outcome = read_time_outcome(
                message.eventType,
                message.payload,
                records.get(str(message.payload["recordId"])),
                state_of,
            )
            if outcome is not ReadTimeOutcome.PASS:
                outcomes[i] = outcome

        # Every event of a record goes to the handler if any one of them does:
        # the handler runs them in order, and settling one first would change
        # what the other finds.
        handled = {
            str(message.payload.get("recordId"))
            for i, message in enumerate(messages)
            if i not in outcomes and message.payload.get("recordId")
        }
        outcomes = {
            i: o for i, o in outcomes.items()
            if str(messages[i].payload["recordId"]) not in handled
        }

        swapped = await self._mark_connector_off(
            {
                str(messages[i].payload["recordId"])
                for i, o in outcomes.items()
                if o is ReadTimeOutcome.SETTLE_CONNECTOR_OFF
            },
            records,
        )
        swapped = await self._still_off_after_write(swapped, records)
        outcomes = {
            i: o for i, o in outcomes.items()
            if o is not ReadTimeOutcome.SETTLE_CONNECTOR_OFF
            or str(messages[i].payload["recordId"]) in swapped
        }

        by_connector: Counter[tuple[str, str]] = Counter()
        for i in outcomes:
            connector_id = str(messages[i].payload["connectorId"])
            by_connector[(connector_id, state_of(connector_id).value)] += 1
        return ConnectorOffResult(settled=frozenset(outcomes), by_connector=by_connector)

    async def _mark_connector_off(
        self, record_ids: set[str], records: Mapping[str, Mapping[str, Any]]
    ) -> set[str]:
        """Write the handler's connector-off fields on the records that still
        hold the status the batch read saw, in one conditional statement.

        The filter does not hold the record's lease, so a record another
        delivery has moved on since (IN_PROGRESS, COMPLETED), or that was moved
        to another connector, is left exactly as that write left it. Returns the
        ids written; any other id goes through the normal path.
        """
        if not record_ids:
            return set()
        rows = [
            (
                record_id,
                connector_off_updates(records[record_id]),
                # the connector the batch judged, too: a record moved to another connector is that one's to settle
                {field: records[record_id].get(field) for field in ("indexingStatus", "connectorId", "origin")},
            )
            for record_id in sorted(record_ids)
        ]
        try:
            written = await asyncio.wait_for(
                self._graph.update_nodes_fields_if_match(
                    CollectionNames.RECORDS.value, rows
                ),
                timeout=self._read_timeout_seconds,
            )
        except Exception as e:
            self._pause("mark the records of turned-off connectors as not indexed", e)
            return set()
        return set(written) & record_ids

    async def _still_off_after_write(
        self, written: set[str], records: Mapping[str, Mapping[str, Any]]
    ) -> set[str]:
        """The written records whose connector is still off once written.

        A connector turned back on between the state read and the write would
        otherwise have its event settled as not indexed, after the turn-on's
        re-queue of such records may already have run. So its state is read
        again after the write: the records of one that is now on (or can no
        longer be read) get their fields back, conditionally on still holding
        what was just written, and their events take the normal path, where
        the handler checks the connector itself.
        """
        if not written:
            return written
        connectors = {
            c for c in (gating_connector_id(records[r]) for r in written) if c
        }
        try:
            states = await self._read_states(connectors)
        except Exception as e:
            self._pause("re-read the connectors of the records just marked not indexed", e)
            states = {}
        reopened = {
            r for r in written
            if states.get(gating_connector_id(records[r]) or "")
            not in (ConnectorState.OFF, ConnectorState.REMOVED)
        }
        if reopened:
            rows = []
            for record_id in sorted(reopened):
                record = records[record_id]
                written_fields = connector_off_updates(record)
                rows.append((
                    record_id,
                    # A legacy record may lack a status; None is not a status, so that key is left as written.
                    {
                        field: record.get(field) for field in written_fields
                        if record.get(field) is not None or field not in _NON_NULL_STATUS_FIELDS
                    },
                    {"indexingStatus": written_fields["indexingStatus"], "reason": written_fields["reason"]},
                ))
            try:
                await asyncio.wait_for(
                    self._graph.update_nodes_fields_if_match(
                        CollectionNames.RECORDS.value, rows
                    ),
                    timeout=self._read_timeout_seconds,
                )
            except Exception as e:
                # The events still take the normal path; the handler writes
                # whatever status the connector's state calls for.
                self._logger.warning(
                    "Could not restore %d record(s) whose connector was turned "
                    "back on; the handler will set their status: %r",
                    len(reopened), e,
                )
        return written - reopened


# The revision a run indexes, read with the record before anything is downloaded, for the write that marks it indexed.
# Never read after the download: the stamp must not name bytes newer than the ones indexed.
_run_revision: ContextVar[tuple[str, str | None, object] | None] = ContextVar("indexed_revision_run", default=None)


# The checksum of the bytes a run indexes, for the write that ends it. Filled in by the duplicate check, so it is a holder: what a
# task the run started puts in it is seen by the run.
_run_checksum: ContextVar[dict[str, str | None] | None] = ContextVar("indexed_checksum_run", default=None)


def begin_run_revision(record: Mapping[str, Any]) -> None:
    record_id = record.get("_key") or record.get("id")
    _run_revision.set((str(record_id), record.get("externalRevisionId"), record.get("createdAtTimestamp")) if record_id else None)
    _run_checksum.set({})


def note_run_checksum(record_id: str | None, md5_checksum: str | None) -> None:
    """The checksum the run's own bytes have (None: they hold nothing to compare)."""
    holder = _run_checksum.get()
    if holder is not None and record_id:
        holder[record_id] = md5_checksum


def run_checksum(record_id: str) -> str | None:
    """The checksum a copy written by this run names: only what the run took of its own bytes. The record's may be of other bytes: a sync
    saves the one of newer content at any time. Without one the copy names none, and is not shared."""
    return (_run_checksum.get() or {}).get(record_id)


def failed_checksum(record_id: str, read_md5: str | None) -> str | None:
    """The checksum of the content a failed run speaks for: of the bytes it hashed, else ``read_md5`` (a run can fail before it has any)."""
    return (_run_checksum.get() or {}).get(record_id, read_md5)


def stamp_run_checksum(record: Record) -> None:
    """For the write of the stored copy: it names the checksum of the bytes this run indexed (``run_checksum``).

    The record is read from the graph after the hashing, so a save made in between leaves newer content's checksum on it."""
    record.md5_hash = run_checksum(record.id)


def indexed_checksum_fields(record_id: str) -> dict[str, str | None]:
    """The field the write that ends a run stores beside COMPLETED or EMPTY, when this run hashed its bytes; nothing otherwise.

    A save made while the run worked stores the checksum of newer content. Left beside this run's result it would say that
    the result is of that content, and the copies waiting for that content would be given it. The save's own event indexes
    the newer content and stores its checksum again."""
    holder = _run_checksum.get()
    if holder is None or record_id not in holder or store_only_active():
        return {}
    return {"md5Checksum": holder[record_id]}


def run_revision(record_id: str) -> tuple[bool, str | None]:
    """Whether this run noted the revision of ``record_id`` when it began, and the one it noted."""
    run = _run_revision.get()
    if run is None or run[0] != record_id:
        return False, None
    return True, run[1] if isinstance(run[1], str) and run[1] else None


def run_life(record_id: str) -> int | None:
    """When the record this run read was created; None outside a run. A record deleted and written again under the same
    id is another record, even with the same text."""
    run = _run_revision.get()
    return run[2] if run is not None and run[0] == record_id else None


def indexed_revision_fields(record_id: str) -> dict[str, Any]:
    """The field the COMPLETED write stores, when this run read its record's revision; nothing otherwise."""
    run = _run_revision.get()
    if run is None or run[0] != record_id:
        return {}
    return {INDEXED_REVISION_FIELD: run[1] if isinstance(run[1], str) and run[1] else None}
