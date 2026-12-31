"""Jira versions and sprints become RELEASE and ITERATION records in their project, on Cloud and Data Center.

The payloads are shaped like Jira's answers: GET /rest/api/3/project/{id}/versions
(Cloud) and /rest/api/2/project/{id}/versions (Data Center), and the sprint field
of an issue search, an object list on Cloud and Greenhopper strings on Data Center.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.connectors.core.registry.filters import IndexingFilterKey
from app.connectors.core.work_periods import remembered_work_period_ids
from app.connectors.sources.atlassian.jira.work_fields import WorkFieldIds
from app.connectors.sources.atlassian.jira.work_periods import (
    sprint_external_id,
    version_periods,
    versions_sync_point_key,
)
from app.connectors.sources.atlassian.jira_cloud.connector import JiraConnector
from app.connectors.sources.atlassian.jira_data_center.connector import (
    JiraDataCenterConnector,
)
from app.models.entities import (
    FIELDS_ONLY_RECORD_TYPES,
    ProjectRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
)
from app.models.work_state import StateCategory

PROJECT_ID, PROJECT_KEY = "10000", "KEEL"
SPRINT_FIELD = "customfield_10020"
SITE = "https://acme.atlassian.net"

VERSIONS = [
    {"self": f"{SITE}/rest/api/3/version/10001", "id": "10001", "description": "First GA", "name": "2.3",
     "archived": False, "released": True, "startDate": "2026-08-03", "releaseDate": "2026-09-01",
     "userStartDate": "03/Aug/26", "userReleaseDate": "01/Sep/26", "projectId": 10000},
    {"self": f"{SITE}/rest/api/3/version/10002", "id": "10002", "name": "2.4", "archived": False,
     "released": False, "startDate": "2026-09-02", "releaseDate": "2026-10-01", "overdue": False,
     "userStartDate": "02/Sep/26", "userReleaseDate": "01/Oct/26", "projectId": 10000},
    {"self": f"{SITE}/rest/api/3/version/10003", "id": "10003", "name": "2.2-hotfix", "archived": True,
     "released": True, "releaseDate": "2026-07-15", "userReleaseDate": "15/Jul/26", "projectId": 10000},
    {"self": f"{SITE}/rest/api/3/version/10004", "id": "10004", "name": "Mobile beta", "archived": True,
     "released": False, "projectId": 10000},
]
CLOUD_SPRINTS = [
    {"id": 37, "name": "KEEL Sprint 12", "state": "active", "boardId": 5, "goal": "Ship search",
     "startDate": "2026-09-28T08:00:00.000Z", "endDate": "2026-10-12T08:00:00.000Z"},
    {"id": 36, "name": "KEEL Sprint 11", "state": "closed", "boardId": 5, "goal": "",
     "startDate": "2026-09-14T08:00:00.000Z", "endDate": "2026-09-28T08:00:00.000Z",
     "completeDate": "2026-09-28T09:12:00.000Z"},
]
DC_SPRINTS = [
    "com.atlassian.greenhopper.service.sprint.Sprint@6f1a2b3c[id=11,rapidViewId=2,state=CLOSED,"
    "name=Sprint 11, hardening,startDate=2026-09-01T09:00:00.000+02:00,endDate=2026-09-14T17:00:00.000+02:00,"
    "completeDate=2026-09-15T10:00:00.000+02:00,activatedDate=<null>,sequence=11,goal=,autoStartStop=false]",
    "com.atlassian.greenhopper.service.sprint.Sprint@7a8b9c0d[id=12,rapidViewId=2,state=FUTURE,"
    "name=Sprint 12,startDate=<null>,endDate=<null>,completeDate=<null>,activatedDate=<null>,sequence=12,"
    "goal=Ship search,autoStartStop=false]",
]


def _ms(value: str) -> int:
    moment = datetime.fromisoformat(value)
    return int((moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp() * 1000)


def _resp(status: int = 200, body: object = None) -> MagicMock:
    response = MagicMock()
    response.status = status
    response.headers = {}
    response.json = MagicMock(return_value=body)
    response.text = MagicMock(return_value=json.dumps(body))
    return response


class Store:
    """The processor calls work period saving makes, over an in-memory store."""

    def __init__(self) -> None:
        self.org_id = "org-1"
        self.records: dict[str, Record] = {}
        self.writes: list[Record] = []
        self.deleted: list[str] = []
        self.kept: list[str] = []
        self.full_sync = False
        self.note_full_sync_gap = MagicMock()
        self.get_record_by_external_id = AsyncMock(side_effect=lambda _c, ext: self.records.get(ext))
        self.get_records_by_external_ids = AsyncMock(
            side_effect=lambda _c, ids: {ext: self.records[ext] for ext in ids if ext in self.records},
        )
        self.get_typed_record_by_external_id = AsyncMock(side_effect=lambda _c, ext: self.records.get(ext))
        self.on_new_records = AsyncMock(side_effect=self._new)
        self.on_record_content_update = AsyncMock(side_effect=self._update)
        self.on_record_deleted = AsyncMock(side_effect=self._delete)
        self.memo: dict = {}
        self.get_records_by_record_type = AsyncMock(
            side_effect=lambda _c, record_type: [r for r in self.records.values() if r.record_type == record_type],
        )

    def full_sync_memo(self, _connector_id: str) -> dict | None:
        return self.memo if self.full_sync else None

    async def _new(self, items: list) -> None:
        for record, grants in items:
            assert grants == [], "a work period has no grants of its own"
            self.records[record.external_record_id] = record
            self.writes.append(record)

    async def _update(self, record: Record, *_args, **_kwargs) -> None:
        self.records[record.external_record_id] = record
        self.writes.append(record)

    async def _delete(self, record_id: str) -> None:
        self.deleted.append(record_id)
        self.records = {k: v for k, v in self.records.items() if v.id != record_id}

    def note_kept_records(self, _connector_id: str, ids: list[str], *, access_read: bool = False) -> None:
        self.kept.extend(ids)

    def full_sync_running(self, _connector_id: str) -> bool:
        return self.full_sync

    def periods(self) -> dict[str, ProjectRecord]:
        return {k: v for k, v in self.records.items() if v.record_type in (RecordType.RELEASE, RecordType.ITERATION)}


class SyncPoints:
    def __init__(self) -> None:
        self.data: dict[str, dict] = {}

    async def read_sync_point(self, key: str) -> dict:
        return self.data.get(key, {})

    async def update_sync_point(self, key: str, data: dict) -> None:
        self.data[key] = data

    async def delete_sync_point(self, key: str) -> None:
        self.data.pop(key, None)


def _project() -> RecordGroup:
    return RecordGroup(
        name="Keel", short_name=PROJECT_KEY, external_group_id=PROJECT_ID, connector_name="JIRA",
        connector_id="conn-1", group_type=RecordGroupType.PROJECT,
    )


def _cloud(store: Store) -> tuple[JiraConnector, MagicMock]:
    cs = MagicMock()
    cs.get_config = AsyncMock()
    connector = JiraConnector(logging.getLogger("test.jira.periods"), store, MagicMock(), cs, "conn-1", "team", "u")
    connector.site_url = SITE
    connector.indexing_filters = None
    connector.issues_sync_point = SyncPoints()
    connector._work_field_ids = WorkFieldIds(sprint=(SPRINT_FIELD,))
    datasource = MagicMock()
    datasource.get_project_versions = AsyncMock(return_value=_resp(200, VERSIONS))
    connector._get_fresh_datasource = AsyncMock(return_value=datasource)
    return connector, datasource.get_project_versions


def _dc(store: Store) -> tuple[JiraDataCenterConnector, MagicMock]:
    cs = MagicMock()
    cs.get_config = AsyncMock()
    connector = JiraDataCenterConnector(
        logging.getLogger("test.jira.dc.periods"), store, MagicMock(), cs, "conn-1", "team", "u",
    )
    connector.site_url = "https://jira.acme.com"
    connector.indexing_filters = None
    connector.issues_sync_point = SyncPoints()
    connector._work_field_ids = WorkFieldIds(sprint=(SPRINT_FIELD,))
    datasource = MagicMock()
    datasource.get_project_versions_v2 = AsyncMock(return_value=_resp(200, VERSIONS))
    connector._get_fresh_datasource = AsyncMock(return_value=datasource)
    return connector, datasource.get_project_versions_v2


async def _read_issues(connector, sprints: list) -> None:
    """The issue search page as the sync builds it; the issue's own record is out of scope here."""
    issue = {"id": "20001", "key": "KEEL-7", "fields": {"summary": "Search", SPRINT_FIELD: sprints}}
    if isinstance(connector, JiraConnector):
        connector._learn_parent_levels = AsyncMock()
        connector._build_records_for_issue = AsyncMock(return_value=([], [], True))
        await connector._build_issue_records([issue], PROJECT_ID, [])
    else:
        connector._is_given_up_issue = MagicMock(return_value=True)
        await connector._build_issue_records([issue], PROJECT_ID, [])


