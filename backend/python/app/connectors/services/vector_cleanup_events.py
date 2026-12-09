"""Build the vector-cleanup events published when a connector or KB is deleted.

Two events, chosen by whether the connector's points carry membership arrays:

``deleteConnectorEmbeddings`` — ``{orgId, connectorId, connectorName, recordGroupIds}``
    The normal path. The points are found by their own ``connectorIds`` array,
    so no record ids travel at all. ``recordGroupIds`` are the connector's own
    groups, which the graph delete removed: a point shared with a live
    connector survives, and without them it keeps pointing at groups that no
    longer exist. Bounded by group count, not record count.

``bulkDeleteRecords`` — ``{orgId, connectorId, connectorName, virtualRecordIds, ...}``
    Fallback for a connector whose points predate the membership arrays. Those
    points carry no membership, so a membership filter would never match them
    and they would be orphaned; the explicit id list is the only way to reach
    them.

    Used when the backfill has not finished **or** when it gave up: on
    exhaustion it sets ``vectorMembershipBackfilled`` **and**
    ``vectorMembershipBackfillExhausted`` together, so the completion flag
    alone cannot distinguish a healthy connector from one whose points it never
    managed to tag.

``deleteConnectorEntities`` — ``{orgId, connectorId, connectorName, recordGroupIds}``
    Always published, last (``build_connector_cleanup_events``): the
    connector's footprint in the entities collection. A connector or KB can
    have entity points with no indexed record (a synced record group), when
    neither event above is sent. ``recordGroupIds`` is null when the graph
    did not say or the connector has more groups than fit in one event,
    which lets the store recover them from its own points.

Consumers route on ``eventType``, never on which keys a payload happens to
carry. That matters during a rolling upgrade: an old consumer meets an event
type it does not know, fails the message and dead-letters it, which is visible
and replayable. Discriminating on a missing key instead would have it read the
new shape as an empty id list and *ack* it, silently leaving a deleted
connector's embeddings in place.

Deploy the indexing service before the connector service for that reason.

The fallback list is chunked because it is unbounded: one uuid4 costs 39 bytes
of JSON and Kafka's default request cap is 1 MiB, so a large connector used to
exceed it, fail the publish, and silently leave every embedding behind.
"""
from collections.abc import Awaitable, Callable, Sequence
from logging import Logger
from typing import Any

