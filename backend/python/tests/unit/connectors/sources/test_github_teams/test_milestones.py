"""A repository's milestones become RELEASE records in its issues container, from one listing per sync."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.config.constants.arangodb import MimeTypes, OriginTypes, ProgressStatus
from app.connectors.core.registry.filters import IndexingFilterKey
from app.connectors.core.work_periods import remembered_work_period_ids
from app.connectors.sources.github_teams.milestones import MilestonesSync
from app.connectors.sources.github_teams.projects import ProjectsSync
from app.connectors.sources.github_teams.streaming import StreamingHelper
from app.models.entities import ProjectRecord, Record, RecordGroupType, RecordType
from app.models.work_state import StateCategory
from app.sources.client.github.github import GitHubClient, GitHubClientViaToken
from app.sources.external.github.github_async import GitHubAsyncDataSource
from tests.unit.connectors.sources.test_github_teams.conftest import (
    make_mock_connector,
    make_repo,
)

# Recorded from GET /repos/{owner}/{repo}/milestones?state=all, trimmed to the fields GitHub sends.
_SHIPPED = {
    "url": "https://api.github.com/repos/acme/widgets/milestones/1",
    "html_url": "https://github.com/acme/widgets/milestone/1",
    "id": 9_876_501, "node_id": "MI_kwDOAbc123zgCWsU", "number": 1,
    "title": "v1.0", "description": "First release", "state": "closed",
    "open_issues": 0, "closed_issues": 12,
    "created_at": "2026-06-01T17:02:11Z", "updated_at": "2026-09-30T21:40:03Z",
    "due_on": "2026-09-30T07:00:00Z", "closed_at": "2026-09-30T21:40:03Z",
}
_NEXT = {
    "url": "https://api.github.com/repos/acme/widgets/milestones/2",
    "html_url": "https://github.com/acme/widgets/milestone/2",
    "id": 9_876_502, "node_id": "MI_kwDOAbc123zgCWsV", "number": 2,
    "title": "v1.1", "description": None, "state": "open",
    "open_issues": 4, "closed_issues": 1,
    "created_at": "2026-09-01T09:00:00Z", "updated_at": "2026-10-20T10:11:12Z",
    "due_on": "2026-11-15T08:00:00Z", "closed_at": None,
}


def _day_ms(day: str) -> int:
    from datetime import datetime, timezone

    return int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)


def _connector(milestones: list[dict] | None, *, status: int = 200) -> tuple[MagicMock, list[httpx.Request]]:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if status != 200:
            return httpx.Response(status, json={"message": "Not Found"})
        page = int(request.url.params.get("page", "1"))
        return httpx.Response(200, content=json.dumps(milestones if page == 1 else []))

    inner = GitHubClientViaToken(token="dummy-token", per_page=90)
    inner.create_client()
    c = make_mock_connector()
    c.data_source = GitHubAsyncDataSource(GitHubClient(inner), transport=httpx.MockTransport(handler))

    async def ds_call(method, *args, **kwargs):  # noqa: ANN202 - the runtime's signature
        return await method(*args, **kwargs)

    c.runtime.ds_call = AsyncMock(side_effect=ds_call)
    c.data_entities_processor.on_record_content_update = AsyncMock()
    c.data_entities_processor.note_kept_records = MagicMock()
    c.data_entities_processor.full_sync_running = MagicMock(return_value=False)
    c.data_entities_processor.full_sync_memo = MagicMock(return_value=None)
    c.data_entities_processor.get_records_by_record_type = AsyncMock(return_value=[])
    return c, calls


def _stored_as(written: ProjectRecord) -> Record:
    return Record(
        id=written.id, org_id="org-1", record_name=written.record_name, record_type=written.record_type,
        external_record_id=written.external_record_id, external_revision_id=written.external_revision_id,
        version=written.version, origin=OriginTypes.CONNECTOR, connector_name=written.connector_name,
        connector_id=written.connector_id, external_record_group_id=written.external_record_group_id,
    )


async def test_each_milestone_is_one_release_in_the_repos_issues_container() -> None:
    c, calls = _connector([_SHIPPED, _NEXT])

    assert await MilestonesSync(c).sync_milestones(make_repo(repo_id=1001)) is True

    assert len(calls) == 1
    assert calls[0].url.path == "/repos/acme/widgets/milestones"
    assert calls[0].url.params["state"] == "all"
    written = [pair for call in c.data_entities_processor.on_new_records.await_args_list for pair in call.args[0]]
    records = {r.external_record_id: r for r, _ in written}
    assert all(grants == [] for _, grants in written)
    assert set(records) == {"github-milestone-9876501", "github-milestone-9876502"}
    shipped, upcoming = records["github-milestone-9876501"], records["github-milestone-9876502"]
    for record in (shipped, upcoming):
        assert isinstance(record, ProjectRecord)
        assert record.record_type is RecordType.RELEASE
        assert record.external_record_group_id == "1001-work-items"
        assert record.record_group_type == RecordGroupType.PROJECT
        assert record.inherit_permissions is True
        assert record.parent_external_record_id is None
    assert (shipped.record_name, shipped.status, shipped.state_category) == ("v1.0", "Released", StateCategory.DONE)
    assert shipped.target_date == _day_ms("2026-09-30")
    assert shipped.completed_at == _day_ms("2026-09-30") + (21 * 3600 + 40 * 60 + 3) * 1000
    assert shipped.weburl == "https://github.com/acme/widgets/milestone/1"
    assert (upcoming.status, upcoming.state_category, upcoming.completed_at) == (
        "Unreleased", StateCategory.NOT_STARTED, None,
    )
    assert upcoming.target_date == _day_ms("2026-11-15")
    c.record_sync_point.update_sync_point.assert_awaited_once()
    assert remembered_work_period_ids(c.record_sync_point.update_sync_point.await_args.args[1]) == {
        "github-milestone-9876501", "github-milestone-9876502",
    }


@pytest.mark.parametrize("issues_indexed", [True, False])
async def test_milestones_follow_the_issues_indexing_filter(issues_indexed: bool) -> None:
    """With the issues left out (manual indexing), the milestones are too: indexing marks one COMPLETED
    (fields only), which would make it searchable while its issues are not."""
    c, _ = _connector([_SHIPPED, _NEXT])
    c.indexing_filters = MagicMock()
    c.indexing_filters.is_enabled = MagicMock(return_value=issues_indexed)

    assert await MilestonesSync(c).sync_milestones(make_repo(repo_id=1001)) is True

    written = [r for call in c.data_entities_processor.on_new_records.await_args_list for r, _ in call.args[0]]
    assert len(written) == 2
    c.indexing_filters.is_enabled.assert_called_with(IndexingFilterKey.ISSUES)
    statuses = {r.indexing_status for r in written}
    if issues_indexed:
        assert ProgressStatus.AUTO_INDEX_OFF.value not in statuses
    else:
        assert statuses == {ProgressStatus.AUTO_INDEX_OFF.value}


async def test_a_second_run_with_nothing_changed_writes_nothing() -> None:
    c, _ = _connector([_SHIPPED, _NEXT])
    await MilestonesSync(c).sync_milestones(make_repo())
    stored = {r.external_record_id: _stored_as(r)
              for call in c.data_entities_processor.on_new_records.await_args_list for r, _ in call.args[0]}
    c.data_entities_processor.on_new_records.reset_mock()
    c.data_entities_processor.get_record_by_external_id = AsyncMock(side_effect=lambda _c, ext: stored.get(ext))

    await MilestonesSync(c).sync_milestones(make_repo())

    c.data_entities_processor.on_new_records.assert_not_awaited()
    c.data_entities_processor.on_record_content_update.assert_not_awaited()


async def test_closing_a_milestone_rewrites_its_release() -> None:
    c, _ = _connector([_NEXT])
    await MilestonesSync(c).sync_milestones(make_repo())
    [(first, _)] = c.data_entities_processor.on_new_records.await_args.args[0]
    c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=_stored_as(first))
    closed = {**_NEXT, "state": "closed", "closed_at": "2026-11-14T12:00:00Z"}
    c2, _ = _connector([closed])
    c2.data_entities_processor.get_record_by_external_id = c.data_entities_processor.get_record_by_external_id

    await MilestonesSync(c2).sync_milestones(make_repo())

    record = c2.data_entities_processor.on_record_content_update.await_args.args[0]
    assert (record.id, record.version, record.status, record.state_category) == (
        first.id, 1, "Released", StateCategory.DONE,
    )


async def test_a_milestone_gone_from_github_is_deleted() -> None:
    c, _ = _connector([_NEXT])
    c.record_sync_point.read_sync_point = AsyncMock(
        return_value={"ids": ["github-milestone-9876501", "github-milestone-9876502"]},
    )
    gone = Record(
        id="rec-gone", org_id="org-1", record_name="v1.0", record_type=RecordType.RELEASE,
        external_record_id="github-milestone-9876501", version=0, origin=OriginTypes.CONNECTOR,
        connector_name=c.connector_name, connector_id=c.connector_id,
    )
    c.data_entities_processor.get_record_by_external_id = AsyncMock(
        side_effect=lambda _c, ext: gone if ext == gone.external_record_id else None,
    )

    await MilestonesSync(c).sync_milestones(make_repo())

    c.data_entities_processor.on_record_deleted.assert_awaited_once_with("rec-gone")


async def test_a_failed_listing_keeps_what_is_stored_and_does_not_fail_the_repo() -> None:
    c, _ = _connector(None, status=404)
    c.record_sync_point.read_sync_point = AsyncMock(return_value={"ids": ["github-milestone-9876501"]})

    assert await MilestonesSync(c).sync_milestones(make_repo()) is True

    c.data_entities_processor.on_new_records.assert_not_awaited()
    c.data_entities_processor.on_record_deleted.assert_not_awaited()
    c.record_sync_point.update_sync_point.assert_not_awaited()


async def test_a_failed_listing_during_a_full_sync_keeps_the_stored_milestones_linked() -> None:
    """The full sync deleted the sync points first: the stored milestones are read from the graph."""
    c, _ = _connector(None, status=502)
    c.record_sync_point.read_sync_point = AsyncMock(return_value=None)
    c.data_entities_processor.full_sync_running = MagicMock(return_value=True)
    c.data_entities_processor.full_sync_memo = MagicMock(return_value={})
    mine, other_repo = (
        Record(
            id=record_id, org_id="org-1", record_name="v1.0", record_type=RecordType.RELEASE,
            external_record_id=external_id, version=0, origin=OriginTypes.CONNECTOR,
            connector_name=c.connector_name, connector_id=c.connector_id, external_record_group_id=group,
        )
        for record_id, external_id, group in (
            ("rec-1", "github-milestone-9876501", "1001-work-items"),
            ("rec-2", "github-milestone-1", "2002-work-items"),
        )
    )
    c.data_entities_processor.get_records_by_record_type = AsyncMock(return_value=[mine, other_repo])

    assert await MilestonesSync(c).sync_milestones(make_repo(repo_id=1001)) is True

    c.data_entities_processor.note_kept_records.assert_called_once_with(c.connector_id, ["rec-1"], access_read=True)
    c.data_entities_processor.on_record_deleted.assert_not_awaited()


async def test_milestones_are_listed_even_when_the_repos_issues_are_off() -> None:
    """Pull requests keep their milestones: an empty stand-in listing would withdraw every stored one."""
    c, calls = _connector([_NEXT])
    c.record_sync_point.read_sync_point = AsyncMock(return_value={"ids": '["github-milestone-9876502"]'})
    repo = make_repo()
    repo.has_issues = False

    assert await MilestonesSync(c).sync_milestones(repo) is True

    assert [call.url.path for call in calls] == ["/repos/acme/widgets/milestones"]
    c.data_entities_processor.on_record_deleted.assert_not_awaited()


async def test_the_repo_sync_lists_milestones_after_its_issues() -> None:
    c = make_mock_connector()
    sync = ProjectsSync(c)
    sync._sync_repo_members = AsyncMock(return_value=[])
    order: list[str] = []
    c.issues.fetch_issues_batched = AsyncMock(side_effect=lambda _r: order.append("issues"))
    c.milestones.sync_milestones = AsyncMock(side_effect=lambda _r: order.append("milestones"))
    c.pull_requests.fetch_prs_batched = AsyncMock()
    c.repos.run = AsyncMock()

    await sync._sync_repo(make_repo())

    assert order == ["issues", "milestones"]


async def test_a_release_streams_its_stored_fields_without_a_github_call() -> None:
    c = make_mock_connector()
    c.data_source = None
    stored = ProjectRecord(
        id="rec-1", org_id="org-1", record_name="v1.0", record_type=RecordType.RELEASE,
        external_record_id="github-milestone-9876501", version=0, origin=OriginTypes.CONNECTOR,
        connector_name=c.connector_name, connector_id=c.connector_id, status="Released",
    )
    c.data_entities_processor.get_typed_record_by_external_id = AsyncMock(return_value=stored)
    base = _stored_as(stored)

    response = await StreamingHelper(c).stream_record(base)

    assert response.media_type == MimeTypes.BLOCKS.value
    body = b"".join([chunk async for chunk in response.body_iterator])
    assert "Status: Released" in json.loads(body)["block_groups"][0]["data"]
    c.runtime.ds_call.assert_not_awaited()
