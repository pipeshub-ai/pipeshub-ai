"""Records of a deleted org are not indexed, and leave the indexing queue.

An org's delete marks its graph node inactive (the ``orgDeleted`` event); its erase follows after the grace window and
waits while any of its records is queued or in progress. A run for such a record can never be of use, and with the
org's users gone it fails, which stale-record recovery used to answer by queueing it again. So:

* the record handler drains an index event of a record whose org is deleted, without running it (``org_deleted``,
  cached briefly per org, since it is read per event);
* stale-record recovery queues nothing for a deleted org, and marks the org's waiting records instead
  (``settle_deleted_org_records``): QUEUED ones always (no run has them), IN_PROGRESS ones once their run is stale.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames, ProgressStatus

if TYPE_CHECKING:
    from collections.abc import Callable
    from logging import Logger

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

ORG_DELETED_REASON = "The organization was deleted, so the file won't be indexed."
_CACHE_SECONDS = 30.0
_PAGE = 500
# Records one recovery pass marks for one org; the next pass goes on.
MAX_SETTLED_PER_PASS = 5000

_cache: dict[str, tuple[float, bool]] = {}

_SETTLED = {
    "indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value,
    "parsingStatus": ProgressStatus.AUTO_INDEX_OFF.value,
    "extractionStatus": ProgressStatus.AUTO_INDEX_OFF.value,
    "processingStartedAt": None,
    "reason": ORG_DELETED_REASON,
}
_WAITING = (
    ("indexingStatus", ProgressStatus.QUEUED.value),
    ("indexingStatus", ProgressStatus.IN_PROGRESS.value),
    ("parsingStatus", ProgressStatus.IN_PROGRESS.value),
    ("extractionStatus", ProgressStatus.IN_PROGRESS.value),
)


async def org_deleted(graph: IGraphDBProvider, org_id: str, *, cached: bool = False) -> bool:
    """Whether the org's graph node says it is deleted (inactive). A missing node or a failed read is not an answer:
    the record's own checks decide then."""
    if not org_id:
        return False
    now = time.monotonic()
    if cached and (hit := _cache.get(org_id)) is not None and now - hit[0] < _CACHE_SECONDS:
        return hit[1]
    try:
        org = await graph.get_document(org_id, CollectionNames.ORGS.value, raise_on_error=True)
    except Exception:
        if not cached:
            raise
        return False
    deleted = isinstance(org, dict) and org.get("isActive") is False
    _cache[org_id] = (now, deleted)
    return deleted


def forget_cached(org_id: str | None = None) -> None:
    if org_id is None:
        _cache.clear()
    else:
        _cache.pop(org_id, None)


async def settle_deleted_org_records(
    graph: IGraphDBProvider, org_id: str, is_stale: Callable[[dict[str, Any]], bool], logger: Logger,
) -> int:
    """Mark the deleted org's waiting records not indexed (``AUTO_INDEX_OFF``, ``ORG_DELETED_REASON``); returns how many.
    An IN_PROGRESS record whose run is not stale yet is left for a later pass. A failed read or write raises."""
    settled = 0
    for field, status in _WAITING:
        after_key = ""      # the walk goes by key: a record settled, deleted or left behind mid-walk shifts nothing
        while settled < MAX_SETTLED_PER_PASS:
            page = await graph.get_documents_paginated(
                CollectionNames.RECORDS.value, limit=_PAGE, filters={field: status, "orgId": org_id},
                sort_field="_key", after_key=after_key, raise_on_error=True,
            ) or []
            for record in page:
                key = record.get("_key") or record.get("id")
                if not key or (status == ProgressStatus.IN_PROGRESS.value and not is_stale(record)):
                    continue
                if not await graph.update_node(str(key), CollectionNames.RECORDS.value, dict(_SETTLED)):
                    raise RuntimeError(f"record {key} of deleted org {org_id} could not be marked")
                settled += 1
            if len(page) < _PAGE:
                break
            after_key = str(page[-1].get("_key") or page[-1].get("id") or "")
            if not after_key:
                break
    if settled:
        logger.info("Org %s is deleted: %d of its records waiting to be indexed are marked not indexed", org_id, settled)
    return settled
