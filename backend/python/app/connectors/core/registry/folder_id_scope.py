"""Which folders a sync covers, by folder ID.

Built from a ``folder_ids`` sync filter: In syncs only the chosen folders, Not in
every folder but them. It is for sources whose folder IDs are not paths: an ID
survives a rename or a move, and the path of one folder can differ for each person
who sees it. The storage connectors match typed paths instead (``folder_scope``).

An item is placed by its ``Ancestry``: its own ID when it is a folder, and the IDs
of the folders above it. Only the connector can work those out, so a connector
opts in with ``FolderIdScoped`` and its own ``folder_ancestry``; the outcome, the
reindex check and the removal of what the filter leaves out are shared.

A walk or a change feed asks ``outcome`` what to fetch and write, and never deletes
on its answer. Stored records leave only through the removal code
(``remove_contents_first``): once per change of the filter, a whole pass
(``remove_records_outside_folder_scope``); for a record found out of scope where it
now is, a move, that record with what is stored under it
(``remove_records_found_outside``); and the reindex check. Nothing goes while a
chosen folder is missing, never a record before what is stored in it, and with the
count. Deleting a folder on its own re-points what is still in it at the folder
above, out of the folder that excluded it; and an Include filter whose chosen ID
is mistyped would make every item an outcome to delete.

The scope fails closed: an item whose folders are not all known is never taken as
in scope, and never removed either (``ScopeOutcome.UNKNOWN``).
"""

from __future__ import annotations

import functools
import json
import logging
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple

from app.config.configuration_service import ConfigConflict
from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterOperator,
    FilterSettingsUnavailableError,
    SyncFilterCheck,
    SyncFilterKey,
)
from app.utils import error_class
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from app.config.configuration_service import ConfigurationService
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
    from app.models.entities import Record

    # Each record's place by record id; a record left out, or given None, cannot be placed now.
    AncestryLookup = Callable[[Sequence[Record]], Awaitable[Mapping[str, "Ancestry | None"]]]

_PAGE_SIZE = 500


class ScopeOutcome(Enum):
    """What a walk or a change feed does with an item: fetch and write it, or not. Never whether to delete it.

    KEEP, PASS_THROUGH and SKIP mean for a walk what ``folder_scope.FolderRole`` means;
    that enum is not reused because it has no answer for an item that cannot be placed.
    """

    KEEP = "keep"  # in scope: fetch it and write it
    PASS_THROUGH = "pass_through"  # a folder above an included one: write it and its access, not its other files
    SKIP = "skip"  # out of scope: do not fetch it, do not write it; a stored copy is the removal's to delete
    UNKNOWN = "unknown"  # the folders above it are not all known: do not write it, and it is never deleted

    @property
    def in_scope(self) -> bool:
        return self in (ScopeOutcome.KEEP, ScopeOutcome.PASS_THROUGH)


@dataclass(frozen=True)
class Ancestry:
    """Where an item sits: its own ID when it is a folder, and the IDs of the folders above it, nearest first.

    ``complete`` is False when a folder above could not be found: ``parents`` then ends
    at the last one found, and the item is placed only when what is known settles it.
    ``outside_folders``: no folder the filter can name holds it (a SharePoint page), so
    the filter does not apply to it, whatever its operator.
    """

    folder_id: str | None
    parents: tuple[str, ...] = ()
    complete: bool = True
    outside_folders: bool = False


