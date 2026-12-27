"""Unit tests for gitlab IssuesSync.

Covers:
- fetch_issues_batched: checkpoint + filter intersection, empty result
- process_new_records: batch persist, checkpoint advancement
- _process_issue_incident_task_to_ticket: type mapping (issue/incident/task), new vs updated
- _get_issues_sync_checkpoint / _update_sync_checkpoint: read/write/exception
- _issues_indexing_enabled: filter flag; comments have no separate indexing gate
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import EntityRelations
from app.connectors.core.base.data_processor.record_people import person_links
from app.connectors.sources.gitlab.issues import IssuesSync
from app.models.entities import RecordType, TicketRecord
from app.models.permission import EntityType, Permission, PermissionType
from app.models.work_state import StateCategory
from tests.support.log_capture import warnings_of

from .conftest import failed_res, make_mock_connector

pytestmark = pytest.mark.anyio


def _make_issue(
    iid: int = 1,
    title: str = "Test Issue",
    issue_type: str = "issue",
    state: str = "opened",
    project_id: int = 42,
    web_url: str = "https://gitlab.com/ns/proj/-/issues/1",
    confidential: bool = False,
    author_id: int | None = None,
    assignee_ids: list[int] | None = None,
) -> MagicMock:
    issue = MagicMock()
    issue.id = iid
    issue.iid = iid
    issue.title = title
    issue.issue_type = issue_type
    issue.state = state
    issue.project_id = project_id
    issue.web_url = web_url
    issue.description = ""
    issue.labels = []
    issue.updated_at = "2024-01-01T00:00:00Z"
    issue.created_at = "2024-01-01T00:00:00Z"
    # Set explicitly: an unset attribute on a MagicMock reads back truthy, which
    # would route every issue in this file down the confidential branch.
    issue.confidential = confidential
    issue.author = {"id": author_id} if author_id is not None else {}
    issue.assignees = [{"id": uid} for uid in (assignee_ids or [])]
    return issue


# ===========================================================================
# fetch_issues_batched
# ===========================================================================


class TestFetchIssuesBatched:
    async def test_success_processes_all_issues(self) -> None:
        c = make_mock_connector()
        c.data_source = MagicMock()
        issues_sync = IssuesSync(c)

        issues = [_make_issue(i) for i in range(3)]
        issues_res = MagicMock(success=True, data=issues, error=None)
        c.runtime.ds_call = AsyncMock(return_value=issues_res)

        issues_sync._get_issues_sync_checkpoint = AsyncMock(return_value=None)
        issues_sync._build_issue_records = AsyncMock(return_value=[])
        issues_sync.process_new_records = AsyncMock()

        await issues_sync.fetch_issues_batched(42)
        assert issues_sync.process_new_records.called

    async def test_api_failure_returns_early(self) -> None:
        c = make_mock_connector()
        c.data_source = MagicMock()
        issues_sync = IssuesSync(c)

        c.runtime.ds_call = AsyncMock(return_value=failed_res("API error"))
        issues_sync._get_issues_sync_checkpoint = AsyncMock(return_value=None)
        issues_sync.process_new_records = AsyncMock()

        await issues_sync.fetch_issues_batched(42)
        issues_sync.process_new_records.assert_not_called()

    async def test_empty_result_returns_early(self) -> None:
        c = make_mock_connector()
        c.data_source = MagicMock()
        issues_sync = IssuesSync(c)

        issues_res = MagicMock(success=True, data=[], error=None)
        c.runtime.ds_call = AsyncMock(return_value=issues_res)
        issues_sync._get_issues_sync_checkpoint = AsyncMock(return_value=None)
        issues_sync.process_new_records = AsyncMock()

        await issues_sync.fetch_issues_batched(42)
        issues_sync.process_new_records.assert_not_called()

    async def test_checkpoint_applied_as_updated_after_filter(self) -> None:
        c = make_mock_connector()
        c.data_source = MagicMock()
        issues_sync = IssuesSync(c)

        # Checkpoint at epoch 1000000 ms = 1000 s
        issues_sync._get_issues_sync_checkpoint = AsyncMock(return_value=1000000)

        issues_res = MagicMock(success=True, data=[], error=None)
        c.runtime.ds_call = AsyncMock(return_value=issues_res)
        issues_sync.process_new_records = AsyncMock()

        await issues_sync.fetch_issues_batched(42)
        call_kwargs = c.runtime.ds_call.call_args.kwargs
        assert call_kwargs.get("updated_after") is not None

    async def test_batches_respect_batch_size(self) -> None:
        c = make_mock_connector()
        c.data_source = MagicMock()
        c.batch_size = 2
        issues_sync = IssuesSync(c)

        issues = [_make_issue(i) for i in range(5)]
        issues_res = MagicMock(success=True, data=issues, error=None)
        c.runtime.ds_call = AsyncMock(return_value=issues_res)

        issues_sync._get_issues_sync_checkpoint = AsyncMock(return_value=None)
        issues_sync._build_issue_records = AsyncMock(return_value=[])
        issues_sync.process_new_records = AsyncMock()

        await issues_sync.fetch_issues_batched(42)
        # 5 issues with batch_size=2 → 3 batches
        assert issues_sync.process_new_records.call_count == 3

    async def test_checkpoint_stays_behind_a_failed_batch(self) -> None:
        """The listing is sorted ``updated asc``: committing a later batch's
        timestamp after an earlier batch failed would skip those issues
        forever, so the sweep must stop and write no checkpoint."""
        c = make_mock_connector()
        c.data_source = MagicMock()
        c.batch_size = 2
        issues_sync = IssuesSync(c)

        issues = [_make_issue(i) for i in range(6)]
        c.runtime.ds_call = AsyncMock(return_value=MagicMock(success=True, data=issues, error=None))
        issues_sync._get_issues_sync_checkpoint = AsyncMock(return_value=None)
        issues_sync._build_issue_records = AsyncMock(return_value=[])
        issues_sync._update_sync_checkpoint = AsyncMock()
        # batch 1 succeeds, batch 2 fails, batch 3 must never run
        issues_sync.process_new_records = AsyncMock(side_effect=[True, False, True])

        await issues_sync.fetch_issues_batched(42)

        assert issues_sync.process_new_records.call_count == 2
        issues_sync._update_sync_checkpoint.assert_not_called()

    async def test_checkpoint_written_once_after_a_clean_sweep(self) -> None:
        """One checkpoint write per record group per sweep, not one per batch."""
        c = make_mock_connector()
        c.data_source = MagicMock()
        c.batch_size = 2
        issues_sync = IssuesSync(c)

        issues = [_make_issue(i) for i in range(6)]
        c.runtime.ds_call = AsyncMock(return_value=MagicMock(success=True, data=issues, error=None))
        issues_sync._get_issues_sync_checkpoint = AsyncMock(return_value=None)
        issues_sync._build_issue_records = AsyncMock(return_value=[])
        issues_sync._update_sync_checkpoint = AsyncMock()

        async def _persist(batch, watermarks=None):
            if watermarks is not None:
                watermarks["42-work-items"] = 555
            return True

        issues_sync.process_new_records = AsyncMock(side_effect=_persist)

        await issues_sync.fetch_issues_batched(42)

        assert issues_sync.process_new_records.call_count == 3
        issues_sync._update_sync_checkpoint.assert_awaited_once_with("42-work-items", 555)

    async def test_persist_failure_returns_false_and_keeps_watermark_clean(self) -> None:
        """process_new_records reports the failure and leaves no watermark for it."""

        from app.connectors.sources.gitlab.models import RecordUpdate

        c = make_mock_connector()
        issues_sync = IssuesSync(c)
        c.data_entities_processor.on_new_records = AsyncMock(side_effect=Exception("db down"))

        record = MagicMock()
        record.record_type = "TICKET"
        record.source_updated_at = 999
        record.external_record_group_id = "42-work-items"
        ru = MagicMock(spec=RecordUpdate)
        ru.record = record
        ru.new_permissions = []

        watermarks: dict[str, int] = {}
        result = await issues_sync.process_new_records([ru], watermarks)

        assert result is False
        assert watermarks == {}


# ===========================================================================
# _process_issue_incident_task_to_ticket
# ===========================================================================


class TestProcessIssueToTicket:
    async def _make_tx_context(self, existing: MagicMock | None = None) -> tuple[MagicMock, MagicMock]:
        tx_store = MagicMock()
        tx_store.get_record_by_external_id = AsyncMock(return_value=existing)
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=tx_store)
        ctx.__aexit__ = AsyncMock(return_value=None)
        return tx_store, ctx

    async def test_new_issue_is_marked_as_new(self) -> None:
        c = make_mock_connector()
        _, ctx = await self._make_tx_context(None)
        c.data_store_provider = MagicMock()
        c.data_store_provider.transaction = MagicMock(return_value=ctx)
        issues_sync = IssuesSync(c)

        result = await issues_sync._process_issue_incident_task_to_ticket(_make_issue())
        assert result is not None
        assert result.is_new is True

    async def test_incident_type_mapping(self) -> None:
        c = make_mock_connector()
        _, ctx = await self._make_tx_context(None)
        c.data_store_provider = MagicMock()
        c.data_store_provider.transaction = MagicMock(return_value=ctx)
        issues_sync = IssuesSync(c)

        result = await issues_sync._process_issue_incident_task_to_ticket(
            _make_issue(issue_type="incident")
        )
        assert result is not None
        assert result.record.type == "INCIDENT"

    async def test_task_type_mapping(self) -> None:
        c = make_mock_connector()
        _, ctx = await self._make_tx_context(None)
        c.data_store_provider = MagicMock()
        c.data_store_provider.transaction = MagicMock(return_value=ctx)
        issues_sync = IssuesSync(c)

        result = await issues_sync._process_issue_incident_task_to_ticket(
            _make_issue(issue_type="task")
        )
        assert result is not None
        assert result.record.type == "TASK"

    @pytest.mark.parametrize(("state", "status"), [("opened", "OPEN"), ("closed", "CLOSED"), ("locked", "locked")])
    async def test_issue_state_maps_to_status(self, state: str, status: str) -> None:
        c = make_mock_connector()
        _, ctx = await self._make_tx_context(None)
        c.data_store_provider = MagicMock()
        c.data_store_provider.transaction = MagicMock(return_value=ctx)

        result = await IssuesSync(c)._process_issue_incident_task_to_ticket(_make_issue(state=state))

        assert result is not None
        assert getattr(result.record.status, "value", result.record.status) == status

    async def test_existing_record_marked_as_updated(self) -> None:
        c = make_mock_connector()
        existing = MagicMock()
        existing.record_name = "Old Title"
        existing.id = "existing-id-1"
        c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        issues_sync = IssuesSync(c)

        result = await issues_sync._process_issue_incident_task_to_ticket(_make_issue(title="New Title"))
        assert result is not None
        assert result.is_new is False
        assert result.is_updated is True

    async def test_exception_returns_none(self) -> None:
        c = make_mock_connector()
        c.data_entities_processor.get_record_by_external_id = AsyncMock(
            side_effect=Exception("DB error")
        )
        issues_sync = IssuesSync(c)

        result = await issues_sync._process_issue_incident_task_to_ticket(_make_issue())
        assert result is None


class TestIssueWorkFields:
    """A GitLab issue as the REST listing returns it, recorded fields only."""

    async def _ticket(self, **payload: object) -> TicketRecord:
        issue = _make_issue(state=str(payload.pop("state", "opened")))
        issue.author = {"id": 7, "username": "dana", "name": "Dana Ruiz", "state": "active"}
        issue.assignees = [
            {"id": 11, "username": "grace", "name": "Grace Hopper", "state": "active"},
            {"id": 12, "username": "yusuf", "name": "Yusuf Ali", "state": "active"},
        ]
        issue.milestone = {"id": 3, "iid": 1, "title": "Release 2026.05", "state": "active"}
        issue.iteration = {"id": 9, "iid": 4, "title": "Sprint 15", "state": 2}
        issue.weight = 5
        for key, value in payload.items():
            setattr(issue, key, value)
        result = await IssuesSync(make_mock_connector())._process_issue_incident_task_to_ticket(issue)
        assert result is not None
        return result.record

    @pytest.mark.parametrize(("state", "category"), [
        ("opened", StateCategory.OPEN), ("closed", StateCategory.DONE), ("locked", None),
    ])
    async def test_state_is_the_sources_category(self, state: str, category: StateCategory | None) -> None:
        assert (await self._ticket(state=state)).state_category == category

    async def test_milestone_iteration_and_weight_are_kept(self) -> None:
        ticket = await self._ticket()
        assert ticket.milestone == "Release 2026.05"
        assert ticket.iterations == ["Sprint 15"]
        assert ticket.story_points == 5

    async def test_absent_planning_fields_stay_empty(self) -> None:
        # Without Premium, GitLab returns no iteration or weight; a cadence iteration has no title.
        ticket = await self._ticket(milestone=None, iteration={"id": 9, "title": None}, weight=None)
        assert (ticket.milestone, ticket.iterations, ticket.story_points) == (None, [], None)

    async def test_every_assignee_and_the_author_get_a_person_edge(self) -> None:
        ticket = await self._ticket()
        links = {(link.edge_type, link.source_id) for link in person_links(ticket)}
        assert links == {
            (EntityRelations.ASSIGNED_TO, "11"),
            (EntityRelations.ASSIGNED_TO, "12"),
            (EntityRelations.REPORTED_BY, "7"),
        }
        assert (ticket.assignee, ticket.reporter_name) == ("Grace Hopper", "Dana Ruiz")

    async def test_an_unassigned_issue_names_no_assignee(self) -> None:
        ticket = await self._ticket(assignees=[])
        assigned = [
            link for link in person_links(ticket)
            if link.edge_type == EntityRelations.ASSIGNED_TO and (link.source_id or link.email)
        ]
        assert not assigned
        assert ticket.assignee is None


# ===========================================================================
# Checkpoints
# ===========================================================================


class TestIssueCheckpoints:
    async def test_get_checkpoint_returns_value_when_present(self) -> None:
        c = make_mock_connector()
        issues_sync = IssuesSync(c)

        c.record_sync_point.read_sync_point = AsyncMock(
            return_value={"last_sync_time": 9999000}
        )
        result = await issues_sync._get_issues_sync_checkpoint(1)
        assert result == 9999000

    async def test_get_checkpoint_returns_none_on_missing(self) -> None:
        c = make_mock_connector()
        issues_sync = IssuesSync(c)

        c.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        result = await issues_sync._get_issues_sync_checkpoint(1)
        assert result is None

    async def test_get_checkpoint_returns_none_on_exception(self) -> None:
        c = make_mock_connector()
        issues_sync = IssuesSync(c)

        c.record_sync_point.read_sync_point = AsyncMock(side_effect=Exception("error"))
        result = await issues_sync._get_issues_sync_checkpoint(1)
        assert result is None

    async def test_update_checkpoint_calls_update_sync_point(self) -> None:
        c = make_mock_connector()
        issues_sync = IssuesSync(c)

        await issues_sync._update_sync_checkpoint("42-work-items", 12345)
        c.record_sync_point.update_sync_point.assert_called_once()


# ===========================================================================
# Indexing filter flags
# ===========================================================================


class TestIssueIndexingFilters:
    def test_issues_enabled_by_default_when_no_filters(self) -> None:
        c = make_mock_connector()
        c.indexing_filters = None
        issues_sync = IssuesSync(c)
        assert issues_sync._issues_indexing_enabled() is True

    def test_issues_disabled_by_filter(self) -> None:
        c = make_mock_connector()
        filters_mock = MagicMock()
        filters_mock.is_enabled = MagicMock(return_value=False)
        c.indexing_filters = filters_mock
        issues_sync = IssuesSync(c)
        assert issues_sync._issues_indexing_enabled() is False

    def test_no_comments_indexing_filter_exists(self) -> None:
        """Comments are part of a ticket's content, not records of their own, so
        there is nothing separate to index or not index. Gating block
        composition on an indexing filter also silently stripped every comment
        once enable_manual_sync was on, because is_enabled answers
        "auto-index this?" and returns False for every filter in that mode."""
        assert not hasattr(IssuesSync, "_comments_indexing_enabled")


# ===========================================================================
# fetch_issues_batched — filter_after merge
# ===========================================================================


class TestFetchIssuesBatchedFilterAfter:
    async def test_filter_after_later_than_checkpoint_wins(self) -> None:
        """filter_after that is later than stored checkpoint is used."""
        from datetime import datetime, timezone
        c = make_mock_connector()
        c.data_source = MagicMock()
        issues_sync = IssuesSync(c)

        issues_sync._get_issues_sync_checkpoint = AsyncMock(return_value=1000)
        later_dt = datetime(2025, 6, 1, tzinfo=timezone.utc)
        c.datetime_range_from_sync_filter = MagicMock(return_value=(later_dt, None))

        empty_res = MagicMock(success=True, data=[], error=None)
        c.runtime.ds_call = AsyncMock(return_value=empty_res)
        issues_sync.process_new_records = AsyncMock()

        await issues_sync.fetch_issues_batched(42)
        call_kwargs = c.runtime.ds_call.call_args.kwargs
        assert call_kwargs["updated_after"] == later_dt


# ===========================================================================
# _build_issue_records — attachments and indexing paths
# ===========================================================================


class TestBuildIssueRecords:
    async def _make_tx(self, existing=None):
        tx_store = MagicMock()
        tx_store.get_record_by_external_id = AsyncMock(return_value=existing)
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=tx_store)
        ctx.__aexit__ = AsyncMock(return_value=None)
        return ctx

    async def test_description_attachments_processed(self) -> None:
        """Issue with description upload triggers make_file_records_from_list."""
        c = make_mock_connector()
        c.data_source = MagicMock()
        c.data_store_provider = MagicMock()
        c.data_store_provider.transaction = MagicMock(return_value=await self._make_tx())

        issue = _make_issue(iid=1)
        issue.description = "![img](/uploads/abc/file.png)"

        from app.connectors.sources.gitlab.models import RecordUpdate
        ru = MagicMock(spec=RecordUpdate)
        ru.record = MagicMock()
        ru.record.indexing_status = None
        ru.new_permissions = []

        attachment = MagicMock()
        file_ru = MagicMock(spec=RecordUpdate)
        file_ru.record = MagicMock()
        file_ru.record.indexing_status = None

        c.attachments = MagicMock()
        c.attachments.parse_gitlab_uploads = AsyncMock(return_value=([attachment], "cleaned"))
        c.attachments.make_file_records_from_list = AsyncMock(return_value=[file_ru])
        c.attachments.make_files_records_from_notes = AsyncMock(return_value=[])

        issues_sync = IssuesSync(c)
        issues_sync._process_issue_incident_task_to_ticket = AsyncMock(return_value=ru)
        issues_sync._issues_indexing_enabled = MagicMock(return_value=True)
        result = await issues_sync._build_issue_records([issue])
        assert len(result) == 2
        c.attachments.make_file_records_from_list.assert_called_once()

    async def test_note_attachments_included(self) -> None:
        """Note attachments returned by make_files_records_from_notes are included."""
        c = make_mock_connector()
        c.data_source = MagicMock()
        c.data_store_provider = MagicMock()
        c.data_store_provider.transaction = MagicMock(return_value=await self._make_tx())

        issue = _make_issue(iid=2)
        issue.description = ""

        from app.connectors.sources.gitlab.models import RecordUpdate
        ru = MagicMock(spec=RecordUpdate)
        ru.record = MagicMock()
        ru.record.indexing_status = None
        ru.new_permissions = []

        note_ru = MagicMock(spec=RecordUpdate)
        note_ru.record = MagicMock()
        note_ru.record.indexing_status = None

        c.attachments = MagicMock()
        c.attachments.parse_gitlab_uploads = AsyncMock(return_value=([], ""))
        c.attachments.make_files_records_from_notes = AsyncMock(return_value=[note_ru])

        issues_sync = IssuesSync(c)
        issues_sync._process_issue_incident_task_to_ticket = AsyncMock(return_value=ru)
        issues_sync._issues_indexing_enabled = MagicMock(return_value=True)
        result = await issues_sync._build_issue_records([issue])
        assert len(result) == 2
        c.attachments.make_files_records_from_notes.assert_called_once()

    async def test_indexing_disabled_stamps_off(self) -> None:
        """When issues indexing is disabled, indexing_status is AUTO_INDEX_OFF."""
        c = make_mock_connector()
        c.data_source = MagicMock()
        c.data_store_provider = MagicMock()
        c.data_store_provider.transaction = MagicMock(return_value=await self._make_tx())

        issue = _make_issue(iid=3)
        issue.description = ""

        from app.config.constants.arangodb import ProgressStatus
        from app.connectors.sources.gitlab.models import RecordUpdate
        ru = MagicMock(spec=RecordUpdate)
        ru.record = MagicMock()
        ru.record.indexing_status = None

        c.attachments = MagicMock()
        c.attachments.parse_gitlab_uploads = AsyncMock(return_value=([], ""))
        c.attachments.make_files_records_from_notes = AsyncMock(return_value=[])

        issues_sync = IssuesSync(c)
        issues_sync._process_issue_incident_task_to_ticket = AsyncMock(return_value=ru)
        issues_sync._issues_indexing_enabled = MagicMock(return_value=False)
        await issues_sync._build_issue_records([issue])
        assert ru.record.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value

    async def test_existing_record_same_title_no_metadata_change(self) -> None:
        """Existing record with same title: metadata_changed is False."""
        c = make_mock_connector()
        c.data_source = MagicMock()

        existing = MagicMock()
        existing.record_name = "Test Issue"
        existing.id = "existing-1"
        c.data_store_provider = MagicMock()
        c.data_store_provider.transaction = MagicMock(return_value=await self._make_tx(existing))

        issue = _make_issue(iid=1, title="Test Issue")
        issue.description = ""

        c.attachments = MagicMock()
        c.attachments.parse_gitlab_uploads = AsyncMock(return_value=([], ""))
        c.attachments.make_files_records_from_notes = AsyncMock(return_value=[])

        issues_sync = IssuesSync(c)
        issues_sync._issues_indexing_enabled = MagicMock(return_value=True)
        result = await issues_sync._build_issue_records([issue])
        assert len(result) == 1
        assert result[0].metadata_changed is False


# ===========================================================================
# process_new_records
# ===========================================================================


class TestProcessNewRecords:
    async def test_happy_path_calls_on_new_records(self) -> None:
        """Batch of records triggers on_new_records and checkpoint update."""
        c = make_mock_connector()
        c.batch_size = 10
        c.data_entities_processor.on_new_records = AsyncMock()

        from app.connectors.sources.gitlab.models import RecordUpdate
        from app.models.entities import RecordType
        ru = MagicMock(spec=RecordUpdate)
        ru.record = MagicMock()
        ru.record.record_type = RecordType.TICKET.value
        ru.record.source_updated_at = 1000
        ru.record.external_record_group_id = "42-work-items"
        ru.new_permissions = []

        issues_sync = IssuesSync(c)
        issues_sync._update_sync_checkpoint = AsyncMock()

        await issues_sync.process_new_records([ru])

        c.data_entities_processor.on_new_records.assert_called_once()
        issues_sync._update_sync_checkpoint.assert_called_once()

    async def test_on_new_records_failure_logged(self) -> None:
        """on_new_records failure is caught and logged, does not propagate."""
        c = make_mock_connector()
        c.batch_size = 10
        c.data_entities_processor.on_new_records = AsyncMock(side_effect=Exception("DB error"))

        from app.connectors.sources.gitlab.models import RecordUpdate
        ru = MagicMock(spec=RecordUpdate)
        ru.record = MagicMock()
        ru.record.record_type = "TICKET"
        ru.record.source_updated_at = 1000
        ru.record.external_record_group_id = "42-work-items"
        ru.new_permissions = []

        issues_sync = IssuesSync(c)
        # Should not raise
        await issues_sync.process_new_records([ru])
        assert warnings_of(c.logger)
        c.logger.error.assert_not_called()


# ===========================================================================
# build_ticket_blocks
# ===========================================================================


class TestBuildTicketBlocks:
    async def test_happy_path_returns_bytes(self) -> None:
        """build_ticket_blocks returns serialised BlocksContainer bytes."""
        c = make_mock_connector()
        c._gitlab_base_url = "https://gitlab.com"

        record = MagicMock()
        record.weburl = "https://gitlab.com/ns/proj/-/issues/1"
        record.external_record_group_id = "42-work-items"
        record.external_record_id = "1"
        record.record_name = "Test Issue"

        issue = _make_issue(iid=1)
        issue.description = ""
        issue.updated_at = "2024-01-01T00:00:00Z"
        issue.title = "Test Issue"
        issue_res = MagicMock(success=True, data=issue, error=None)

        c.runtime.ds_call = AsyncMock(return_value=issue_res)

        c.attachments = MagicMock()
        c.attachments.embed_images_as_base64 = AsyncMock(return_value="")
        c.attachments.make_child_records_of_attachments = AsyncMock(return_value=([], []))

        c.comments = MagicMock()
        c.comments.build_comment_blocks = AsyncMock(return_value=([], []))

        issues_sync = IssuesSync(c)
        issues_sync.process_new_records = AsyncMock()

        result = await issues_sync.build_ticket_blocks(record)
        assert isinstance(result, bytes)
        assert b"block_groups" in result

    async def test_with_comments_appended(self) -> None:
        """Comment blocks are always appended to the ticket container."""
        c = make_mock_connector()
        c._gitlab_base_url = "https://gitlab.com"

        record = MagicMock()
        record.weburl = "https://gitlab.com/ns/proj/-/issues/2"
        record.external_record_group_id = "42-work-items"
        record.external_record_id = "2"
        record.record_name = "Test Issue 2"

        issue = _make_issue(iid=2)
        issue.description = ""
        issue.updated_at = "2024-01-01T00:00:00Z"
        issue.title = "Test Issue 2"
        issue_res = MagicMock(success=True, data=issue, error=None)

        c.runtime.ds_call = AsyncMock(return_value=issue_res)

        c.attachments = MagicMock()
        c.attachments.embed_images_as_base64 = AsyncMock(return_value="")
        c.attachments.make_child_records_of_attachments = AsyncMock(return_value=([], []))

        from app.models.blocks import BlockGroup, GroupType
        comment_bg = BlockGroup(
            index=1,
            parent_index=0,
            name="comment",
            type=GroupType.TEXT_SECTION.value,
        )
        c.comments = MagicMock()
        c.comments.build_comment_blocks = AsyncMock(return_value=([comment_bg], []))

        issues_sync = IssuesSync(c)
        issues_sync.process_new_records = AsyncMock()

        result = await issues_sync.build_ticket_blocks(record)
        assert isinstance(result, bytes)
        import json
        data = json.loads(result)
        assert len(data["block_groups"]) == 2  # description + comment
        parent_children = data["block_groups"][0].get("children") or {}
        group_ranges = parent_children.get("block_group_ranges") or []
        assert group_ranges == [{"start": 1, "end": 1}]


# ===========================================================================
# Confidential work items
# ===========================================================================


class TestConfidentialIssueRouting:
    """GitLab hides confidential issues from Guests.

    The connector reads as the token owner and receives them regardless, so the
    restriction is re-imposed by placing them in a record group whose ACL stops at
    ``access_level >= 15`` instead of the Guest-readable work-items group.
    """

    async def _ticket_for(
        self, issue: MagicMock, readers: set[int] | None = None, members: object = None, *, tokens_known: bool = True,
    ) -> object:
        c = make_mock_connector()
        c.token_ids_known.return_value = tokens_known
        # Project 42's members at Guest or above, as this run's member read left them.
        c._project_reader_ids = {} if readers is None else {42: readers}
        c.runtime.ds_call = AsyncMock(return_value=members or MagicMock(success=False, data=None))
        tx_store = MagicMock()
        tx_store.get_record_by_external_id = AsyncMock(return_value=None)
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=tx_store)
        ctx.__aexit__ = AsyncMock(return_value=None)
        c.data_store_provider = MagicMock()
        c.data_store_provider.transaction = MagicMock(return_value=ctx)
        c.projects = MagicMock()
        c.projects._exception_holder_permission = AsyncMock(
            side_effect=lambda pid: Permission(
                email=f"user{pid}@example.com",
                type=PermissionType.OWNER.value,
                entity_type=EntityType.USER,
            )
        )
        return await IssuesSync(c)._process_issue_incident_task_to_ticket(issue)

    async def test_ordinary_issue_stays_in_work_items(self) -> None:
        result = await self._ticket_for(_make_issue(confidential=False))
        assert result.record.external_record_group_id == "42-work-items"
        assert result.new_permissions == []

    async def test_confidential_issue_moves_to_restricted_group(self) -> None:
        result = await self._ticket_for(_make_issue(confidential=True))
        assert result.record.external_record_group_id == "42-confidential-work-items"

    async def test_author_and_assignees_keep_access(self) -> None:
        """Additive grants: the union-with-no-deny model can widen but not narrow."""
        result = await self._ticket_for(
            _make_issue(confidential=True, author_id=7, assignee_ids=[8, 9]), readers={7, 8, 9}
        )
        emails = sorted(p.email for p in result.new_permissions)
        assert emails == ["user7@example.com", "user8@example.com", "user9@example.com"]
        assert result.permissions_changed is True

    async def test_an_author_or_assignee_who_cannot_read_the_project_gets_nothing(self) -> None:
        """GitLab's exception is on top of project access: a removed author reads nothing."""
        result = await self._ticket_for(
            _make_issue(confidential=True, author_id=7, assignee_ids=[8, 9]), readers={8}
        )
        assert [p.email for p in result.new_permissions] == ["user8@example.com"]
        assert result.record.rewrite_permissions is True, "a former member's stored grant is replaced"

    async def test_unreadable_members_grant_no_exception(self) -> None:
        result = await self._ticket_for(_make_issue(confidential=True, author_id=7, assignee_ids=[8]))
        assert result.new_permissions == []
        assert result.record.external_record_group_id == "42-confidential-work-items"
        # Who may read it is unknown: the author and assignee grants it has are withheld until a run reads them.
        assert result.record.rewrite_permissions is True

    async def test_no_exception_is_granted_while_the_accounts_the_token_signs_in_as_are_unknown(self) -> None:
        # Any author may be the token's own account, whose id is never resolved to a user.
        result = await self._ticket_for(
            _make_issue(confidential=True, author_id=7, assignee_ids=[8]), readers={7, 8}, tokens_known=False,
        )
        assert result.new_permissions == []
        assert result.record.rewrite_permissions is True

    async def test_a_failed_author_lookup_leaves_the_issue_unwritten(self) -> None:
        """A rewrite without the author's grant would drop it: the issue is retried instead."""
        from app.connectors.sources.gitlab.projects import ProjectsSync

        c = make_mock_connector()
        c._project_reader_ids = {42: {7, 8}}
        c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)

        async def lookup(source_user_id: str, **_kwargs: object) -> MagicMock:
            if source_user_id == "8":
                raise RuntimeError("store unavailable")
            return MagicMock(email=f"user{source_user_id}@example.com")

        c.data_entities_processor.get_user_by_source_id = AsyncMock(side_effect=lookup)
        c.projects = ProjectsSync(c)

        result = await IssuesSync(c)._process_issue_incident_task_to_ticket(
            _make_issue(confidential=True, author_id=7, assignee_ids=[8])
        )
        assert result is None

    async def test_a_reindex_outside_a_sync_reads_the_members(self) -> None:
        members = MagicMock(success=True, data=[
            MagicMock(id=7, access_level=30, state="active", membership_state="active"),
            MagicMock(id=8, access_level=5, state="active", membership_state="active"),  # Minimal Access
        ])
        result = await self._ticket_for(
            _make_issue(confidential=True, author_id=7, assignee_ids=[8]), members=members
        )
        assert [p.email for p in result.new_permissions] == ["user7@example.com"]

    async def test_author_who_is_also_assignee_is_granted_once(self) -> None:
        result = await self._ticket_for(
            _make_issue(confidential=True, author_id=7, assignee_ids=[7]), readers={7}
        )
        assert len(result.new_permissions) == 1

    async def test_ordinary_issue_gets_no_exception_grants(self) -> None:
        """An author only matters when the issue is restricted."""
        result = await self._ticket_for(
            _make_issue(confidential=False, author_id=7, assignee_ids=[8])
        )
        assert result.new_permissions == []
        assert result.permissions_changed is False
        assert result.record.rewrite_permissions is False

    async def test_leaving_the_confidential_group_replaces_grants(self) -> None:
        """Author and assignee edges from the confidential group must not survive the move."""
        c = make_mock_connector()
        existing = MagicMock()
        existing.id = "rec-1"
        existing.record_name = "Bug"
        existing.external_record_group_id = "42-confidential-work-items"
        c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        c.projects = MagicMock()
        c.projects._create_permission_from_principal = AsyncMock()

        result = await IssuesSync(c)._process_issue_incident_task_to_ticket(
            _make_issue(confidential=False, title="Bug", author_id=7, assignee_ids=[8])
        )
        assert result.record.external_record_group_id == "42-work-items"
        assert result.record.rewrite_permissions is True
        assert result.new_permissions == []