class TestVersionPayload:
    def test_every_version_is_a_release_with_its_status_state_category_and_dates(self) -> None:
        periods = {p.external_id: p for p in version_periods(VERSIONS, project_key=PROJECT_KEY, site_url=SITE)}

        assert set(periods) == {"jira-version-10001", "jira-version-10002", "jira-version-10003", "jira-version-10004"}
        shipped, next_up, hotfix, dropped = (periods[f"jira-version-1000{i}"] for i in range(1, 5))
        assert all(p.record_type is RecordType.RELEASE for p in periods.values())
        assert (shipped.name, shipped.status, shipped.state_category) == ("2.3", "Released", StateCategory.DONE)
        assert (shipped.start_date, shipped.target_date, shipped.completed_at) == (
            _ms("2026-08-03"), _ms("2026-09-01"), _ms("2026-09-01"),
        )
        assert shipped.weburl == f"{SITE}/projects/KEEL/versions/10001"
        assert (next_up.status, next_up.state_category, next_up.completed_at) == (
            "Unreleased", StateCategory.NOT_STARTED, None,
        )
        assert (hotfix.status, hotfix.state_category) == ("Archived", StateCategory.DONE)
        assert (dropped.status, dropped.state_category, dropped.target_date) == (
            "Archived", StateCategory.CANCELLED, None,
        )

    def test_an_answer_that_is_not_a_list_is_a_failed_read(self) -> None:
        assert version_periods({"errorMessages": ["nope"]}, project_key=PROJECT_KEY, site_url=SITE) is None

    @pytest.mark.parametrize("bad", [None, "10005", {"id": "10005"}, {"name": "2.6"}, {"id": "10005", "name": " "}])
    def test_one_entry_that_cannot_be_read_makes_the_whole_listing_unknown(self, bad) -> None:
        """The listing decides which stored versions are withdrawn: shorter is not the same as unknown."""
        assert version_periods([*VERSIONS, bad], project_key=PROJECT_KEY, site_url=SITE) is None

    def test_an_empty_listing_is_a_read_one(self) -> None:
        assert version_periods([], project_key=PROJECT_KEY, site_url=SITE) == []


