"""A Jira Data Center issue comes back from our trash when its project returns to the sync.

A full sync removes what it did not list: the issues of a project taken out of the filter, or hidden from the connector's
account. One that returns is read in full. The connector, its client and the entities processor are real; Jira is the stub
the sync tests use, and our store keeps what a sync deletes in the trash (``tests/support/trash_store.py``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from atlassian_behaviour_fakes import AtlassianApiStub, json_response
from test_jira_dc_sync_behaviour import (  # noqa: F401 - jira: the fixture, used by name
    API,
    CONNECTOR_ID,
    IssueSearch,
    issue,
    jira,
    make_connector,
    scheme_unread,
    stub_site,
)

from app.config.constants.arangodb import DeleteSource
from app.models.permission import EntityType, Permission, PermissionType
from tests.support.trash_store import LIVE, TRASH, RestoredItemContract, TrashWorld

if TYPE_CHECKING:
    from collections.abc import Callable

ANA = "ana@acme.com"


class _Jira:
    """The project ENG with the issue ENG-1. The project leaves the sync, then returns."""

    item = "1001"
    version_step = 0

    def __init__(self, stub: AtlassianApiStub) -> None:
        self.stub = stub
        self.trash = TrashWorld(CONNECTOR_ID)
        self.listed = True
        search = IssueSearch()
        search.add("ENG", 0, [issue(self.item, "ENG-1")])
        stub_site(stub, search)
        self.connector = None

    async def sync(self) -> None:
        if self.connector is None:
            self.connector, _ = await make_connector(self.trash.processor, self.trash.provider)
        if not self.listed:
            # A full sync: it starts the checkpoints over, and removes what it did not list (full_sync_delete).
            self.trash.graph.sync_points.clear()
            await self.trash.processor.on_records_deleted_cascade(
                [self.trash.row(self.item)["_key"]], CONNECTOR_ID,
                cascade_children=False, include_trashed_roots=False, delete_source=DeleteSource.CONNECTOR,
            )
            return
        projects, _ = await self.connector._fetch_projects()
        await self.trash.processor.on_new_record_groups(projects)
        stats = await self.connector._sync_all_project_issues(projects, [], None)
        assert stats["failed_project_keys"] == []

    def delete(self) -> None:
        self.listed = False

    def restore(self) -> None:
        self.listed = True


@pytest.fixture
def source(jira: AtlassianApiStub) -> _Jira:  # noqa: F811
    return _Jira(jira)


def _level_unread(stub: AtlassianApiStub) -> None:
    stub.on("GET", f"{API}/project/ENG/issuesecuritylevelscheme",
            json_response({"errorMessages": ["Service Unavailable"]}, status=503))


class TestJiraDataCenter(RestoredItemContract):
    @pytest.mark.parametrize("unread", [_level_unread, scheme_unread], ids=["its level", "who may browse the project"])
    async def test_an_issue_whose_access_cannot_be_read_does_not_come_back_with_its_old_grants(
        self, source: _Jira, unread: Callable[[AtlassianApiStub], None],
    ) -> None:
        """A live issue keeps its grants while its access is unread, until the next sync asks again. Nothing followed the
        grants of one in the trash."""
        await self.deleted_at_the_source(source)
        source.trash.grant(source.item, self.REVOKED)

        unread(source.stub)
        source.restore()
        await source.sync()

        assert source.trash.where(source.item) == LIVE
        assert source.trash.readers(source.item) == set()

    async def test_a_pass_over_the_access_of_stored_issues_does_not_bring_it_back(self, source: _Jira) -> None:
        """That pass applies no date filter, so what it finds may be left out of the sync."""
        await self.deleted_at_the_source(source)

        async for records, _more, _last in source.connector._fetch_issues_batched(
            "ENG", "10000", [], None, None, is_new_project=True, stored_only=True,
        ):
            await source.connector._process_new_records(records, "ENG", {"new_count": 0, "updated_count": 0})

        assert source.trash.where(source.item) == TRASH

    @pytest.mark.parametrize("read", [None, []], ids=["not read", "refused"])
    async def test_a_project_that_returns_does_not_keep_the_access_from_before_it_left(self, source: _Jira, read: list | None) -> None:
        """A project in the sync keeps its stored access while Jira does not share the present one. Nothing followed
        that of one that had left, so its issues do not come back to those who could read them then."""
        ana = Permission(entity_type=EntityType.USER, email=ANA, external_id="ana", type=PermissionType.READ)
        source.trash.add_user(ANA)
        await source.sync()
        [eng], _ = await source.connector._fetch_projects()
        await source.trash.processor.on_new_record_groups([(eng[0], [ana])])
        assert source.trash.group_readers("10000") == {ANA}
        source.connector._projects_scheme_refused = {"ENG"}
        assert await source.connector._keep_stored_project_access([(eng[0], read)]) == [], "in the sync: kept as stored"

        source.delete()
        await source.sync()
        assert source.trash.where(source.item) == TRASH

        saved = await source.connector._keep_stored_project_access([(eng[0], read)])
        await source.trash.processor.on_new_record_groups(saved)
        assert source.trash.group_readers("10000") == set()
