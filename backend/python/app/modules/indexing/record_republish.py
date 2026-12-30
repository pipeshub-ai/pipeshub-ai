"""The event a waiting record is sent again with.

Shared by the stranded-record sweep and the lane upgrade's rescue, which both
re-send records that are already in line, so the two cannot drift apart on
what such an event carries.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import (
    CollectionNames,
    EventTypes,
    OriginTypes,
    ProgressStatus,
    RecordTypes,
)
from app.connectors.sources.localKB.push.contract import is_pushed_revision
from app.modules.indexing.record_diagnostics import INDEXING_ATTEMPTS
from app.modules.indexing.refresh_intent import live_intent, stored_intent, with_intent
from app.services.graph_db.common.record_visibility import (
    is_live_record,
    is_searchable_record,
)
from app.services.graph_db.common.utils import (
    RESTORED_AT_FIELD,
    STRAND_REPUBLISH_FIELD,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

__all__ = ["forced_reindex_event", "is_parked_duplicate", "record_event", "reembeds_from_storage", "republish_eligible"]


def reembeds_from_storage(record: Mapping[str, object]) -> bool:
    """Whether a file back from the trash is re-embedded from its stored blocks.

    A file trashed before the trash kept vectors has none, while its stored content stayed. A plain
    reindex compares the parsed blocks with that stored content, finds nothing
    changed and writes no vectors, so only a re-embed brings its content back to
    search. A file never indexed has no stored content and is indexed afresh.

    The stored blocks must also be of the current upload. Replacing a
    collection file sets ``externalRevisionId`` to the replace time (epoch ms)
    and leaves the old indexed copy in place until the reindex writes
    ``lastIndexTimestamp``; a trash in between drops that reindex. A revision
    newer than the last index, or one that cannot be compared, is indexed from
    the source.
    """
    if not (record.get("virtualRecordId") and is_searchable_record(record)):
        return False
    revision = record.get("externalRevisionId")
    if revision in (None, ""):
        return True
    try:
        return int(str(revision)) <= int(str(record.get("lastIndexTimestamp")))
    except (TypeError, ValueError):
        return False


def record_event(
    record: Mapping[str, object],
    *,
    record_key: str,
    connector_id: str,
    restored_upload: bool = False,
) -> tuple[str, dict[str, object]]:
    """``(event_type, payload)`` for re-sending a record that is waiting.

    An upload keeps version 0; a restored one was indexed before, so it is
    re-indexed rather than indexed afresh.
    """
    payload: dict[str, object] = {
        "recordId": record_key,
        "recordName": record.get("recordName"),
        "orgId": record.get("orgId"),
        "version": record.get("version", 0),
        "connectorName": record.get("connectorName"),
        "connectorId": connector_id,
        "extension": record.get("extension"),
        "mimeType": record.get("mimeType"),
        "origin": record.get("origin"),
        "recordType": record.get("recordType"),
        "virtualRecordId": record.get("virtualRecordId"),
    }
    version = int(payload.get("version", 0) or 0)  # type: ignore[call-overload]
    event_type = (
        EventTypes.REINDEX_RECORD.value
        if (version > 0 or restored_upload) and payload.get("virtualRecordId")
        else EventTypes.NEW_RECORD.value
    )
    now_ms = get_epoch_timestamp_in_ms()
    # A restored upload that holds a live Force reindex request runs as the full refresh: a vector-only rebuild would leave the
    # request unserved (the handler gives a vector rebuild no refresh), and it would age out.
    if (
        restored_upload and event_type == EventTypes.REINDEX_RECORD.value and reembeds_from_storage(record)
        and live_intent(record, now_ms) is None
    ):
        payload["vectorDbOnly"] = True
    # A record that holds a live Force reindex request is re-sent as that refresh, whatever built the event.
    with_intent(payload, record, now_ms)
    return event_type, payload


async def forced_reindex_event(
    graph_provider: IGraphDBProvider, record: Mapping[str, object], *, refresh_paid_outputs: bool
) -> dict[str, object]:
    """The forced re-index (a ``newRecord`` event) of a record whose indexed copy cannot be trusted. ``refresh_paid_outputs``
    pays again for its stored model outputs too. A failed read of its file raises."""
    record_key = record.get("_key") or record.get("id")
    file_record = None
    if record.get("recordType") == RecordTypes.FILE.value:
        file_record = await graph_provider.get_document(record_key, CollectionNames.FILES.value, raise_on_error=True)
    payload = await graph_provider._create_reindex_event_payload(record, file_record)
    payload["forceReindex"] = True
    payload["refreshPaidOutputs"] = refresh_paid_outputs
    return {
        "eventType": EventTypes.NEW_RECORD.value,
        "timestamp": get_epoch_timestamp_in_ms(),
        "payload": payload,
    }


def is_parked_duplicate(record: Mapping[str, object], *, restored_upload: bool = False) -> bool:
    """A duplicate parked behind an in-flight md5 twin: legitimately QUEUED with
    its message already acked, and released by the twin's completion, not by a
    re-send. A restored file still NOT_STARTED is not parked, though it keeps
    the checksum and content id it had."""
    # A record that holds a Force reindex's request is never parked: it must run as a refresh of its own, so a twin's
    # completion neither promotes it to COMPLETED nor fails it (see ``refresh_intent``).
    return bool(
        record.get("md5Checksum") and record.get("virtualRecordId") and not restored_upload
        and stored_intent(record) is None
    )


def republish_eligible(record: Mapping[str, object], status: str) -> tuple[bool, bool]:
    """``(eligible, restored_upload)`` for a record found waiting in ``status``.

    A connector's record is eligible unless it is internal (a folder that only holds the tree
    together): a save publishes no event for one, so it has none to lose, and a re-send would
    fetch and index an address that is not content. An upload is left alone, since a new one waits on
    its file reaching storage, except a restored one (its content is stored and the restore was
    the only thing that queued it) and a pushed one: a push writes the row only after its
    content is stored, so a row still waiting means the publish after the commit was lost. So is
    an upload whose file was replaced (``strandRepublish``): the new file is stored before the save. So is
    an upload put back to QUEUED after its own attempt began (its content was read then), such as
    a copy parked behind an md5 twin: when the twin's content changes before it finishes, the
    twin's completion no longer matches the copy, and nothing else would release it.
    """
    live = is_live_record(record)
    restored_upload = (
        status == ProgressStatus.NOT_STARTED.value and bool(record.get(RESTORED_AT_FIELD)) and live
    )
    stored_first = (
        record.get("origin") == OriginTypes.UPLOAD.value
        and (
            record.get(STRAND_REPUBLISH_FIELD) is True
            or is_pushed_revision(record.get("externalRevisionId"))  # type: ignore[arg-type]
        )
        and live
        and status in (ProgressStatus.NOT_STARTED.value, ProgressStatus.QUEUED.value)
    )
    attempts = record.get(INDEXING_ATTEMPTS)
    requeued_upload = (
        record.get("origin") == OriginTypes.UPLOAD.value
        and live
        and status == ProgressStatus.QUEUED.value
        and isinstance(attempts, int) and not isinstance(attempts, bool) and attempts > 0
    )
    from_connector = record.get("origin") == OriginTypes.CONNECTOR.value and not record.get("isInternal")
    eligible = from_connector or restored_upload or stored_first or requeued_upload
    return eligible, restored_upload
