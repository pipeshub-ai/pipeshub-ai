"""A release or iteration is saved once per change, inherits its container and streams its stored fields."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
from app.connectors.core.work_periods import (
    WorkPeriod,
    WorkPeriodSaveStats,
    keep_stored_work_periods,
    remembered_work_period_ids,
    save_work_periods,
    stream_work_period,
    withdraw_unlisted_work_periods,
    work_period_state_category,
)
from app.models.entities import ProjectRecord, Record, RecordGroupType, RecordType
from app.models.work_state import StateCategory


def _processor(stored: dict[str, Record] | None = None) -> MagicMock:
    stored = stored or {}
    processor = MagicMock()
    processor.org_id = "org-1"
    processor.get_record_by_external_id = AsyncMock(side_effect=lambda _c, ext: stored.get(ext))
    processor.get_records_by_external_ids = AsyncMock(
        side_effect=lambda _c, ids: {ext: stored[ext] for ext in ids if ext in stored},
    )
    processor.on_new_records = AsyncMock()
    processor.on_record_content_update = AsyncMock()
    processor.note_kept_records = MagicMock()
    return processor


def _release(**overrides) -> WorkPeriod:
    values = {
        "external_id": "jira-version-10001", "record_type": RecordType.RELEASE, "name": "2.4",
        "status": "Unreleased", "state_category": StateCategory.NOT_STARTED, "target_date": 1_790_812_800_000,
    }
    values.update(overrides)
    return WorkPeriod(**values)


async def _save(processor: MagicMock, *periods: WorkPeriod) -> WorkPeriodSaveStats:
    return await save_work_periods(
        processor, periods, connector_name=Connectors.JIRA, connector_id="conn-1",
        group_external_id="10000", group_type=RecordGroupType.PROJECT,
    )


def _stored(period: WorkPeriod, *, version: int = 0, group: str = "10000") -> Record:
    return Record(
        id="rec-1", org_id="org-1", record_name=period.name, record_type=period.record_type,
        external_record_id=period.external_id, external_revision_id=period.fingerprint(), version=version,
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA, connector_id="conn-1",
        external_record_group_id=group,
    )


@pytest.mark.parametrize(("status", "released", "category"), [
    ("Released", False, StateCategory.DONE),
    ("closed", False, StateCategory.DONE),
    ("completed", False, StateCategory.DONE),
    ("active", False, StateCategory.IN_PROGRESS),
    ("started", False, StateCategory.IN_PROGRESS),
    ("Unreleased", False, StateCategory.NOT_STARTED),
    ("future", False, StateCategory.NOT_STARTED),
    ("Archived", True, StateCategory.DONE),
    ("Archived", False, StateCategory.CANCELLED),
    ("something else", False, None),
    (None, False, None),
])
def test_state_category(status, released, category) -> None:
    assert work_period_state_category(status, released=released) == category


def test_only_releases_and_iterations_are_work_periods() -> None:
    with pytest.raises(ValueError):
        _release(record_type=RecordType.TICKET)


async def test_a_new_period_is_one_record_in_its_container_inheriting_it() -> None:
    processor = _processor()

    stats = await _save(processor, _release(), _release())

    assert (stats.new, stats.updated, stats.unchanged) == (1, 0, 0)
    [(record, grants)] = processor.on_new_records.await_args.args[0]
    assert grants == []
    assert isinstance(record, ProjectRecord)
    assert record.record_type is RecordType.RELEASE
    assert record.inherit_permissions is True
    assert (record.external_record_group_id, record.record_group_type) == ("10000", RecordGroupType.PROJECT)
    assert record.parent_external_record_id is None
    assert (record.status, record.state_category, record.target_date) == (
        "Unreleased", StateCategory.NOT_STARTED, 1_790_812_800_000,
    )
    assert record.version == 0
    assert record.mime_type == MimeTypes.BLOCKS.value


async def test_an_unchanged_period_is_not_written_but_kept_for_the_full_sync() -> None:
    period = _release()
    processor = _processor({period.external_id: _stored(period)})

    stats = await _save(processor, period)

    assert stats.unchanged == 1
    processor.on_new_records.assert_not_awaited()
    processor.on_record_content_update.assert_not_awaited()
    processor.note_kept_records.assert_called_once_with("conn-1", ["rec-1"])


@pytest.mark.parametrize("change", [
    {"status": "Released", "state_category": StateCategory.DONE, "completed_at": 1_790_900_000_000},
    {"name": "2.4.0"},
    {"target_date": 1_791_000_000_000},
])
async def test_a_changed_period_is_rewritten_in_place(change) -> None:
    before = _release()
    processor = _processor({before.external_id: _stored(before, version=3)})

    stats = await _save(processor, _release(**change))

    assert stats.updated == 1
    record = processor.on_record_content_update.await_args.args[0]
    assert (record.id, record.version) == ("rec-1", 4)
    for key, value in change.items():
        assert getattr(record, "record_name" if key == "name" else key) == value


async def test_a_period_moved_to_another_container_is_rewritten() -> None:
    period = _release()
    processor = _processor({period.external_id: _stored(period, group="other")})

    assert (await _save(processor, period)).updated == 1


async def test_it_streams_its_stored_fields_without_a_source_call() -> None:
    period = _release(status="Released", state_category=StateCategory.DONE)
    stored = ProjectRecord(
        id="rec-1", org_id="org-1", record_name="2.4", record_type=RecordType.RELEASE,
        external_record_id=period.external_id, version=0, origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.JIRA, connector_id="conn-1", status="Released",
        target_date=1_790_812_800_000,
    )
    processor = _processor()
    processor.get_typed_record_by_external_id = AsyncMock(return_value=stored)
    base = _stored(period)

    response = await stream_work_period(processor, base)

    assert response.media_type == MimeTypes.BLOCKS.value
    body = b"".join([chunk async for chunk in response.body_iterator])
    [group] = json.loads(body)["block_groups"]
    assert group["data"].startswith("# Release: 2.4")
    assert "Status: Released" in group["data"]
    assert "Target: 2026-10-01" in group["data"]


class _SyncPoint:
    def __init__(self, data: dict | None = None) -> None:
        self.data = data

    async def read_sync_point(self, _key: str) -> dict | None:
        return self.data

    async def update_sync_point(self, _key: str, data: dict) -> None:
        self.data = data


async def test_a_period_gone_from_a_complete_listing_is_deleted_and_the_listing_remembered() -> None:
    gone, kept = _release(external_id="jira-version-1"), _release(external_id="jira-version-2")
    ticket = _stored(_release(external_id="jira-version-3"))
    ticket.record_type = RecordType.TICKET
    processor = _processor({gone.external_id: _stored(gone), kept.external_id: _stored(kept), "jira-version-3": ticket})
    processor.on_record_deleted = AsyncMock()
    sync_point = _SyncPoint({"ids": ["jira-version-1", "jira-version-2", "jira-version-3"]})

    removed = await withdraw_unlisted_work_periods(
        processor, sync_point, "versions/10000", ["jira-version-2", "jira-version-4"], connector_id="conn-1",
    )

    assert removed == 1
    processor.on_record_deleted.assert_awaited_once_with("rec-1")
    assert remembered_work_period_ids(sync_point.data) == {"jira-version-2", "jira-version-4"}
    assert isinstance(sync_point.data["ids"], str), "a sync point holds primitives only"


async def test_the_first_listing_deletes_nothing() -> None:
    processor = _processor()
    processor.on_record_deleted = AsyncMock()
    sync_point = _SyncPoint(None)

    assert await withdraw_unlisted_work_periods(
        processor, sync_point, "k", ["jira-version-1"], connector_id="conn-1",
    ) == 0
    processor.on_record_deleted.assert_not_awaited()
    assert remembered_work_period_ids(sync_point.data) == {"jira-version-1"}


@pytest.mark.parametrize("full_sync", [True, False])
async def test_a_failed_listing_keeps_the_remembered_periods_for_a_full_sync(full_sync: bool) -> None:
    kept = _release(external_id="jira-version-1")
    processor = _processor({kept.external_id: _stored(kept)})
    processor.full_sync_running = MagicMock(return_value=full_sync)
    sync_point = _SyncPoint({"ids": json.dumps(["jira-version-1", "jira-version-gone"])})

    await keep_stored_work_periods(processor, sync_point, "k", connector_id="conn-1")

    if full_sync:
        processor.note_kept_records.assert_called_once_with("conn-1", ["rec-1"])
    else:
        processor.note_kept_records.assert_not_called()


async def test_a_sync_reads_the_stored_periods_of_a_container_in_one_read() -> None:
    periods = [_release(external_id=f"jira-version-{i}", name=f"2.{i}") for i in range(40)]
    processor = _processor({p.external_id: _stored(p) for p in periods[:30]})
    stats = await _save(processor, *periods)
    assert processor.get_records_by_external_ids.await_count == 1
    assert processor.get_records_by_external_ids.await_args.args[1] == [p.external_id for p in periods]
    processor.get_record_by_external_id.assert_not_awaited()
    assert (stats.unchanged, stats.new) == (30, 10)