@pytest.fixture(params=["cloud", "dc"])
def flavour(request) -> str:
    return request.param


def _build(flavour: str, store: Store) -> tuple[JiraConnector | JiraDataCenterConnector, MagicMock]:
    return _cloud(store) if flavour == "cloud" else _dc(store)


class TestConnectorWritesPeriods:
    async def test_versions_and_issue_sprints_become_records_in_the_project(self, flavour: str) -> None:
        store = Store()
        connector, read_versions = _build(flavour, store)
        await _read_issues(connector, CLOUD_SPRINTS if flavour == "cloud" else DC_SPRINTS)

        await connector._sync_project_work_periods(_project())

        read_versions.assert_awaited_once()
        periods = store.periods()
        sprint_ids = (37, 36) if flavour == "cloud" else (11, 12)
        assert set(periods) == {
            *(f"jira-version-1000{i}" for i in range(1, 5)),
            *(sprint_external_id(PROJECT_ID, s) for s in sprint_ids),
        }
        for record in periods.values():
            assert isinstance(record, ProjectRecord)
            assert (record.external_record_group_id, record.record_group_type) == (PROJECT_ID, RecordGroupType.PROJECT)
            assert record.inherit_permissions is True
            assert record.parent_external_record_id is None
        if flavour == "cloud":
            active = periods[sprint_external_id(PROJECT_ID, 37)]
            assert (active.record_type, active.record_name, active.status, active.state_category) == (
                RecordType.ITERATION, "KEEL Sprint 12", "active", StateCategory.IN_PROGRESS,
            )
            assert (active.start_date, active.target_date, active.completed_at) == (
                _ms("2026-09-28T08:00:00+00:00"), _ms("2026-10-12T08:00:00+00:00"), None,
            )
            closed = periods[sprint_external_id(PROJECT_ID, 36)]
            assert (closed.status, closed.state_category, closed.completed_at) == (
                "closed", StateCategory.DONE, _ms("2026-09-28T09:12:00+00:00"),
            )
        else:
            closed = periods[sprint_external_id(PROJECT_ID, 11)]
            assert (closed.record_name, closed.status, closed.state_category, closed.completed_at) == (
                "Sprint 11, hardening", "closed", StateCategory.DONE, _ms("2026-09-15T10:00:00+02:00"),
            )
            future = periods[sprint_external_id(PROJECT_ID, 12)]
            assert (future.status, future.state_category, future.start_date) == ("future", StateCategory.NOT_STARTED, None)

    async def test_a_second_run_with_nothing_changed_writes_nothing(self, flavour: str) -> None:
        store = Store()
        connector, _ = _build(flavour, store)
        await _read_issues(connector, CLOUD_SPRINTS if flavour == "cloud" else DC_SPRINTS)
        await connector._sync_project_work_periods(_project())
        written = len(store.writes)

        await _read_issues(connector, CLOUD_SPRINTS if flavour == "cloud" else DC_SPRINTS)
        await connector._sync_project_work_periods(_project())

        assert len(store.writes) == written
        assert store.deleted == []

    async def test_a_version_that_ships_is_rewritten_in_place(self, flavour: str) -> None:
        store = Store()
        connector, read_versions = _build(flavour, store)
        await connector._sync_project_work_periods(_project())
        before = store.records["jira-version-10002"]

        read_versions.return_value = _resp(200, [
            {**v, "released": True} if v["id"] == "10002" else v for v in VERSIONS
        ])
        await connector._sync_project_work_periods(_project())

        after = store.records["jira-version-10002"]
        assert (after.id, after.version) == (before.id, before.version + 1)
        assert (after.status, after.state_category, after.completed_at) == (
            "Released", StateCategory.DONE, _ms("2026-10-01"),
        )

    async def test_a_version_deleted_in_jira_is_withdrawn(self, flavour: str) -> None:
        store = Store()
        connector, read_versions = _build(flavour, store)
        await connector._sync_project_work_periods(_project())
        gone = store.records["jira-version-10004"].id

        read_versions.return_value = _resp(200, VERSIONS[:3])
        await connector._sync_project_work_periods(_project())

        assert store.deleted == [gone]
        assert remembered_work_period_ids(connector.issues_sync_point.data[versions_sync_point_key(PROJECT_ID)]) == {
            "jira-version-10001", "jira-version-10002", "jira-version-10003",
        }

    @pytest.mark.parametrize("failure", ["status", "raise"])
    async def test_a_failed_versions_read_keeps_them_and_still_saves_sprints(self, flavour: str, failure: str) -> None:
        store = Store()
        connector, read_versions = _build(flavour, store)
        await connector._sync_project_work_periods(_project())
        if failure == "status":
            read_versions.return_value = _resp(403, {"errorMessages": ["forbidden"]})
        else:
            read_versions.side_effect = RuntimeError("connection reset")
        store.full_sync = True
        await _read_issues(connector, CLOUD_SPRINTS if flavour == "cloud" else DC_SPRINTS)

        await connector._sync_project_work_periods(_project())

        assert store.deleted == []
        assert {r.record_type for r in store.periods().values()} == {RecordType.RELEASE, RecordType.ITERATION}
        version_ids = {store.records[f"jira-version-1000{i}"].id for i in range(1, 5)}
        assert version_ids <= set(store.kept), "a full sync must not unlink versions it could not read"

    async def test_a_malformed_versions_answer_withdraws_nothing(self, flavour: str) -> None:
        store = Store()
        connector, read_versions = _build(flavour, store)
        await connector._sync_project_work_periods(_project())
        read_versions.return_value = _resp(200, [None])

        await connector._sync_project_work_periods(_project())

        assert store.deleted == []
        assert {f"jira-version-1000{i}" for i in range(1, 5)} <= set(store.periods())

    async def test_a_full_sync_after_the_sync_point_reset_keeps_the_versions_it_could_not_read(
        self, flavour: str,
    ) -> None:
        """A full sync deletes the connector's sync points before it runs: the remembered listing is gone."""
        store = Store()
        connector, read_versions = _build(flavour, store)
        await connector._sync_project_work_periods(_project())
        connector.issues_sync_point.data.clear()
        read_versions.return_value = _resp(500, {"errorMessages": ["try later"]})
        store.full_sync = True

        await connector._sync_project_work_periods(_project())

        version_ids = {store.records[f"jira-version-1000{i}"].id for i in range(1, 5)}
        assert version_ids <= set(store.kept)
        assert store.deleted == []
        assert remembered_work_period_ids(connector.issues_sync_point.data[versions_sync_point_key(PROJECT_ID)]) == {
            f"jira-version-1000{i}" for i in range(1, 5)
        }

    async def test_a_full_sync_keeps_the_stored_sprints_no_issue_names_any_more(self, flavour: str) -> None:
        store = Store()
        connector, _ = _build(flavour, store)
        await _read_issues(connector, CLOUD_SPRINTS if flavour == "cloud" else DC_SPRINTS)
        await connector._sync_project_work_periods(_project())
        sprint_ids = {r.id for r in store.periods().values() if r.record_type is RecordType.ITERATION}
        assert sprint_ids
        store.full_sync = True

        await _read_issues(connector, [])
        await connector._sync_project_work_periods(_project())

        assert sprint_ids <= set(store.kept), "a sprint goes with its project, not with the issues read this run"
        assert store.deleted == []

    async def test_a_failed_sprint_save_still_keeps_the_stored_sprints(self, flavour: str) -> None:
        store = Store()
        connector, _ = _build(flavour, store)
        sprints = CLOUD_SPRINTS if flavour == "cloud" else DC_SPRINTS
        await _read_issues(connector, sprints)
        await connector._sync_project_work_periods(_project())
        sprint_ids = {r.id for r in store.periods().values() if r.record_type is RecordType.ITERATION}
        assert sprint_ids
        store.full_sync = True
        store.get_records_by_external_ids.side_effect = ConnectionError("graph unavailable")

        await _read_issues(connector, sprints)
        await connector._sync_project_work_periods(_project())

        assert sprint_ids <= set(store.kept), "a failed save must not leave the stored sprints to the unlink"
        store.note_full_sync_gap.assert_not_called()

    async def test_a_failed_versions_save_keeps_the_stored_versions(self, flavour: str) -> None:
        store = Store()
        connector, _ = _build(flavour, store)
        await connector._sync_project_work_periods(_project())
        version_ids = {r.id for r in store.periods().values() if r.record_type is RecordType.RELEASE}
        store.full_sync = True
        store.get_records_by_external_ids.side_effect = ConnectionError("graph unavailable")

        await connector._sync_project_work_periods(_project())

        assert version_ids and version_ids <= set(store.kept)

    async def test_a_failed_keep_marks_the_full_sync_incomplete_and_names_no_error_text(
        self, flavour: str, caplog: pytest.LogCaptureFixture,
    ) -> None:
        store = Store()
        connector, read_versions = _build(flavour, store)
        await connector._sync_project_work_periods(_project())
        read_versions.return_value = _resp(500, {"errorMessages": ["try later"]})
        store.full_sync = True
        store.get_records_by_record_type.side_effect = ConnectionError("secret-bearing detail")

        with caplog.at_level(logging.WARNING):
            await connector._sync_project_work_periods(_project())

        assert store.note_full_sync_gap.call_count == 2, "the sprints' keep and the versions' keep"
        assert "secret-bearing detail" not in caplog.text

    async def test_a_failed_versions_read_does_not_fail_the_issue_sync(self, flavour: str) -> None:
        store = Store()
        connector, read_versions = _build(flavour, store)
        read_versions.side_effect = RuntimeError("boom")
        connector._sync_project_issues = AsyncMock(return_value={
            "total_synced": 3, "new_count": 3, "updated_count": 0, "is_new_project": False,
        })
        if flavour == "cloud":
            connector._refresh_account_profile = AsyncMock()
            connector._warn_unreadable_security = AsyncMock()

        stats = await connector._sync_all_project_issues([(_project(), None)], [], None)

        assert stats["total_synced"] == 3
        assert stats["failed_project_keys"] == []

    @pytest.mark.parametrize("issues_indexed", [True, False])
    async def test_periods_follow_the_issues_indexing_filter(self, flavour: str, issues_indexed: bool) -> None:
        """With the issues left out (manual indexing), the sprints and versions are too: indexing marks
        a fields-only record COMPLETED, which made them searchable while their issues were not."""
        store = Store()
        connector, _ = _build(flavour, store)
        await _read_issues(connector, CLOUD_SPRINTS if flavour == "cloud" else DC_SPRINTS)
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=issues_indexed)

        await connector._sync_project_work_periods(_project())

        periods = store.periods().values()
        assert {r.record_type for r in periods} == {RecordType.RELEASE, RecordType.ITERATION}
        assert {r.record_type.value for r in periods} <= FIELDS_ONLY_RECORD_TYPES
        connector.indexing_filters.is_enabled.assert_called_with(IndexingFilterKey.ISSUES)
        statuses = {r.indexing_status for r in periods}
        if issues_indexed:
            assert ProgressStatus.AUTO_INDEX_OFF.value not in statuses
        else:
            assert statuses == {ProgressStatus.AUTO_INDEX_OFF.value}

    async def test_a_period_streams_its_stored_fields_without_a_jira_call(self, flavour: str) -> None:
        store = Store()
        connector, read_versions = _build(flavour, store)
        await connector._sync_project_work_periods(_project())
        read_versions.reset_mock()
        stored = store.records["jira-version-10001"]
        base = Record(**{k: getattr(stored, k) for k in Record.model_fields})

        response = await connector.stream_record(base)

        body = b"".join([chunk async for chunk in response.body_iterator])
        [group] = json.loads(body)["block_groups"]
        assert group["data"].startswith("# Release: 2.3")
        assert "Status: Released" in group["data"]
        read_versions.assert_not_awaited()

    async def test_reindex_does_not_ask_jira_about_a_period(self, flavour: str) -> None:
        store = Store()
        connector, read_versions = _build(flavour, store)
        await connector._sync_project_work_periods(_project())
        read_versions.reset_mock()
        connector._check_and_fetch_updated_issue = AsyncMock()

        assert await connector._check_and_fetch_updated_record(store.records["jira-version-10001"]) is None
        connector._check_and_fetch_updated_issue.assert_not_awaited()
        read_versions.assert_not_awaited()