from app.config.constants.arangodb import EventTypes
from app.services.graph_db.vector_membership_queries import (
    can_use_membership_cleanup as _can_use_membership_cleanup,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms

# ~195 KB of ids per message, well inside the 1 MiB default request cap with
# room for the envelope.
MAX_VIRTUAL_RECORD_IDS_PER_EVENT = 5000
# Record groups named in one connector event, for the same cap. A connector
# with more (Salesforce makes one per Case and Deal) names none; see
# _bounded_groups.
MAX_RECORD_GROUP_IDS_PER_EVENT = 5000


def build_connector_vector_cleanup_events(
    *,
    org_id: str,
    connector_id: str,
    vector_membership_backfilled: bool,
    vector_membership_backfill_exhausted: bool = False,
    connector_name: str | None = None,
    record_group_ids: Sequence[str] | None = None,
    virtual_record_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Return the events to publish for one connector/KB deletion."""
    # Same predicate the graph providers use to decide whether to collect a VRID
    # list at all, so the two can never disagree about which shape is safe.
    if _can_use_membership_cleanup({
        "vectorMembershipBackfilled": vector_membership_backfilled,
        "vectorMembershipBackfillExhausted": vector_membership_backfill_exhausted,
    }):
        return [
            _event(
                EventTypes.DELETE_CONNECTOR_EMBEDDINGS.value,
                {
                    "orgId": org_id,
                    "connectorId": connector_id,
                    "connectorName": connector_name,
                    # Over the cap, shared points keep the deleted groups'
                    # ids, which no user can reach any more; an event over
                    # Kafka's cap would leave every embedding behind instead.
                    "recordGroupIds": _bounded_groups(record_group_ids) or [],
                },
            )
        ]

    unique_ids = _unique_non_empty(virtual_record_ids)
    if not unique_ids:
        return []

    chunks = _chunks(unique_ids, MAX_VIRTUAL_RECORD_IDS_PER_EVENT)
    return [
        _event(
            EventTypes.BULK_DELETE_RECORDS.value,
            {
                "orgId": org_id,
                "connectorId": connector_id,
                "connectorName": connector_name,
                "virtualRecordIds": chunk,
                "totalRecords": len(chunk),
                # Identifies the chunk in a publish-failure log; a bare count
                # would say nothing about which ids went missing.
                "chunkIndex": index,
                "chunkCount": len(chunks),
            },
        )
        for index, chunk in enumerate(chunks)
    ]


def build_soft_delete_events(
    *,
    org_id: str | None,
    connector_id: str | None,
    virtual_record_ids: Sequence[str] | None,
    batch_id: str,
    delete_source: str,
) -> list[dict[str, Any]]:
    """``softDeleteRecords`` events for records just moved to the trash.

    The consumer removes their vectors only: the record, its files and its
    storage documents stay until the purge. Its own event type, so a consumer
    that runs blob and Mongo cleanup on ``deleteRecord`` never sees these.
    """
    unique_ids = _unique_non_empty(virtual_record_ids)
    chunks = _chunks(unique_ids, MAX_VIRTUAL_RECORD_IDS_PER_EVENT)
    return [
        _event(
            EventTypes.SOFT_DELETE_RECORDS.value,
            {
                "orgId": org_id,
                "connectorId": connector_id,
                "virtualRecordIds": chunk,
                "batchId": batch_id,
                "deleteSource": delete_source,
                "chunkIndex": index,
                "chunkCount": len(chunks),
            },
        )
        for index, chunk in enumerate(chunks)
    ]


def build_conversation_redaction_events(*, org_id: str, record_ids: Sequence[str] | None) -> list[dict[str, Any]]:
    """``redactConversationRecords`` events for the records a connector or knowledge base delete listed before its
    graph delete. The consumer redacts only the ids the graph no longer holds, so they can be published whatever
    the delete's outcome (``app.modules.indexing.conversation_redaction``)."""
    ids = _unique_non_empty(record_ids)
    chunks = _chunks(ids, MAX_VIRTUAL_RECORD_IDS_PER_EVENT)
    return [
        _event(
            EventTypes.REDACT_CONVERSATION_RECORDS.value,
            {"orgId": org_id, "recordIds": chunk, "chunkIndex": index, "chunkCount": len(chunks)},
        )
        for index, chunk in enumerate(chunks)
    ]


async def publish_conversation_redaction(
    publish: Callable[[dict[str, Any]], Awaitable[Any]],
    logger: Logger,
    *,
    org_id: str,
    record_ids: Sequence[str] | None,
    subject: str,
) -> None:
    """Publish ``build_conversation_redaction_events``; a failed publish is logged, never raised (the graph delete
    already ran)."""
    for event in build_conversation_redaction_events(org_id=org_id, record_ids=record_ids):
        try:
            await publish(event)
        except Exception as e:
            log_cleanup_publish_failure(logger, event, subject, e)


STORED_DOCUMENTS_REASON_UPLOAD_ABANDONED = "uploadAbandoned"
STORED_DOCUMENTS_REASON_ABANDONED_UPLOAD = "abandonedUpload"
STORED_DOCUMENTS_RECHECK_ANY_LINK = "anyLink"


def build_stored_document_cleanup_events(
    *,
    org_id: str,
    document_ids: Sequence[str] | None,
    connector_id: str | None,
    reason: str | None = None,
    recheck: str | None = None,
) -> list[dict[str, Any]]:
    """``deleteStoredDocuments`` events for uploaded files that should go.

    For a knowledge base being deleted they are published before the graph
    delete, so an event is never lost after the only other handle on the files
    is gone. ``connectorId`` lets the consumer skip (and retry) any file a
    record of that knowledge base still lists. ``reason="uploadAbandoned"``
    makes the consumer keep, without retrying, a file any record or link names;
    ``recheck="anyLink"`` makes it keep a file that any record or other link
    references, whatever its connector.
    """
    ids = _unique_non_empty(document_ids)
    extra: dict[str, Any] = {}
    if connector_id:
        extra["connectorId"] = connector_id
    if reason:
        extra["reason"] = reason
    if recheck:
        extra["recheck"] = recheck
    return [
        _event(
            EventTypes.DELETE_STORED_DOCUMENTS.value,
            {
                "orgId": org_id,
                **extra,
                "documentIds": chunk,
                # When the retries for files a record still lists run out.
                "scheduledAt": get_epoch_timestamp_in_ms(),
            },
        )
        for chunk in _chunks(ids, MAX_VIRTUAL_RECORD_IDS_PER_EVENT)
    ]


def build_connector_cleanup_events(
    *,
    org_id: str,
    connector_id: str,
    vector_membership_backfilled: bool,
    vector_membership_backfill_exhausted: bool = False,
    connector_name: str | None = None,
    record_group_ids: Sequence[str] | None = None,
    virtual_record_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Every event one connector/KB deletion publishes: the record-vector
    cleanup (``build_connector_vector_cleanup_events``), then the entity
    cleanup, which the indexing service runs and retries."""
    events = build_connector_vector_cleanup_events(
        org_id=org_id,
        connector_id=connector_id,
        vector_membership_backfilled=vector_membership_backfilled,
        vector_membership_backfill_exhausted=vector_membership_backfill_exhausted,
        connector_name=connector_name,
        record_group_ids=record_group_ids,
        virtual_record_ids=virtual_record_ids,
    )
    events.append(_event(
        EventTypes.DELETE_CONNECTOR_ENTITIES.value,
        {
            "orgId": org_id,
            "connectorId": connector_id,
            "connectorName": connector_name,
            # None when unknown or over the cap: the store then reads the
            # groups from the connector's own record and record-group points.
            "recordGroupIds": _bounded_groups(record_group_ids),
        },
    ))
    return events


def build_gone_connector_cleanup_events(
    *, org_id: str, connector_id: str, connector_name: str | None,
) -> list[dict[str, Any]]:
    """What a delete owes when its cascade's answer was lost (or a rival delete took the connector first) and the
    connector reads as gone. The answer's ids went with it, and the connector-scoped events need none of them: the
    purge finds the points by their own ``connectorIds`` and the entity store recovers the groups from its points.
    Points that carry no membership arrays (a KB migrated from the legacy layout, or any connector, whose backfill
    has not finished or gave up) are not reached; their ids were in the lost answer."""
    return build_connector_cleanup_events(
        org_id=org_id, connector_id=connector_id, vector_membership_backfilled=True,
        connector_name=connector_name, record_group_ids=None,
    )


def _event(event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "eventType": event_type,
        "timestamp": get_epoch_timestamp_in_ms(),
        "payload": payload,
    }


def _bounded_groups(record_group_ids: Sequence[str] | None) -> list[str] | None:
    """The groups to name in one event, or None when unknown or too many to fit."""
    if record_group_ids is None:
        return None
    groups = _unique_non_empty(record_group_ids)
    return groups if len(groups) <= MAX_RECORD_GROUP_IDS_PER_EVENT else None


def _unique_non_empty(values: Sequence[str] | None) -> list[str]:
    if not values:
        return []
    return list(
        dict.fromkeys(
            value.strip()
            for value in values
            if isinstance(value, str) and value.strip()
        )
    )


def _chunks(values: list[str], size: int) -> list[list[str]]:
    return [values[i:i + size] for i in range(0, len(values), size)]


def log_cleanup_publish_failure(
    logger: Logger, event: dict, subject: str, error: Exception
) -> None:
    """Report a vector-cleanup publish that failed.

    The graph records are already gone by this point, so the log is the only
    record of what was left behind — but a chunk holds up to 5000 uuids, and a
    broker outage fails every chunk. Rendering them all would build tens of
    megabytes of log text through blocking handlers on the event loop, so the
    count and the range go at error level and the ids at debug.
    """
    payload = event.get("payload", {}) or {}
    ids = payload.get("virtualRecordIds")
    event_type = event.get("eventType")
    if event_type == EventTypes.DELETE_STORED_DOCUMENTS.value:
        documents = payload.get("documentIds") or []
        logger.error(
            f"❌ Failed to publish {event_type} for {subject}: {error}. "
            f"{len(documents)} uploaded file(s) stay in storage"
        )
        logger.debug("Unpublished storage document ids for %s: %s", subject, documents)
        return
    if event_type == EventTypes.REDACT_CONVERSATION_RECORDS.value:
        records = payload.get("recordIds") or []
        # The broker's error text stays out: it can name hosts and payloads. The sweep redacts these records later.
        logger.error(
            "conversation_redaction.publish_failed",
            extra={"subject": subject, "error_type": type(error).__name__, "records": len(records)},
        )
        logger.debug("Unpublished record ids for %s: %s", subject, records)
        return
    if event_type == EventTypes.DELETE_CONNECTOR_ENTITIES.value:
        where, detail = "entity cleanup", "entity points of this connector"
    elif ids:
        where = (
            f"chunk {payload.get('chunkIndex', 0) + 1}/"
            f"{payload.get('chunkCount', 1)}"
        )
        detail = f"{len(ids)} virtual record id(s), {ids[0]}..{ids[-1]}"
    else:
        where = "connector-scoped event"
        detail = "every embedding for this connector"
    logger.error(
        f"❌ Failed to publish {event_type} ({where}) for {subject}: {error}. "
        f"Embeddings persist for {detail}"
    )
    if ids:
        logger.debug("Unpublished virtualRecordIds for %s: %s", subject, ids)