class TestConfidentialWatermark:
    """The ACL split must not split the sync cursor.

    Both kinds of issue arrive on one ``updated asc`` listing, and the checkpoint is
    only ever read back under the work-items key — so a confidential issue has to
    advance that key rather than a parallel one nothing reads.
    """

    async def _run(self, group_id: str) -> dict:
        c = make_mock_connector()
        record = MagicMock()
        record.record_type = RecordType.TICKET.value
        record.source_updated_at = 1700000000000
        record.external_record_group_id = group_id
        ru = MagicMock(record=record, new_permissions=[])
        watermarks: dict[str, int] = {}
        await IssuesSync(c).process_new_records([ru], watermarks)
        return watermarks

    async def test_ordinary_issue_advances_work_items_key(self) -> None:
        assert list(await self._run("42-work-items")) == ["42-work-items"]

    async def test_confidential_issue_advances_the_same_key(self) -> None:
        watermarks = await self._run("42-confidential-work-items")
        assert list(watermarks) == ["42-work-items"], (
            "a confidential issue must advance the checkpoint the reader actually "
            "consults, or the cursor stalls whenever the newest issue is confidential"
        )

    async def test_merge_request_group_is_untouched(self) -> None:
        assert list(await self._run("42-merge-requests")) == ["42-merge-requests"]
