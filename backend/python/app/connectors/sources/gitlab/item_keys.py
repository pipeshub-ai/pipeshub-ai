"""One key for each issue and each merge request.

GitLab numbers issues and merge requests apart, each from 1 over the whole instance, so an issue and a merge request
can have the same id. A record's key is unique within its connector: an issue is stored under its id, a merge request
under a key of its own (``merge_request_key``).

Merge requests used to be stored under their id as well, and an issue and a merge request with one id then took turns
in one record. ``ItemKeys.bring_in_line`` puts what is stored right before anything is written, and when the service
starts, since a connector that is off keeps what it stored and does not sync:

* A merge request under its id gets its own key on the same record, and its files the new key as their parent. The
  record's index, links and places stay. GitLab is not asked and nothing is indexed again.
* A record that was both an issue and a merge request is deleted for good with its files, not put in the trash. It
  holds the details of both kinds, or it is a merge request with a permission of its own, which only a confidential
  issue gives. The deletion check then stores both items, as it stores whatever GitLab shows and PipesHub lacks.

Every step can be repeated, and each write checks the record it changes: a run that was stopped starts again, and two
at once do no harm. The mark that all is in line is written last. It names the last sync, and every sync renews it. An
older version does not, and stores merge requests under their id again: after one of its syncs the two differ, and the
next start or sync looks again. The records that moved stay, those the older version made next to them go, and the
merge requests are listed again from the last sync before it. A full sync begins without its sync points and looks too.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.sync_point.sync_point import (
    generate_record_sync_point_key,
)
from app.models.entities import RecordType
from app.services.graph_db.conditions import EQ, Cond, EdgeSpec

from .models import GitlabLiterals

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable
    from logging import Logger

    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.connectors.core.base.sync_point.sync_point import SyncPoint
    from app.models.entities import Record

_MERGE_REQUEST_PREFIX = "gitlab-merge-request-"
# The sync point each sync writes last, with its time. Next to it: the sync up to which the stored keys are in line.
LAST_SYNC = generate_record_sync_point_key(
    Connectors.GITLAB.value, GitlabLiterals.RECORD_GROUP.value, GitlabLiterals.GLOBAL.value)
_TIME = GitlabLiterals.LAST_SYNC_TIME.value
_IN_LINE = "item_keys_in_line"
_ROWS = 500                         # rows read and written in one step
_DELETES = 100                      # records deleted in one transaction, each with its files
_CLOCKS_APART_MS = 3_600_000        # GitLab's clock may be this far from ours
_RECORDS = CollectionNames.RECORDS.value


def issue_key(issue_id: int | str) -> str:
    return str(issue_id)


def merge_request_key(merge_request_id: int | str) -> str:
    return f"{_MERGE_REQUEST_PREFIX}{merge_request_id}"


def last_sync(time_ms: int) -> dict[str, int]:
    """What a sync writes to ``LAST_SYNC``."""
    return {_TIME: time_ms, _IN_LINE: time_ms}


def is_in_line(last: dict[str, Any]) -> bool:
    """``last``: the sync point ``LAST_SYNC`` as it is stored."""
    return last.get(_IN_LINE) is not None and last[_IN_LINE] == last.get(_TIME, 0)


def _key(row: dict[str, Any]) -> str:
    return str(row.get("_key") or row.get("id"))


def _is_bare(external_id: object) -> bool:
    return isinstance(external_id, str) and external_id.isdigit()


class ItemKeys:
    """The keys of one connector's issues and merge requests."""

    def __init__(
        self, processor: DataSourceEntitiesProcessor, connector_id: str, sync_point: SyncPoint, logger: Logger,
    ) -> None:
        self.processor = processor
        self.connector_id = connector_id
        self.sync_point = sync_point
        self.logger = logger

    async def bring_in_line(self) -> int:
        """Returns how many records were deleted. Raises when the store does not answer: nothing may be written then."""
        last = await self.sync_point.read_sync_point(LAST_SYNC) or {}
        if is_in_line(last):
            return 0
        since = last.get(_IN_LINE)      # None: no version has done this before
        moved = deleted = 0
        groups: set[str] = set()
        async for rows in self._stored(RecordType.PULL_REQUEST.value):
            groups.update(row["externalGroupId"] for row in rows if row.get("externalGroupId"))
            page = await self._merge_requests(rows)
            moved, deleted = moved + page[0], deleted + page[1]
        async for rows in self._stored(RecordType.TICKET.value):
            deleted += await self._delete(await self._with_details(rows, CollectionNames.PULLREQUESTS.value))
        for group in sorted(groups):
            await self._files(group)
            if since is not None:
                await self._list_again(group, since - _CLOCKS_APART_MS)
        # Not over the mark of a sync that ended meanwhile.
        mark = {_IN_LINE: last.get(_TIME, 0)}
        if last:
            await self.sync_point.update_sync_point_if(LAST_SYNC, {_TIME: last.get(_TIME)}, mark)
        else:
            await self.sync_point.create_sync_point_if_absent(LAST_SYNC, mark)
        if moved or deleted:
            self.logger.info(
                "Merge requests have a key of their own now: %d moved to it, %d records that were an issue and a merge "
                "request at once deleted; the deletion check stores both items again", moved, deleted)
        return deleted

    async def stored_issue(self, issue_id: int | str) -> Record | None:
        """The record of an issue. A merge request an older version stored under its id moves out of the way."""
        record = await self.processor.get_record_by_external_id(self.connector_id, issue_key(issue_id))
        if record is None or record.record_type != RecordType.PULL_REQUEST:
            return record
        await self._merge_requests([{"_key": record.id, "externalRecordId": record.external_record_id}])
        if record.external_record_group_id:
            await self._files(record.external_record_group_id)
        return None

    @property
    def _graph(self) -> Any:  # noqa: ANN401
        return self.processor.data_store_provider.graph_provider

    async def _stored(self, record_type: str) -> AsyncIterator[list[dict[str, Any]]]:
        """The connector's records of one type, also those in the trash, a page at a time."""
        after = ""      # a page after a key is a range of an index, the first one too
        while True:
            rows = await self._graph.get_documents_paginated(
                _RECORDS, limit=_ROWS, filters={"connectorId": self.connector_id, "recordType": record_type},
                sort_field="_key", after_key=after, raise_on_error=True,
                return_fields=["_key", "externalRecordId", "externalGroupId"],
            )
            if rows:
                yield rows
            if len(rows) < _ROWS:
                return
            after = _key(rows[-1])

    async def _merge_requests(self, rows: list[dict[str, Any]]) -> tuple[int, int]:
        """Give these merge requests their own key, and delete those that were an issue too. How many moved and went."""
        own = {_key(row): merge_request_key(row["externalRecordId"]) for row in rows if _is_bare(row.get("externalRecordId"))}
        moved: list[str] = []
        deleted = 0
        if own:
            holders = await self.processor.get_records_by_external_ids(self.connector_id, sorted(own.values()))
            # Made by an older version, next to the record that has moved.
            again = {key for key in own if own[key] in holders and holders[own[key]].id != key}
            deleted = await self._delete(again)
            moved = await self._graph.update_nodes_if(
                _RECORDS, {key: {"externalRecordId": own[key]} for key in own if key not in again},
                [Cond("connectorId", EQ, self.connector_id), Cond("recordType", EQ, RecordType.PULL_REQUEST.value)],
            )
            rows = [row for row in rows if _key(row) not in again]
        # Only now: nothing finds these records by their id any more, so none of them becomes an issue after this read.
        both = await self._with_details(rows, CollectionNames.TICKETS.value)
        both |= await self._graph.keys_with_edges(
            _RECORDS, [_key(row) for row in rows], match=(EdgeSpec(CollectionNames.PERMISSION.value, "in"),))
        deleted += await self._delete(both)
        return len(moved), deleted

    async def _list_again(self, group: str, since: int) -> None:
        """An older version read a project's merge requests after ``since`` and did not store them in the records that had
        moved: the next listing starts there."""
        checkpoint = generate_record_sync_point_key(Connectors.GITLAB.value, group, "")
        if since < ((await self.sync_point.read_sync_point(checkpoint) or {}).get(_TIME) or 0):
            await self.sync_point.update_sync_point(checkpoint, {_TIME: since})

    async def _with_details(self, rows: list[dict[str, Any]], collection: str) -> set[str]:
        """Those of the records that also hold the details of the other kind."""
        found = await self._graph.get_nodes_by_field_in(
            collection, "_key", [_key(row) for row in rows], return_fields=["_key"], raise_on_error=True)
        return {_key(row) for row in found}

    async def _files(self, group: str) -> None:
        """The files of a project's merge requests name their merge request by its key."""
        rows = await self._graph.get_nodes_by_filters(
            _RECORDS,
            {"connectorId": self.connector_id, "externalGroupId": group, "recordType": RecordType.FILE.value},
            return_fields=["_key", "externalParentId"], raise_on_error=True,
        )
        bare = [(_key(row), row["externalParentId"]) for row in rows if _is_bare(row.get("externalParentId"))]
        for start in range(0, len(bare), _ROWS):
            await self._graph.update_nodes_if(
                _RECORDS, {key: {"externalParentId": merge_request_key(parent)} for key, parent in bare[start:start + _ROWS]},
                [Cond("connectorId", EQ, self.connector_id), Cond("externalGroupId", EQ, group)],
            )

    async def _delete(self, record_ids: Iterable[str]) -> int:
        ids = sorted(record_ids)
        for start in range(0, len(ids), _DELETES):
            result = await self.processor.on_records_deleted_cascade(
                ids[start:start + _DELETES], self.connector_id, include_trashed_roots=True, soft_delete=False)
            if not (result or {}).get("success", False):
                raise RuntimeError(f"Records stored for an issue and a merge request at once were not deleted: {(result or {}).get('reason')}")
        return len(ids)
