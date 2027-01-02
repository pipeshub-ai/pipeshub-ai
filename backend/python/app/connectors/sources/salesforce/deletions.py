"""Take out of PipesHub what was deleted in Salesforce since the last sync.

Salesforce's getDeleted resource lists, per object, the ids deleted in a window (recycle
bin and hard deletes alike) for up to 15 days, or less once the org's delete log is purged
(``earliestDateAvailable``). When the window since the last sync is no longer covered,
the object's live ids are listed in full instead and whatever PipesHub holds that is not
among them is removed. Not where the connected user need not see every record of the object
(sight.py): the log names only what they could see. That goes, and once they see them all the
log is read again from where they last did.

Only a definite answer removes anything: a getDeleted response that lists the id, or a
listing that ran to the end. A failed or partial read raises, so nothing is removed for that
object and its checkpoint stays where it was; the sync reports it and goes on.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Optional, Protocol

from app.config.constants.arangodb import CollectionNames
from app.connectors.sources.salesforce.api_errors import SalesforceRequestFailed
from app.connectors.sources.salesforce.sync_window import checkpoint_for
from app.models.entities import RecordGroupType, RecordType
from app.utils.time_conversion import parse_timestamp

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
    from logging import Logger

    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.connectors.core.base.data_store.data_store import DataStoreProvider
    from app.connectors.core.base.sync_point.sync_point import SyncPoint
    from app.sources.external.salesforce.salesforce_data_source import (
        SalesforceDataSource,
    )

# Objects whose records PipesHub keeps, with the record type each becomes.
TRACKED: dict[str, Optional[RecordType]] = {
    "Opportunity": RecordType.DEAL,
    "Case": RecordType.CASE,
    "Task": RecordType.TASK,
    "Product2": RecordType.PRODUCT,
    "ContentDocument": None,   # its FILE records are "<document id>-<linked record id>"
    "Account": None,           # a record group, and the files linked to it
}

# Deleted accounts whose group still held live records when the account went (see _hold).
HELD_ACCOUNT_GROUPS_KEY = "deleted_Account_held"

# getDeleted needs start more than a minute before end (seconds are ignored).
_MIN_WINDOW_MS = 2 * 60 * 1000
# Salesforce keeps the log for 15 days at most.
_LOG_DAYS_MS = 14 * 24 * 60 * 60 * 1000


class DeletionStart(Enum):
    """What this sync may do where Salesforce's delete log does not say what was deleted: an
    object never tracked (no checkpoint), or one whose log no longer reaches back to its
    checkpoint. Ids the log does list are removed in every mode."""

    FROM_NOW = "from_now"     # a complete full sync just wrote everything: track an untracked object from its start
    RECONCILE = "reconcile"   # a complete sync: list the object's live ids and remove the rest
    NAMED = "named"           # the connected user does not see all of them: remove what the log names, move no checkpoint
    LATER = "later"           # an incomplete sync: remove nothing the log does not list, move no checkpoint over it


class DeletionReadError(RuntimeError):
    """Salesforce did not give a definite answer; nothing was removed."""


class WentOutOfSight(Exception):
    """Some of what a listing lacks is not gone: the connected user does not see it any more."""


@dataclass(frozen=True)
class DeletedWindow:
    ids: list[str]
    covered_ms: Optional[int]   # latestDateCovered
    window_lost: bool           # the delete log no longer reaches back to our start


class IdPages(Protocol):
    """(SOQL, through queryAll) -> pages of rows; a page that fails raises."""

    def __call__(self, soql: str, *, query_all: bool) -> AsyncIterator[list[dict[str, Any]]]: ...


class BeforeRemoval(Protocol):
    """Hears which ids of an object are about to be taken out as deleted. ``listed``: they are only missing from a listing
    of it, and not named by the delete log. Raises ``WentOutOfSight`` when they may not go."""

    def __call__(self, sobject: str, ids: list[str], *, listed: bool) -> Awaitable[None]: ...


_SF_ID = re.compile(r"^[a-zA-Z0-9]{15}([a-zA-Z0-9]{3})?$")
_IN_BATCH = 300


class SalesforceDeletions:
    """Removes deleted Salesforce records from PipesHub, one object at a time."""

    def __init__(
        self,
        data_source: SalesforceDataSource,
        processor: DataSourceEntitiesProcessor,
        data_store_provider: DataStoreProvider,
        sync_point: SyncPoint,
        connector_id: str,
        logger: Logger,
        now_ms: Callable[[], int],
        list_ids: IdPages,
        before_removal: Optional[BeforeRemoval] = None,
        *,
        links_read: bool = False,
    ) -> None:
        """``links_read``: whether this sync has read the links of all records, so that the files on them are settled by
        those (file_links.py)."""
        self._source = data_source
        self._processor = processor
        self._store = data_store_provider
        self._sync_point = sync_point
        self._connector_id = connector_id
        self._logger = logger
        self._now_ms = now_ms
        self._list_ids = list_ids
        self._before_removal = before_removal
        self._links_read = links_read

    async def run(self, api_version: str, run_started_ms: int, *, full_run: bool = False) -> None:
        """``full_run``: this sync read everything that exists, so only deletions from its
        start on are owed. An incremental run with no checkpoint (an install upgraded from a
        version that did not track deletions) lists every object once instead."""
        mode = DeletionStart.FROM_NOW if full_run else DeletionStart.RECONCILE
        for sobject in TRACKED:
            await self.run_one(api_version, sobject, run_started_ms, mode=mode)
        await self.release_held_account_groups()

    # ------------------------------------------------------------------ one object

    async def run_one(
        self, api_version: str, sobject: str, run_started_ms: int, *,
        mode: DeletionStart = DeletionStart.RECONCILE,
    ) -> None:
        key = f"deleted_{sobject}"
        point = await self._sync_point.read_sync_point(key) or {}
        since = point.get("lastSyncTimestamp")
        if mode is DeletionStart.NAMED:
            await self._remove_named(api_version, sobject, key, max(since or 0, point.get("namedUntil") or 0))
            return
        if not since:
            if mode is DeletionStart.LATER:
                return
            if mode is DeletionStart.RECONCILE:
                # Upgraded install: whatever went before now was never removed.
                await self._reconcile(sobject)
            await self._sync_point.update_sync_point(key, {"lastSyncTimestamp": checkpoint_for(run_started_ms)})
            return
        end_ms = self._now_ms()
        if end_ms - since < _MIN_WINDOW_MS:
            return
        window = await self._read_deleted(api_version, sobject, since, end_ms)
        if window.window_lost and mode is DeletionStart.LATER:
            # A listing cannot tell a deleted record from one the connected user no longer sees.
            self._logger.warning(
                "Salesforce's delete log for %s no longer reaches back to the last sync; "
                "left for the next complete sync", sobject,
            )
            return
        if window.window_lost:
            self._logger.warning(
                "Salesforce's delete log for %s no longer reaches back to the last sync; "
                "listing every %s to find what was deleted", sobject, sobject,
            )
            await self._reconcile(sobject)
            covered = end_ms
        else:
            await self._remove(sobject, window.ids)
            covered = window.covered_ms or end_ms
        await self._sync_point.update_sync_point(key, {"lastSyncTimestamp": checkpoint_for(covered)})

    async def _remove_named(self, api_version: str, sobject: str, key: str, since_ms: int) -> None:
        """``since_ms``: up to where the log was read, in whatever mode. The checkpoint stays behind, where the connected user
        last saw every record: what was deleted out of their sight is named only when they see them all again."""
        end_ms = self._now_ms()
        start_ms = max(since_ms, end_ms - _LOG_DAYS_MS)
        if end_ms - start_ms < _MIN_WINDOW_MS:
            return
        window = await self._read_deleted(api_version, sobject, start_ms, end_ms)
        await self._remove(sobject, window.ids)
        await self._sync_point.update_sync_point(key, {"namedUntil": checkpoint_for(window.covered_ms or end_ms)})

    async def _read_deleted(self, api_version: str, sobject: str, start_ms: int, end_ms: int) -> DeletedWindow:
        response = await self._source.s_object_get_deleted(
            sobject_api_name=sobject,
            version=api_version,
            start=_iso(start_ms),
            end=_iso(end_ms),
        )
        if not response.success:
            detail = f"{response.message or ''} {response.error or ''}"
            if "INVALID_REPLICATION_DATE" in detail:
                return DeletedWindow([], None, True)
            if response.status_code in (400, 404) and "REQUEST_LIMIT_EXCEEDED" not in detail:
                # An object Salesforce does not replicate has no delete log: only a listing tells.
                self._logger.warning("getDeleted is not available for %s (%s)", sobject, response.status_code)
                return DeletedWindow([], None, True)
            # Salesforce's own answer stays the cause: the sync tells an outage of this one
            # read from a refused sign-in or a spent allowance by it (sync_notices.stops_the_run).
            raise DeletionReadError(f"getDeleted for {sobject} failed ({response.status_code})") from (
                SalesforceRequestFailed(response.status_code, response.message or response.error)
            )
        data = response.data if isinstance(response.data, dict) else {}
        rows = data.get("deletedRecords")
        if not isinstance(rows, list):
            raise DeletionReadError(f"getDeleted for {sobject} returned no deletedRecords list")
        earliest = _ms(data.get("earliestDateAvailable"))
        ids = [str(r["id"]) for r in rows if isinstance(r, dict) and r.get("id")]
        return DeletedWindow(ids, _ms(data.get("latestDateCovered")), earliest is not None and earliest > start_ms)

    # ------------------------------------------------------------------ removal

    async def _remove(self, sobject: str, ids: list[str], *, listed: bool = False) -> None:
        """``listed``: these are missing from a listing."""
        if not ids:
            return
        # A record restored from the recycle bin since it was deleted is live again; the
        # log still lists the delete. Only ids a normal query no longer returns go.
        ids = await self._still_deleted(sobject, ids, listed=listed)
        if not ids:
            return
        record_type = TRACKED[sobject]
        removed = 0
        if record_type is not None:
            # Files filed under a deleted record: Salesforce drops the record's links. They go before it: with the
            # trash switched off, a file whose record is gone is handed to the record group, and to all who read that.
            for node in await self._records_by(field="externalParentId", values=ids):
                if node.get("recordType") == RecordType.FILE.value:
                    removed += await self._delete(node)
            for node in await self._records_by(field="externalRecordId", values=ids):
                if node.get("recordType") == record_type.value:
                    removed += await self._delete(node)
        elif sobject == "ContentDocument":
            doc_ids = {i[:15] for i in ids}
            for node in await self._file_records():
                if str(node.get("externalRecordId", "")).split("-")[0][:15] in doc_ids and self._may_be_gone(node):
                    removed += await self._delete(node)
        elif sobject == "Account":
            removed += await self._remove_accounts(ids)
        if removed:
            self._logger.info("Removed %d record(s) for %d deleted %s", removed, len(ids), sobject)

    async def _remove_accounts(self, account_ids: Iterable[str]) -> int:
        removed = 0
        wanted = set(account_ids)
        for node in await self._file_records():
            # Only files attached to the account itself: a file under one of its deals sits in
            # the same group and goes (or moves) with that deal.
            if node.get("externalGroupId") in wanted and not node.get("externalParentId"):
                removed += await self._delete(node)
        # The account's deals, cases and tasks are deleted (or moved) on their own; the
        # group goes once nothing is left in it.
        held = [account_id for account_id in wanted if not await self._delete_group_if_empty(account_id)]
        if held:
            await self._hold(held)
        return removed

    async def _delete_group_if_empty(self, account_id: str) -> bool:
        if await self._group_has_records(account_id):
            return False
        await self._processor.on_record_group_deleted(account_id, self._connector_id)
        return True

    async def _hold(self, account_ids: list[str]) -> None:
        """A deleted account whose group still has live records: tried again every run."""
        point = await self._sync_point.read_sync_point(HELD_ACCOUNT_GROUPS_KEY) or {}
        held = sorted(set(point.get("accountIds") or []) | set(account_ids))
        await self._sync_point.update_sync_point(HELD_ACCOUNT_GROUPS_KEY, {"accountIds": held})

    async def release_held_account_groups(self) -> None:
        """Delete the group of a held account once its last live record has gone. An account
        restored since is live again, so it leaves the list and keeps its group."""
        point = await self._sync_point.read_sync_point(HELD_ACCOUNT_GROUPS_KEY) or {}
        held = point.get("accountIds") or []
        if not held:
            return
        still_held = [
            account_id for account_id in await self._still_deleted("Account", held)
            if not await self._delete_group_if_empty(account_id)
        ]
        await self._sync_point.update_sync_point(HELD_ACCOUNT_GROUPS_KEY, {"accountIds": still_held})

    async def _reconcile(self, sobject: str) -> None:
        live: set[str] = set()
        soql, query_all = _live_ids_query(sobject)
        async for page in self._list_ids(soql, query_all=query_all):
            live.update(str(r["Id"])[:15] for r in page if r.get("Id"))
        record_type = TRACKED[sobject]
        gone: list[str] = []
        if record_type is not None:
            for node in await self._records_of_type(record_type):
                ext = str(node.get("externalRecordId") or "")
                if ext and ext[:15] not in live:
                    gone.append(ext)
        elif sobject == "ContentDocument":
            for node in await self._file_records():
                doc = str(node.get("externalRecordId") or "").split("-")[0]
                if doc and doc[:15] not in live and self._may_be_gone(node):
                    gone.append(doc)
        elif sobject == "Account":
            async with self._store.transaction() as tx_store:
                groups = await tx_store.get_nodes_by_field_in(
                    collection=CollectionNames.RECORD_GROUPS.value, field="connectorId",
                    values=[self._connector_id],
                    raise_on_error=True,
                )
            gone = [g["externalGroupId"] for g in groups or []
                    if g.get("groupType") == RecordGroupType.SALESFORCE_ORG.value
                    and g.get("externalGroupId") and str(g["externalGroupId"])[:15] not in live]
        await self._remove(sobject, sorted(set(gone)), listed=True)

    def _may_be_gone(self, copy: dict[str, Any]) -> bool:
        """Not a file on a record whose links were read. Salesforce lists only files the connected user may open, so one
        that is missing from its list need not be deleted."""
        return not self._links_read or "-" not in str(copy.get("externalRecordId") or "")

    async def _still_deleted(self, sobject: str, ids: list[str], *, listed: bool = False) -> list[str]:
        live: set[str] = set()
        valid = [i for i in dict.fromkeys(ids) if _SF_ID.match(i)]
        for start in range(0, len(valid), _IN_BATCH):
            batch = valid[start:start + _IN_BATCH]
            soql, query_all = _live_ids_query(sobject, "Id IN ('" + "','".join(batch) + "')")
            async for page in self._list_ids(soql, query_all=query_all):
                live.update(str(r["Id"])[:15] for r in page if r.get("Id"))
        deleted = [i for i in valid if i[:15] not in live]
        if deleted and self._before_removal is not None:
            await self._before_removal(sobject, deleted, listed=listed)
        return deleted

    # ------------------------------------------------------------------ graph reads

    async def _records_by(self, *, field: str, values: list[str]) -> list[dict[str, Any]]:
        async with self._store.transaction() as tx_store:
            nodes = await tx_store.get_nodes_by_field_in(
                collection=CollectionNames.RECORDS.value, field=field, values=values,
                raise_on_error=True,
            )
        return [n for n in nodes or [] if n.get("connectorId") == self._connector_id]

    async def _records_of_type(self, record_type: RecordType) -> list[dict[str, Any]]:
        async with self._store.transaction() as tx_store:
            nodes = await tx_store.get_nodes_by_field_in(
                collection=CollectionNames.RECORDS.value, field="recordType", values=[record_type.value],
                raise_on_error=True,
            )
        return [n for n in nodes or [] if n.get("connectorId") == self._connector_id]

    async def _file_records(self) -> list[dict[str, Any]]:
        return await self._records_of_type(RecordType.FILE)

    async def _group_has_records(self, external_group_id: str) -> bool:
        """A record in the trash does not hold the group up: the platform keeps a deleted
        group while its trashed records need it, and purges it after them."""
        return any(n.get("externalGroupId") == external_group_id and not n.get("isDeleted")
                   for n in await self._records_by(field="externalGroupId", values=[external_group_id]))

    async def _delete(self, node: dict[str, Any]) -> int:
        record_id = node.get("id") or node.get("_key")
        if not record_id or node.get("isDeleted"):
            return 0
        await self._processor.on_record_deleted(record_id=record_id)
        return 1


def _live_ids_query(sobject: str, condition: str = "") -> tuple[str, bool]:
    """(SOQL listing ids of live records, whether to send it to queryAll). Tasks go through
    queryAll: a normal query leaves out archived activities, which are live."""
    if sobject == "Task":
        where = " AND ".join(c for c in ("IsDeleted = false", condition) if c)
        return f"SELECT Id FROM Task WHERE {where}", True
    return f"SELECT Id FROM {sobject}" + (f" WHERE {condition}" if condition else ""), False


def _iso(epoch_ms: int) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(int(epoch_ms) // 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _ms(value: object) -> Optional[int]:
    if not isinstance(value, str) or not value:
        return None
    try:
        return parse_timestamp(value.replace("+0000", "+00:00"))
    except Exception:
        return None


__all__ = ["SalesforceDeletions", "DeletionReadError", "DeletionStart", "TRACKED", "WentOutOfSight"]