@dataclass(frozen=True)
class FolderIdScope:
    """The folders a ``folder_ids`` filter names, and whether it excludes them.

    ``located`` (Include only) holds each chosen folder the connector found, with the
    folders above it (``locate``). Those folders are PASS_THROUGH: kept, so access
    granted on them still reaches the chosen folder, but not their other files.
    """

    folder_ids: frozenset[str] = frozenset()
    exclude: bool = False
    located: tuple[tuple[str, tuple[str, ...]], ...] = ()

    _above_chosen: frozenset[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_above_chosen", frozenset(p for _, parents in self.located for p in parents))

    @classmethod
    def from_filters(
        cls, sync_filters: FilterCollection | None, key: str = SyncFilterKey.FOLDER_IDS.value,
    ) -> FolderIdScope:
        """The scope of the ``key`` filter; every folder when it is unset or empty, whatever its operator."""
        chosen = sync_filters.get(key) if sync_filters else None
        if chosen is None or chosen.is_empty():
            return cls()
        ids = frozenset(v.strip() for v in chosen.as_list() if isinstance(v, str) and v.strip())
        if not ids:
            return cls()
        return cls(ids, chosen.operator_value == FilterOperator.NOT_IN)

    @property
    def is_everything(self) -> bool:
        return not self.folder_ids

    @property
    def missing(self) -> frozenset[str]:
        """The chosen folders not found yet. Include only: Not in matches a folder by its ID wherever it is met."""
        if self.exclude:
            return frozenset()
        return self.folder_ids - {folder_id for folder_id, _ in self.located}

    def locate(self, found: Mapping[str, Ancestry | None]) -> FolderIdScope:
        """This scope with the chosen folders the connector found at the source, by folder ID.

        A chosen folder left out of ``found``, found as None, or found without every
        folder above it stays missing. A Not in scope needs nothing found.
        """
        if self.exclude or self.is_everything:
            return self
        located = tuple(sorted(
            (folder_id, ancestry.parents) for folder_id, ancestry in found.items()
            if folder_id in self.folder_ids and ancestry is not None and ancestry.complete
        ))
        return replace(self, located=located)

    def located_parent(self, folder_id: str) -> tuple[bool, str | None]:
        """(known, parent): the folder ``folder_id`` sits right under, as ``locate`` found it, for a chosen folder found
        or a folder above one (None at the root). Not known for any other folder."""
        for chosen, parents in self.located:
            chain = (chosen, *parents)
            if folder_id in chain:
                at = chain.index(folder_id)
                return True, chain[at + 1] if at + 1 < len(chain) else None
        return False, None

    def outcome(self, ancestry: Ancestry) -> ScopeOutcome:
        """KEEP, PASS_THROUGH, SKIP or UNKNOWN for an item placed at ``ancestry``.

        A chosen folder known to be above the item, or the item itself, settles it. Else
        only a complete ``ancestry`` does; and under In a folder stays UNKNOWN while a
        chosen folder is missing, as it may lead to that one. While one is missing, a
        file outside the folders found is still SKIP: it is not written, and nothing
        is deleted then (the removal holds).
        """
        if self.is_everything or ancestry.outside_folders:
            return ScopeOutcome.KEEP
        own = ancestry.folder_id
        chosen = (own is not None and own in self.folder_ids) or any(p in self.folder_ids for p in ancestry.parents)
        if self.exclude:
            if chosen:
                return ScopeOutcome.SKIP
            return ScopeOutcome.KEEP if ancestry.complete else ScopeOutcome.UNKNOWN
        if chosen:
            return ScopeOutcome.KEEP
        if own is not None and own in self._above_chosen:
            return ScopeOutcome.PASS_THROUGH
        if not ancestry.complete or (own is not None and self.missing):
            return ScopeOutcome.UNKNOWN
        return ScopeOutcome.SKIP

    def key(self) -> str:
        """A stable string for what the filter means: the folders and the operator, in any order or repetition.

        Where the chosen folders were found is not part of it.
        """
        return json.dumps({"exclude": self.exclude, "folders": sorted(self.folder_ids)})


def check_records(
    scope: FolderIdScope, records: Sequence[Record], ancestries: Mapping[str, Ancestry | None],
) -> SyncFilterCheck:
    """``scope``'s answer for records about to be reindexed: SKIP is outside, UNKNOWN unsure.

    A record with no ancestry in ``ancestries`` cannot be placed, so it is unsure.
    """
    outside: set[str] = set()
    unsure: set[str] = set()
    for record in records:
        ancestry = ancestries.get(record.id)
        outcome = scope.outcome(ancestry) if ancestry is not None else ScopeOutcome.UNKNOWN
        if outcome is ScopeOutcome.SKIP:
            outside.add(record.id)
        elif outcome is ScopeOutcome.UNKNOWN:
            unsure.add(record.id)
    return SyncFilterCheck(frozenset(outside), frozenset(unsure))


class ScopeRemoval(NamedTuple):
    """What one removal did.

    Not ``complete``: records the filter leaves out may still be stored, so the removal
    has to run again. The whole pass does on the next sync by itself. For records found
    out of scope the caller reports them again: it keeps its change cursor where it was.
    """

    removed: int = 0
    failed: int = 0  # deletes or reads that failed, and records still holding others
    unknown: int = 0  # records that could not be placed: kept
    held: bool = False  # a chosen folder was not found: nothing was removed

    @property
    def complete(self) -> bool:
        return not (self.held or self.failed or self.unknown)


class Removed(NamedTuple):
    """What ``remove_contents_first`` did with the records it was given."""

    removed: int = 0
    kept_back: int = 0  # something is still stored under them: left for a later pass
    failed: int = 0  # their delete, or the read of what is under them, failed


def _log_failed_removal(logger: logging.Logger, record: Record, e: Exception) -> None:
    error_class.log_failure(
        logger, "folder_scope.remove_failed", e, level=logging.WARNING, include_error_text=False, record_id=record.id,
    )


async def _delete(processor: DataSourceEntitiesProcessor, record: Record, logger: logging.Logger) -> bool:
    try:
        await processor.on_record_deleted(record.id)
        return True
    except Exception as e:  # one failed delete must not stop the rest
        _log_failed_removal(logger, record, e)
        return False


async def _contents_first(
    processor: DataSourceEntitiesProcessor, connector_id: str, records: Sequence[Record], logger: logging.Logger,
) -> tuple[int, int, list[Record]]:
    """``remove_contents_first``, giving back what it kept: (removed, failed, kept back)."""
    removed = failed = 0
    pending = list(records)
    while pending:
        kept: list[Record] = []
        for record in pending:
            try:
                holds_records = bool(await processor.get_records_by_parent(connector_id, record.external_record_id))
            except Exception as e:  # one failed read must not stop the rest
                _log_failed_removal(logger, record, e)
                failed += 1
                continue
            if holds_records:
                kept.append(record)
            elif await _delete(processor, record, logger):
                removed += 1
            else:
                failed += 1
        if len(kept) == len(pending):
            break
        pending = kept
    return removed, failed, pending


async def remove_contents_first(
    processor: DataSourceEntitiesProcessor, connector_id: str, records: Sequence[Record], logger: logging.Logger,
) -> Removed:
    """Delete these stored records, each only once nothing is stored under it. With soft delete on they go to the trash.

    Deleting a record re-points what is still under it at the record above, out of the
    folder that excluded it; with soft delete it is left under a record in the trash,
    where it can no longer be placed. That holds for any record that holds others, a
    folder or not (a list holds its items). So a record with anything under it is kept
    back. Passes repeat while one removes something, so a record this call empties
    goes too; contents before what holds them, innermost first, need one pass. A
    failed delete or read is counted and leaves that record.
    """
    removed, failed, kept = await _contents_first(processor, connector_id, records, logger)
    return Removed(removed, len(kept), failed)


async def remove_records_outside(
    processor: DataSourceEntitiesProcessor,
    connector_id: str,
    scope: FolderIdScope,
    folder_ancestry: AncestryLookup,
    logger: logging.Logger,
) -> ScopeRemoval:
    """Delete this connector's stored records that ``scope`` leaves out (SKIP). With soft delete on they go to the trash.

    Nothing is deleted while a chosen folder is missing: the folders above it cannot
    be told from the rest. Every delete goes through ``remove_contents_first``, so a
    record that holds others, a folder or not, goes only once nothing is stored under
    it: other records page by page, folders and what was kept back last, innermost
    first. A failed read of a page or of ``folder_ancestry`` raises, before anything
    more is deleted.
    """
    if scope.is_everything:
        return ScopeRemoval()
    if scope.missing:
        return ScopeRemoval(held=True)
    removed = failed = unknown = 0
    later: list[tuple[int, Record]] = []
    after_key: str | None = None
    while True:
        page = await processor.get_records_by_status(
            connector_id=connector_id, status_filters=None, limit=_PAGE_SIZE, after_key=after_key,
        )
        if not page:
            break
        ancestries = await folder_ancestry(page)
        now: list[tuple[int, Record]] = []
        for record in page:
            ancestry = ancestries.get(record.id)
            outcome = scope.outcome(ancestry) if ancestry is not None else ScopeOutcome.UNKNOWN
            if outcome is ScopeOutcome.UNKNOWN:
                unknown += 1
            elif outcome is ScopeOutcome.SKIP:
                (later if ancestry.folder_id is not None else now).append((len(ancestry.parents), record))
        page_removed, page_failed, kept = await _contents_first(
            processor, connector_id, [record for _, record in now], logger,
        )
        removed, failed = removed + page_removed, failed + page_failed
        depth = {record.id: d for d, record in now}
        later.extend((depth[record.id], record) for record in kept)
        if len(page) < _PAGE_SIZE:
            break
        after_key = page[-1].id

    innermost_first = [record for _, record in sorted(later, key=lambda item: item[0], reverse=True)]
    done = await remove_contents_first(processor, connector_id, innermost_first, logger)
    return ScopeRemoval(removed + done.removed, failed + done.failed + done.kept_back, unknown)


async def remove_found_outside(
    processor: DataSourceEntitiesProcessor,
    connector_id: str,
    scope: FolderIdScope,
    found: Sequence[tuple[Record, Ancestry]],
    folder_ancestry: AncestryLookup,
    logger: logging.Logger,
) -> ScopeRemoval:
    """Delete stored records a walk or a change feed found out of scope where they now are, each with what is
    stored under it: a file or folder moved into an excluded folder, or out of the chosen ones.

    A folder found above a chosen one (PASS_THROUGH, under In) stays, but what it holds is placed below it too, and
    what is now out of scope goes: it may have been in scope only through the folder it left. What is below a record
    found in scope is not read.

    ``found`` pairs a record with its place as just read at the source. Where a record
    is now decides, not its stored parents: a moved record names its old parent until it
    is written again. A record found more than once is where it was found last. Only its
    external ID is used: the stored copy is looked up by it and is the one deleted, so a
    record the feed mapped anew, with a new id, still removes it; one not stored is
    passed over. A record found in scope, or where it cannot be placed, is kept, and so
    is a stored folder that still holds it. What is stored under a record found out of
    scope is placed below that place, as a folder moves with its contents;
    ``folder_ancestry`` only says which of those records are folders, and with what ID.
    Under Not in the excluded folder named in a place is definite, so nothing else has
    to be found; under In nothing is deleted while a chosen folder is missing. The
    lookups and the subtree are read before anything is deleted, and a failed read
    there raises; the deletes go through ``remove_contents_first``.
    """
    if scope.is_everything or not found:
        return ScopeRemoval()
    if scope.missing:
        return ScopeRemoval(held=True)
    now = {record.external_record_id: place for record, place in found}
    doomed: list[tuple[int, Record]] = []
    unknown = 0
    seen: set[str] = set()
    level: list[tuple[Record, Ancestry]] = []
    for external_id, place in now.items():
        # A record mapped from the source can carry a new id, and the processor deletes
        # an id it does not store without a word under soft delete.
        stored = await processor.get_record_by_external_id(connector_id, external_id, raise_on_error=True)
        if stored is None:
            continue
        outcome = scope.outcome(place)
        if outcome in (ScopeOutcome.SKIP, ScopeOutcome.PASS_THROUGH):
            # A folder above a chosen one stays, but what else it holds may be out of scope where it now is.
            level.append((stored, place))
            continue
        # Still stored under the folder it left until the move is written: met there, it
        # is passed over, and that folder is kept back while it holds it.
        seen.add(stored.id)
        if outcome is ScopeOutcome.UNKNOWN:
            unknown += 1
    depth = 0
    while level:
        below: list[tuple[Record, Ancestry]] = []
        for record, place in level:
            if record.id in seen:
                continue
            seen.add(record.id)
            outcome = scope.outcome(place)
            if outcome is ScopeOutcome.SKIP:
                doomed.append((depth, record))
            elif outcome is ScopeOutcome.KEEP:
                # Under In all below a kept record is kept; under Not in none is met below a record found out of scope.
                continue
            elif outcome is ScopeOutcome.UNKNOWN:
                # Under a folder found without every folder above it: kept, and the removal is not complete. Nothing
                # below it is out of scope for sure either.
                unknown += 1
                continue
            children = await processor.get_records_by_parent(connector_id, record.external_record_id)
            if not children:
                continue
            placed = await folder_ancestry(children)
            above = (*((place.folder_id,) if place.folder_id is not None else ()), *place.parents)
            for child in children:
                if child.id in seen:
                    continue
                own = placed.get(child.id)
                if own is None:
                    unknown += 1
                    seen.add(child.id)
                    continue
                below.append((child, Ancestry(own.folder_id, above, place.complete)))
        level = below
        depth += 1
    innermost_first = [record for _, record in sorted(doomed, key=lambda item: item[0], reverse=True)]
    done = await remove_contents_first(processor, connector_id, innermost_first, logger)
    return ScopeRemoval(done.removed, done.failed + done.kept_back, unknown)


def _applied_path(connector_id: str, filter_key: str) -> str:
    # In KV, not a sync point: a platform full run deletes every sync point, and the
    # removal is owed when the filter changed, not on every full run.
    return f"/services/connectors/{connector_id}/folder_id_scope/{filter_key}"


async def _read_applied(config_service: ConfigurationService, connector_id: str, filter_key: str) -> str | None:
    try:
        state = await config_service.get_config(
            _applied_path(connector_id, filter_key), use_cache=False, keep_in_cache=False, raise_on_error=True,
        )
    except Exception as e:
        raise FilterSettingsUnavailableError(
            f"Which folder filter connector {connector_id} last applied could not be read"
        ) from e
    return state.get("applied") if isinstance(state, dict) else None


async def scope_applied(
    config_service: ConfigurationService, connector_id: str, scope: FolderIdScope, *,
    filter_key: str = SyncFilterKey.FOLDER_IDS.value,
) -> bool:
    """Whether a sync applied ``scope``: it found every chosen folder and removed what the filter leaves out.

    Raises FilterSettingsUnavailableError when that cannot be read.
    """
    return await _read_applied(config_service, connector_id, filter_key) == scope.key()


async def forget_applied_scope(
    config_service: ConfigurationService, connector_id: str, *, filter_key: str = SyncFilterKey.FOLDER_IDS.value,
) -> None:
    """Clear the mark of the filter a sync last applied, so the next complete pass applies the filter again.

    For a sync that writes records without applying its filter (a connector that holds it while
    a chosen folder cannot be checked): a record it writes where the filter leaves it out would
    otherwise stay, as no pass would run for a filter marked applied. Call it before the sync
    writes anything. Raises FilterSettingsUnavailableError when the mark cannot be read or cleared.
    """
    if await _read_applied(config_service, connector_id, filter_key) is None:
        return
    if not await _saved(config_service, _applied_path(connector_id, filter_key), {"applied": None}):
        raise FilterSettingsUnavailableError(
            f"The folder filter connector {connector_id} last applied could not be cleared"
        )


async def apply_scope(
    config_service: ConfigurationService,
    processor: DataSourceEntitiesProcessor,
    connector_id: str,
    scope: FolderIdScope,
    folder_ancestry: AncestryLookup,
    logger: logging.Logger,
    *,
    filter_key: str = SyncFilterKey.FOLDER_IDS.value,
) -> ScopeRemoval | None:
    """``remove_records_outside`` once for each change of the filter; None when this scope is already applied.

    The applied ``scope.key()`` is kept in KV and written only after a complete pass,
    so a held or failed pass is tried again on the next run. When the filter changed,
    the old key is cleared before anything else: a sync under the new scope then never
    leaves the old key standing for a later return to that scope to trust. A failed
    read or clear raises FilterSettingsUnavailableError, so the sync stops rather than
    write records without knowing which scope they follow.
    """
    path = _applied_path(connector_id, filter_key)
    key = scope.key()
    applied = await _read_applied(config_service, connector_id, filter_key)
    if applied == key:
        return None
    if applied is not None and not await _saved(config_service, path, {"applied": None}):
        raise FilterSettingsUnavailableError(
            f"The folder filter connector {connector_id} last applied could not be cleared"
        )
    result = await remove_records_outside(processor, connector_id, scope, folder_ancestry, logger)
    if result != ScopeRemoval():
        log_event(
            logger, "folder_scope.removal", level=logging.INFO if result.complete else logging.WARNING,
            connector_id=connector_id, removed=result.removed, failed=result.failed, unknown=result.unknown,
            held=result.held, missing_folders=len(scope.missing),
        )
    if result.complete and not await _saved(config_service, path, {"applied": key}):
        # The cleared key stays: the next run removes again and finds nothing left.
        log_event(logger, "folder_scope.applied_not_saved", level=logging.WARNING, connector_id=connector_id)
    return result


_GUARDS_COVERAGE = "_folder_scope_guards_coverage"


def _not_complete_while_missing(coverage: Callable[[FolderIdScoped], FullSyncCoverage]) -> Callable[[FolderIdScoped], FullSyncCoverage]:
    @functools.wraps(coverage)
    def full_sync_coverage(self: FolderIdScoped) -> FullSyncCoverage:
        reported = coverage(self)
        scope = self._folder_scope_used
        if scope is not None and scope.missing and reported.complete:
            # Nothing outside the chosen folders found was written: unlinking what the run did
            # not write would cut every record there off from everyone (a mistyped chosen ID).
            return replace(reported, complete=False)
        return reported

    setattr(full_sync_coverage, _GUARDS_COVERAGE, True)
    return full_sync_coverage


class FolderIdScoped:
    """For a connector with a folder-ID filter: it gives ``folder_ancestry``, and gets the
    reindex check (``BaseConnector.records_outside_sync_filters``), the removal, and a
    full sync coverage that is not complete while a chosen folder is missing.

    Its walk or change feed only asks ``folder_scope(...).outcome`` what to fetch and
    write; it deletes nothing on the answer. Two calls delete: once per change of the
    filter ``remove_records_outside_folder_scope``, and for a stored record found out of
    scope where it now is, ``remove_records_found_outside``. The order of the bases does
    not matter.

    Under In, locate the scope each run (``FolderIdScope.locate``) before the walk asks
    it anything: the folders above a chosen one are PASS_THROUGH only once it is found.
    """

    folder_scope_filter: ClassVar[str] = SyncFilterKey.FOLDER_IDS.value
    # The scope the last sync passed to a removal: located, under In.
    _folder_scope_used: FolderIdScope | None = None

    config_service: ConfigurationService
    data_entities_processor: DataSourceEntitiesProcessor
    connector_id: str
    logger: logging.Logger

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        from app.connectors.core.base.connector.connector_service import BaseConnector

        if cls.records_outside_sync_filters is BaseConnector.records_outside_sync_filters:
            # Listed after BaseConnector, whose check checks nothing: it would win the lookup,
            # and no reindex would ask this connector which records its filter leaves out.
            cls.records_outside_sync_filters = FolderIdScoped.records_outside_sync_filters
        coverage = getattr(cls, "full_sync_coverage", None)
        if coverage is not None and not getattr(coverage, _GUARDS_COVERAGE, False):
            # Wrapped whatever the class says, so a connector that forgets the rule still has it.
            cls.full_sync_coverage = _not_complete_while_missing(coverage)

    async def folder_ancestry(self, records: Sequence[Record]) -> Mapping[str, Ancestry | None]:
        """Each stored record's place among the folders, by record id.

        In the filter's IDs: ``folder_id`` is the record's own when it is a folder, and
        ``parents`` the folders above it, nearest first. A record left out, or given
        None, cannot be placed now: it is neither reindexed nor removed.
        """
        raise NotImplementedError(f"{type(self).__name__} has a folder filter but does not place its records")

    def folder_scope(self, sync_filters: FilterCollection | None) -> FolderIdScope:
        return FolderIdScope.from_filters(sync_filters, self.folder_scope_filter)

    async def records_outside_sync_filters(
        self, records: list[Record], sync_filters: FilterCollection,
    ) -> SyncFilterCheck:
        """Out of the folder filter (SKIP) is outside; a record that cannot be placed is unsure.

        The scope is not located here, so under In a folder outside the chosen ones is
        unsure, not outside: it may lead to one. And under In nothing is outside until a
        sync found every chosen folder and applied the filter (``scope_applied``): a
        chosen folder that is never found, such as a mistyped ID, would otherwise put
        every record outside the filter. Until then those records are unsure.
        """
        scope = self.folder_scope(sync_filters)
        if scope.is_everything:
            return SyncFilterCheck()
        check = check_records(scope, records, await self.folder_ancestry(records))
        if scope.exclude or not check.outside or await scope_applied(
            self.config_service, self.connector_id, scope, filter_key=self.folder_scope_filter,
        ):
            return check
        return SyncFilterCheck(unsure=check.unsure | check.outside)

    async def remove_records_outside_folder_scope(self, scope: FolderIdScope) -> ScopeRemoval | None:
        """``apply_scope`` for this connector, once each sync; under In, ``scope`` is the located one.

        Tell the admin the counts. While ``scope.missing`` is not empty this run's full
        sync coverage is reported as not complete, so the platform unlinks nothing the
        run did not write: nothing outside the folders found was written.
        """
        self._folder_scope_used = scope
        return await apply_scope(
            self.config_service, self.data_entities_processor, self.connector_id, scope,
            self.folder_ancestry, self.logger, filter_key=self.folder_scope_filter,
        )

    async def remove_records_found_outside(
        self, scope: FolderIdScope, found: Sequence[tuple[Record, Ancestry]],
    ) -> ScopeRemoval:
        """``remove_found_outside`` for this connector: stored records a walk or a change
        feed found out of scope where they now are, with what is stored under them.

        A file or folder moved into an excluded folder, or out of the chosen ones, after
        the filter was applied: no whole pass will meet it again. Report a moved folder
        whatever its outcome: one still in scope as it holds a chosen folder (PASS_THROUGH)
        may hold records that were in scope only through the folder it left. Write the moves
        in scope first, so the folders they left no longer hold them; then pair each moved
        record with its place as just read. A moved record that is SKIP is not written again
        (the rule that re-sends a moved record does not apply to it). When the result is not
        ``complete``, do not move the change cursor past these changes: the source reports
        them again on the next run, and what is left goes then. Tell the admin the counts.
        """
        self._folder_scope_used = scope
        result = await remove_found_outside(
            self.data_entities_processor, self.connector_id, scope, found, self.folder_ancestry, self.logger,
        )
        if result != ScopeRemoval():
            log_event(
                self.logger, "folder_scope.found_outside_removed",
                level=logging.INFO if result.complete else logging.WARNING,
                connector_id=self.connector_id, removed=result.removed, failed=result.failed,
                unknown=result.unknown, held=result.held,
            )
        return result


async def _saved(config_service: ConfigurationService, path: str, value: dict[str, Any]) -> bool:
    """Whether ``value`` was written to ``path``. A store that could not take it, a write that kept losing to another
    writer, or a stored mark that cannot be read (so is not replaced) is a write that did not happen: a mark that cannot
    be cleared stops the sync (``FilterSettingsUnavailableError``), and an applied mark not saved is applied again by
    the next run."""
    try:
        return await config_service.update_config(path, lambda _current: value, keep_in_cache=False)
    except (ConnectionError, ConfigConflict, SecretUnavailable):
        return False
