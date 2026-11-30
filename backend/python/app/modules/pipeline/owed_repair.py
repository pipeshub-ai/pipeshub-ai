"""Marks the copies that were attached while the live schema could not take the owed markers, once it can.

While a rolling update is under way the ``records`` schema of ArangoDB may not declare the owed-enrichment fields; a copy attached then is
written COMPLETED with nothing owed (``copy_enrichment_fields`` with ``owed_markers`` False) and no follower would ever fill it. Once
``accepts_owed_copy_fields`` answers yes, one key-ordered pass over each organisation's indexed records finds those copies and marks them
owed; the normal follower flow (the legacy settle, which waits for a twin whose enrichment is still to come and then copies its edges and
its outcome) fills them.

A copy of that shape is a COMPLETED record whose classification is COMPLETED without ``lastExtractionTimestamp`` (every real classification
stamps it, and so does the settle), with a revision, a virtual record and no marker. It is marked only while a sibling of the same content
has an enrichment to give: one still to finish, one that finished with its stamp, or one that ended SKIPPED or FAILED. Copies of the
same content that look the same are marked together, so none settles from another.

The pass is idempotent (marking is a compare-and-set on the shape; a marked copy no longer has it), resumable (its place is kept per
organisation and a failed save only repeats a page) and bounded (a page at a time, until the time given is spent). When it has read to
the end of the organisation it records that and never reads again.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.core.org_context import org_of
from app.modules.pipeline.followers import (
    _IN_FLIGHT_EXTRACTION,
    _INDEXING_AHEAD,
    _parked_while_connector_off,
)
from app.services.graph_db.interface.graph_db_provider import (
    CLASSIFY_OWED_DUE_AT_FIELD,
    CLASSIFY_OWED_FIELD,
    DUPLICATE_RECONCILE_GRACE_MS,
    ENTITIES_OWED_DUE_AT_FIELD,
    ENTITIES_OWED_FIELD,
    OWED_FIELDS,
)

if TYPE_CHECKING:
    import logging
    from collections.abc import Callable, Mapping

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

REPAIR_PAGE = 500
REPAIR_SECONDS = 20.0
_LAST_EXTRACTION = "lastExtractionTimestamp"


@dataclass
class RepairPlace:
    after: str = ""
    done: bool = False

    def to_json(self) -> str:
        return json.dumps({"after": self.after, "done": self.done})

    @classmethod
    def from_json(cls, raw: object) -> RepairPlace:
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
            return cls(after=str(data.get("after") or ""), done=data.get("done") is True)  # type: ignore[union-attr]
        except (TypeError, ValueError, AttributeError):
            return cls()


class ConfigPlaceStore:
    """The pass's place per organisation, in the key-value store under the indexing service's own ``state:`` prefix. A store that cannot be
    read or written costs the place (the pass starts again, which is safe), never the pass."""

    PREFIX = "state:indexing:owed_copy_repair:"

    def __init__(self, config_service: Any, logger: logging.Logger) -> None:  # noqa: ANN401
        self._config = config_service
        self._logger = logger

    async def load(self, org_id: str) -> RepairPlace:
        try:
            return RepairPlace.from_json(await self._config.get_config(self.PREFIX + org_id, None, use_cache=False, keep_in_cache=False))
        except Exception as exc:
            self._logger.warning("Could not read the owed-copy repair's place of %s (%s): it starts over", org_id, type(exc).__name__)
            return RepairPlace()

    async def save(self, org_id: str, place: RepairPlace) -> None:
        try:
            if not await self._config.set_config(self.PREFIX + org_id, place.to_json(), keep_in_cache=False):
                self._logger.warning("The owed-copy repair's place of %s was not saved", org_id)
        except Exception as exc:
            self._logger.warning("Could not save the owed-copy repair's place of %s (%s)", org_id, type(exc).__name__)


@dataclass
class RepairResult:
    scanned: int = 0
    marked: int = 0
    done: bool = False
    waiting_for_schema: bool = False


def has_the_shape_of_an_unmarked_copy(row: Mapping[str, Any]) -> bool:
    """A COMPLETED record with a COMPLETED classification that was never stamped, a revision and a virtual record, and nothing owed."""
    return (
        row.get("indexingStatus") == ProgressStatus.COMPLETED.value
        and row.get("extractionStatus") == ProgressStatus.COMPLETED.value
        and row.get(_LAST_EXTRACTION) is None
        and bool(row.get("contentRev"))
        and bool(row.get("virtualRecordId"))
        and not row.get("isDeleted")
        and not any(row.get(marker) for marker, _ in OWED_FIELDS.values())
    )


def _gives_enrichment(document: Mapping[str, Any]) -> bool:
    """A sibling the copy can take an outcome from now or later: one still to finish, one that finished with its stamp, or one that ended
    without enrichment to copy."""
    if document.get("indexingStatus") in _INDEXING_AHEAD or _parked_while_connector_off(document):
        return True
    if document.get("indexingStatus") != ProgressStatus.COMPLETED.value or any(document.get(m) for m, _ in OWED_FIELDS.values()):
        return False
    status = document.get("extractionStatus")
    if status == ProgressStatus.COMPLETED.value:
        return document.get(_LAST_EXTRACTION) is not None
    return status in _IN_FLIGHT_EXTRACTION or status in (ProgressStatus.SKIPPED.value, ProgressStatus.FAILED.value) or (
        status == ProgressStatus.NOT_STARTED.value and bool(document.get("extractionDeferred"))
    )


async def _mark(graph: IGraphDBProvider, row: Mapping[str, Any], *, entities_owed: bool, due_ms: int) -> bool:
    key = str(row.get("id") or row.get("_key") or "")
    updates: dict[str, Any] = {
        "extractionStatus": ProgressStatus.NOT_STARTED.value, CLASSIFY_OWED_FIELD: True, CLASSIFY_OWED_DUE_AT_FIELD: due_ms,
    }
    if entities_owed:
        updates |= {ENTITIES_OWED_FIELD: True, ENTITIES_OWED_DUE_AT_FIELD: due_ms}
    expected = {
        "indexingStatus": ProgressStatus.COMPLETED.value, "extractionStatus": ProgressStatus.COMPLETED.value,
        "contentRev": row.get("contentRev"), _LAST_EXTRACTION: None, CLASSIFY_OWED_FIELD: None, ENTITIES_OWED_FIELD: None,
    }
    return bool(await graph.update_node_fields_if_match(key, CollectionNames.RECORDS.value, updates, expected))


async def _mark_group(graph: IGraphDBProvider, row: Mapping[str, Any], *, entities_owed: bool, due_ms: int) -> int:
    """Mark ``row`` and every sibling of the same content that has its shape, when some sibling has an enrichment to give."""
    key = str(row.get("id") or row.get("_key") or "")
    rev = str(row.get("contentRev") or "")
    org = org_of(row)
    members = [row]
    giver = False
    for sibling_key in sorted(await graph.get_records_by_virtual_record_id(str(row["virtualRecordId"]), raise_on_error=True) or []):
        if not sibling_key or sibling_key == key:
            continue
        document = await graph.get_document(sibling_key, CollectionNames.RECORDS.value, raise_on_error=True)
        if document is None or org_of(document) != org or str(document.get("contentRev") or "") not in (rev, ""):
            continue
        if has_the_shape_of_an_unmarked_copy(document):
            members.append(document)
        elif _gives_enrichment(document):
            giver = True
    if not giver:
        return 0
    marked = 0
    for member in members:
        marked += int(await _mark(graph, member, entities_owed=entities_owed, due_ms=due_ms))
    return marked


async def repair_unmarked_copies(
    graph: IGraphDBProvider,
    org_id: str,
    places: ConfigPlaceStore,
    *,
    entities_owed: bool,
    now_ms: int,
    page: int = REPAIR_PAGE,
    seconds: float = REPAIR_SECONDS,
    monotonic: Callable[[], float] = time.monotonic,
) -> RepairResult:
    """One pass for one organisation (under its org context): pages of its indexed records from the saved place, for ``seconds``."""
    result = RepairResult()
    place = await places.load(org_id)
    if place.done:
        result.done = True
        return result
    if not await graph.accepts_owed_copy_fields():
        result.waiting_for_schema = True
        return result
    due_ms = now_ms + DUPLICATE_RECONCILE_GRACE_MS
    deadline = monotonic() + seconds
    while True:
        rows = await graph.get_documents_paginated(
            CollectionNames.RECORDS.value, limit=page,
            filters={"orgId": org_id, "indexingStatus": ProgressStatus.COMPLETED.value, "extractionStatus": ProgressStatus.COMPLETED.value},
            sort_field="_key", raise_on_error=True, after_key=place.after,
        )
        for row in rows:
            result.scanned += 1
            if has_the_shape_of_an_unmarked_copy(row):
                result.marked += await _mark_group(graph, row, entities_owed=entities_owed, due_ms=due_ms)
        if len(rows) < page:
            place = RepairPlace(after=place.after, done=True)
            result.done = True
            await places.save(org_id, place)
            return result
        place = RepairPlace(after=str(rows[-1].get("_key") or rows[-1].get("id") or ""))
        await places.save(org_id, place)
        if monotonic() >= deadline:
            return result