async def test_cloud_removing_a_project_forgets_its_versions_listing() -> None:
    store = Store()
    connector, _ = _cloud(store)
    await connector._sync_project_work_periods(_project())
    store.get_record_group_by_external_id = AsyncMock(return_value=None)
    store.get_records_in_record_group = AsyncMock(return_value=[])
    store.on_records_deleted_cascade = AsyncMock(return_value={"success": True, "deleted_records": []})
    store.on_record_group_deleted = AsyncMock(return_value=True)

    assert await connector._delete_project(PROJECT_ID, PROJECT_KEY) is True

    assert versions_sync_point_key(PROJECT_ID) not in connector.issues_sync_point.data


@pytest.mark.parametrize("then", ["returns", "raises_incomplete"])
async def test_a_full_sync_whose_versions_read_failed_and_whose_keep_failed_unlinks_nothing(
    flavour: str, then: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through the sync runner and the real processor: the versions read answers no list, so the stored versions
    are to be kept, and reading them from the graph fails. Jira's own coverage still says complete, and the runner
    unlinks even after IncompleteSyncError; the gap the keep noted is what leaves the periods' edges in place."""
    from app.config.constants.arangodb import AppStatus
    from app.connectors.core.base.connector.connector_service import IncompleteSyncError
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.connectors.core.sync import sync_runner
    from app.connectors.core.sync.sync_runner import run_sync_task

    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())
    log = logging.getLogger("test.jira.periods.runner")
    processor = DataSourceEntitiesProcessor(log, MagicMock(), MagicMock())
    processor.get_records_by_record_type = AsyncMock(side_effect=ConnectionError("graph unavailable"))
    jira, read_versions = _build(flavour, Store())
    jira.data_entities_processor = processor
    read_versions.return_value = _resp(200, None)
    gp = AsyncMock()
    gp.get_document = AsyncMock(return_value={"id": "conn-1", "status": AppStatus.FULL_SYNCING.value})
    gp.unlink_nodes_missed_by_full_sync = AsyncMock(return_value=(4, True))

    async def run_sync() -> None:
        processor._note_full_sync_seen("conn-1", "records", "issue-record")
        await jira._sync_project_work_periods(_project())
        if then == "raises_incomplete":
            raise IncompleteSyncError("1 project failed")

    connector = MagicMock()
    connector.data_entities_processor = processor
    connector.run_sync = run_sync
    connector.full_sync_coverage = jira.full_sync_coverage
    assert jira.full_sync_coverage().complete, "Jira alone would let the unlink run"

    if then == "returns":
        await run_sync_task(connector, "conn-1", gp, log, start_status=AppStatus.FULL_SYNCING.value)
    else:
        with pytest.raises(IncompleteSyncError):
            await run_sync_task(connector, "conn-1", gp, log, start_status=AppStatus.FULL_SYNCING.value)

    assert processor.get_records_by_record_type.await_count >= 1
    gp.unlink_nodes_missed_by_full_sync.assert_not_awaited()
