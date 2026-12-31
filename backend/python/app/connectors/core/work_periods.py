"""Releases and iterations as records: one record per version, milestone, sprint or cycle.

A connector lists them from the source (a Jira project's versions, a GitHub
repository's milestones, a Linear team's cycles) and hands them here as
``WorkPeriod`` values. Each becomes a RELEASE or ITERATION record, stored on the
projects node like a project, in the container the source keeps it in. It
inherits that container's audience exactly as the container's tickets do, so it
is never written with grants of its own, never as a record group and never as
a parent: a ticket keeps naming its releases and iterations in its own lists.

A save re-writes only what changed. The fingerprint of a period's fields is its
revision id, so an unchanged period costs one graph read and no write. A full
sync writes it anyway, without a new version or an index event: an earlier full
sync that did not reach its container (one a filter left out then) unlinked it,
and only a write puts its container and inheritance edges back.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import uuid4

from fastapi.responses import StreamingResponse

from app.config.constants.arangodb import MimeTypes, OriginTypes, ProgressStatus
from app.models.blocks import BlockGroup, BlocksContainer, DataFormat, GroupType
from app.models.entities import ProjectRecord, Record, RecordGroupType, RecordType
from app.models.work_state import StateCategory
from app.utils.time_conversion import format_day_for_llm
from harness_core.contracts.canonical_json import canonical_digest

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.config.constants.arangodb import Connectors
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.connectors.core.base.sync_point.sync_point import SyncPoint

WORK_PERIOD_TYPES: frozenset[RecordType] = frozenset({RecordType.RELEASE, RecordType.ITERATION})

# Statuses as connectors store them: a version's or milestone's, then a sprint's or cycle's.
RELEASED, UNRELEASED, ARCHIVED = "Released", "Unreleased", "Archived"
ACTIVE, FUTURE, CLOSED = "active", "future", "closed"

_CATEGORY_BY_STATUS: dict[str, StateCategory] = {
    "released": StateCategory.DONE,
    "closed": StateCategory.DONE,
    "completed": StateCategory.DONE,
    "active": StateCategory.IN_PROGRESS,
    "started": StateCategory.IN_PROGRESS,
    "unreleased": StateCategory.NOT_STARTED,
    "future": StateCategory.NOT_STARTED,
}


def work_period_state_category(status: str | None, *, released: bool = False) -> StateCategory | None:
    """Where a release or iteration stands. An archived one is done when it had
    shipped, else cancelled: it was dropped unreleased."""
    key = (status or "").strip().lower()
    if key == "archived":
        return StateCategory.DONE if released else StateCategory.CANCELLED
    return _CATEGORY_BY_STATUS.get(key)


@dataclass(frozen=True)
class WorkPeriod:
    """One release or iteration as the source lists it. Dates are epoch ms; a
    date the source gives without a time of day is midnight UTC."""

    external_id: str
    record_type: RecordType
    name: str
    status: str | None = None
    state_category: StateCategory | None = None
    start_date: int | None = None
    target_date: int | None = None
    completed_at: int | None = None
    weburl: str | None = None
    source_created_at: int | None = None
    source_updated_at: int | None = None

    def __post_init__(self) -> None:
        if self.record_type not in WORK_PERIOD_TYPES:
            raise ValueError(f"A work period is a RELEASE or an ITERATION, not {self.record_type}")

    def fingerprint(self) -> str:
        """Changes exactly when a stored field would."""
        fields = {
            "type": self.record_type.value, "name": self.name, "status": self.status,
            "category": self.state_category.value if self.state_category else None,
            "start": self.start_date, "target": self.target_date, "completed": self.completed_at,
            "url": self.weburl,
        }
        return canonical_digest(fields)


@dataclass
class WorkPeriodSaveStats:
    new: int = 0
    updated: int = 0
    unchanged: int = 0


def _record(
    period: WorkPeriod,
    *,
    record_id: str,
    version: int,
    org_id: str,
    connector_name: Connectors,
    connector_id: str,
    group_external_id: str,
    group_type: RecordGroupType,
) -> ProjectRecord:
    return ProjectRecord(
        id=record_id,
        org_id=org_id,
        record_name=period.name,
        record_type=period.record_type,
        external_record_id=period.external_id,
        external_revision_id=period.fingerprint(),
        version=version,
        origin=OriginTypes.CONNECTOR,
        connector_name=connector_name,
        connector_id=connector_id,
        record_group_type=group_type,
        external_record_group_id=group_external_id,
        mime_type=MimeTypes.BLOCKS.value,
        weburl=period.weburl,
        source_created_at=period.source_created_at,
        source_updated_at=period.source_updated_at,
        inherit_permissions=True,
        preview_renderable=False,
        status=period.status,
        state_category=period.state_category,
        start_date=period.start_date,
        target_date=period.target_date,
        completed_at=period.completed_at,
    )


async def save_work_periods(
    processor: DataSourceEntitiesProcessor,
    periods: Iterable[WorkPeriod],
    *,
    connector_name: Connectors,
    connector_id: str,
    group_external_id: str,
    group_type: RecordGroupType,
    indexing_off: bool = False,
) -> WorkPeriodSaveStats:
    """Write each period as a record in the container ``group_external_id``.

    No grants are passed: the record inherits the container, as its tickets do.
    ``indexing_off`` says the connector's indexing filter leaves the container's
    tickets out: a record written is then AUTO_INDEX_OFF, as they are, so it is
    not searchable until a user indexes it. The save keeps a stored outcome
    (COMPLETED) of an unchanged period, as it does for any record.
    """
    stats = WorkPeriodSaveStats()
    new_records: list[tuple[Record, list]] = []
    by_id: dict[str, WorkPeriod] = {}
    for period in periods:
        by_id.setdefault(period.external_id, period)
    # One read for the container's periods: on an unchanged sync that is all the work there is.
    stored = await processor.get_records_by_external_ids(connector_id, list(by_id))
    relink = processor.full_sync_running(connector_id)
    for period in by_id.values():
        existing = stored.get(period.external_id)
        unchanged = existing is not None and existing.external_revision_id == period.fingerprint() \
            and existing.external_record_group_id == group_external_id
        if unchanged and not relink:
            stats.unchanged += 1
            continue
        record = _record(
            period,
            record_id=existing.id if existing else str(uuid4()),
            version=existing.version + (0 if unchanged else 1) if existing else 0,
            org_id=processor.org_id,
            connector_name=connector_name,
            connector_id=connector_id,
            group_external_id=group_external_id,
            group_type=group_type,
        )
        if indexing_off:
            record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
        if existing is None:
            new_records.append((record, []))
            stats.new += 1
        elif unchanged:
            await processor.on_record_content_update(record, content_changed=False)
            stats.unchanged += 1
        else:
            await processor.on_record_content_update(record)
            stats.updated += 1
    if new_records:
        await processor.on_new_records(new_records)
    return stats


def remembered_work_period_ids(sync_point_data: dict | None) -> set[str]:
    """The ids a listing remembered. Kept as a JSON string: a sync point holds
    primitives only on every graph store."""
    ids = (sync_point_data or {}).get("ids") or "[]"
    return set(json.loads(ids) if isinstance(ids, str) else ids)


async def withdraw_unlisted_work_periods(
    processor: DataSourceEntitiesProcessor,
    sync_point: SyncPoint,
    key: str,
    listed_external_ids: Iterable[str],
    *,
    connector_id: str,
) -> int:
    """After a listing of one container's periods that was read to the end: delete
    the ones the last listing had and this one does not, then remember this one.

    Never call it after a partial or failed listing: what it missed would be
    deleted. The ids live in the sync point ``key`` so no stored record has to
    be scanned; the first run, with none remembered, deletes nothing.
    """
    listed = set(listed_external_ids)
    before = remembered_work_period_ids(await sync_point.read_sync_point(key))
    removed = 0
    for external_id in sorted(before - listed):
        record = await processor.get_record_by_external_id(connector_id, external_id)
        if record is not None and is_work_period(record):
            await processor.on_record_deleted(record.id)
            removed += 1
    await sync_point.update_sync_point(key, {"ids": json.dumps(sorted(listed))})
    return removed


async def keep_stored_work_periods(
    processor: DataSourceEntitiesProcessor,
    sync_point: SyncPoint | None,
    key: str | None,
    *,
    connector_id: str,
    group_external_id: str,
    record_type: RecordType,
) -> None:
    """After a listing that failed, or for periods no listing covers in full (Jira's
    sprints): the container's stored periods of ``record_type`` stay as stored, and
    a full sync in progress must not unlink them for not having written them.

    A full sync starts with the connector's sync points deleted, so the stored
    periods are read from the graph, once per run for the whole connector, not
    from the remembered listing. They are remembered again under ``key``, so the
    next complete listing still withdraws the ones gone from it.

    A failure marks the full sync incomplete (``note_full_sync_gap``) before it
    raises: the periods it did not note would otherwise lose their container and
    inheritance edges in the unlink, whatever the caller does with the error.
    """
    if not processor.full_sync_running(connector_id):
        return
    try:
        stored = (await _stored_work_periods(processor, connector_id, record_type)).get(group_external_id, {})
        if not stored:
            return
        # Read through their container, which the sync writes: a period has no grant of its own.
        processor.note_kept_records(connector_id, sorted(stored.values()), access_read=True)
        if sync_point is not None and key:
            remembered = remembered_work_period_ids(await sync_point.read_sync_point(key))
            if not set(stored) <= remembered:
                await sync_point.update_sync_point(key, {"ids": json.dumps(sorted(remembered | set(stored)))})
    except Exception:
        processor.note_full_sync_gap(connector_id)
        raise


async def _stored_work_periods(
    processor: DataSourceEntitiesProcessor, connector_id: str, record_type: RecordType,
) -> dict[str, dict[str, str]]:
    """``{container external id: {period external id: record id}}`` of the connector's stored
    periods of one type, read once per full sync: a source refusing every container's
    listing must not cost one read of them all per container."""
    memo = processor.full_sync_memo(connector_id)
    memo_key = f"work_periods:{record_type.value}"
    if memo is not None and memo_key in memo:
        return memo[memo_key]  # type: ignore[return-value]
    by_group: dict[str, dict[str, str]] = {}
    for record in await processor.get_records_by_record_type(connector_id, record_type):
        if record.external_record_group_id and record.external_record_id and record.id:
            by_group.setdefault(record.external_record_group_id, {})[record.external_record_id] = record.id
    if memo is not None:
        memo[memo_key] = by_group
    return by_group


def is_work_period(record: Record) -> bool:
    return record.record_type in WORK_PERIOD_TYPES


def work_period_markdown(record: Record) -> str:
    """Its name, status and dates; a base Record (no stored fields read) gives its name only."""
    kind = "Release" if record.record_type == RecordType.RELEASE else "Iteration"
    lines = [f"# {kind}: {record.record_name}"]
    if not isinstance(record, ProjectRecord):
        return lines[0]
    if record.status:
        lines.append(f"Status: {record.status}")
    if record.start_date:
        lines.append(f"Start: {format_day_for_llm(record.start_date, calendar_date=True)}")
    if record.target_date:
        lines.append(f"Target: {format_day_for_llm(record.target_date, calendar_date=True)}")
    if record.completed_at:
        lines.append(f"Completed: {format_day_for_llm(record.completed_at)}")
    return "\n\n".join(lines)


async def stream_work_period(processor: DataSourceEntitiesProcessor, record: Record) -> StreamingResponse:
    """The record's content, built from what is stored: no source call. The
    router hands a base Record, so the stored project fields are read first."""
    typed = record if isinstance(record, ProjectRecord) else await processor.get_typed_record_by_external_id(
        record.connector_id, record.external_record_id,
    )
    if typed is None:
        typed = record
    container = BlocksContainer(block_groups=[BlockGroup(
        index=0,
        name=typed.record_name,
        type=GroupType.TEXT_SECTION,
        format=DataFormat.MARKDOWN,
        data=work_period_markdown(typed),
        weburl=typed.weburl or None,
        requires_processing=True,
    )])
    return StreamingResponse(
        iter([container.model_dump_json().encode("utf-8")]),
        media_type=MimeTypes.BLOCKS.value,
        headers={"Content-Disposition": f'inline; filename="{record.external_record_id}.json"'},
    )


__all__ = [
    "ACTIVE", "ARCHIVED", "CLOSED", "FUTURE", "RELEASED", "UNRELEASED", "WORK_PERIOD_TYPES",
    "WorkPeriod", "WorkPeriodSaveStats", "is_work_period", "save_work_periods", "stream_work_period",
    "keep_stored_work_periods", "remembered_work_period_ids", "withdraw_unlisted_work_periods", "work_period_markdown", "work_period_state_category",
]
