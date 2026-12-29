"""An issue comes back from our trash when its Jira project returns to the sync.

A project that is archived, or hidden from the connector's account, is removed with its issues; one that returns is read
in full. The connector, its client and the entities processor are real; Jira is the stub the sync tests use, and our
store keeps what a sync deletes in the trash (``tests/support/trash_store.py``).
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from atlassian_behaviour_fakes import AtlassianApiStub, json_response
from test_jira_cloud_sync_behaviour import (  # noqa: F401 - api: the fixture, used by name
    CONNECTOR_ID,
    JIRA,
    IssueSearch,
    api,
    issue,
    project,
    ready_connector,
)

from app.config.constants.arangodb import AccessRule
from app.models.entities import AppUser, RecordGroup
from app.models.permission import EntityType, Permission, PermissionType
from tests.support.trash_store import LIVE, TRASH, RestoredItemContract, TrashWorld

WRITTEN = "2024-05-01T10:00:00.000+0000"
LEVELS = f"{JIRA}/project/ENG/issuesecuritylevelscheme"
LEVEL = "level:10000:20"      # the record group that holds the members of level 20
ANA, BO = "ana@acme.com", "bo@acme.com"


class _Jira:
    """The projects ENG, with the issue 1, and OPS. Jira stops listing ENG, then lists it again."""

    item = "1"
    version_step = 0

    def __init__(self, stub: AtlassianApiStub) -> None:
        self.stub = stub
        self.trash = TrashWorld(CONNECTOR_ID)
        self.projects = {"ENG": "10000", "OPS": "10001"}
        self.issue = issue(1, WRITTEN)
        self.people: list[AppUser] = []
        search = IssueSearch()
        search.add("ENG", None, {"issues": [self.issue]})
        stub.on("POST", f"{JIRA}/search/jql", search)
        no_scheme = json_response({"errorMessages": ["Security level for project does not exist."]}, status=404)
        for key in self.projects:
            stub.on("GET", f"{JIRA}/project/{key}/issuesecuritylevelscheme", no_scheme)
        stub.on("GET", f"{JIRA}/project/10000", json_response({"errorMessages": ["No project could be found"]}, status=404))
        self.connector = None

    async def sync(self) -> None:
        if self.connector is None:
            self.connector, _ = await ready_connector(self.trash.processor, self.trash.provider)
        listed = [project(key, project_id) for key, project_id in self.projects.items()]
        await self.trash.processor.on_new_record_groups(listed)
        await self.connector._remove_projects_no_longer_synced(set(self.projects.values()))
        self.connector._scheme_members = {}      # a run starts with none read
        await self.connector._sync_all_project_issues(listed, self.people, None)

    def put_in_level(self, *members: str) -> None:
        """The issue is in the security level 20, which holds these people."""
        self.issue["fields"]["security"] = {"id": "20", "name": "Staff"}
        self.people = [
            AppUser(app_name="JIRA", connector_id=CONNECTOR_ID, source_user_id=f"acc-{email}", email=email, full_name=email)
            for email in members
        ]
        for email in members:
            self.trash.add_user(email)
        self.stub.on("GET", LEVELS, {"id": 1, "levels": [{"id": "20", "name": "Staff"}]})
        self.stub.on("GET", f"{JIRA}/issuesecurityschemes/level/member", {"isLast": True, "values": [
            {"id": person.source_user_id, "issueSecurityLevelId": "20", "holder": {
                "type": "user", "parameter": person.source_user_id, "user": {"accountId": person.source_user_id}}}
            for person in self.people
        ]})

    def delete(self) -> None:
        del self.projects["ENG"]

    def restore(self) -> None:
        self.projects["ENG"] = "10000"


@pytest.fixture
def source(api: AtlassianApiStub) -> _Jira:  # noqa: F811
    return _Jira(api)


class TestJiraCloud(RestoredItemContract):
    async def test_an_issue_whose_level_cannot_be_read_comes_back_to_nobody(self, source: _Jira) -> None:
        """A live issue keeps its grants while its level is unread, until the next sync asks again. Nothing followed
        the grants of one in the trash, so it does not come back with them."""
        await self.deleted_at_the_source(source)
        source.trash.grant("1", self.REVOKED)

        source.stub.on("GET", LEVELS, json_response({"errorMessages": ["Service Unavailable"]}, status=503))
        source.restore()
        await source.sync()

        assert source.trash.where("1") == LIVE
        assert source.trash.readers("1") == set()
        assert source.trash.row("1")["accessRule"] == AccessRule.RESTRICTED.value

    async def test_nor_does_it_come_back_to_those_who_were_in_its_level(self, source: _Jira) -> None:
        """An issue in a level inherits the record group that holds the level's members. Removing the project keeps that
        group for the trash, and nothing followed who left the level meanwhile."""
        source.put_in_level(ANA, BO)
        await self.deleted_at_the_source(source)
        assert source.trash.inherits_from("1") == {LEVEL}
        assert source.trash.group_readers(LEVEL) == {ANA, BO}

        source.stub.on("GET", LEVELS, json_response({"errorMessages": ["Service Unavailable"]}, status=503))
        source.restore()
        await source.sync()
        assert source.trash.where("1") == LIVE
        assert source.trash.inherits_from("1") == {"10000"}
        # Restricted, so what it inherits is not enough: it needs a grant of its own, and has none.
        assert (source.trash.row("1")["accessRule"], source.trash.readers("1")) == (AccessRule.RESTRICTED.value, set())

        source.put_in_level(ANA)
        await source.sync()
        assert source.trash.inherits_from("1") == {LEVEL}
        assert source.trash.row("1")["accessRule"] == AccessRule.STRICT.value
        assert source.trash.group_readers(LEVEL) == {ANA}

    async def test_a_pass_over_the_access_of_stored_issues_does_not_bring_it_back(self, source: _Jira) -> None:
        """That pass searches without the date filters, so what it finds may be left out of the sync."""
        from app.connectors.core.registry.filters import FilterCollection

        await self.deleted_at_the_source(source)
        written = source.connector._parse_jira_timestamp(WRITTEN)
        source.connector.sync_filters = FilterCollection.from_dict({
            "modified": {"operator": "is_after", "value": {"start": written + 1, "end": None}, "type": "datetime"}})

        async for records, _more, _last in source.connector._fetch_issues_batched(
            "ENG", "10000", [], None, None, is_new_project=True, stored_only=True,
        ):
            await source.connector._process_new_records(records, "ENG", {"new_count": 0, "updated_count": 0})

        assert source.trash.where("1") == TRASH

    @pytest.mark.parametrize("read", [None, []], ids=["not read", "refused"])
    async def test_a_project_that_returns_does_not_keep_the_access_from_before_it_left(self, source: _Jira, read: list | None) -> None:
        """A project in the sync keeps its stored access while Jira does not share the present one. Nothing followed
        that of one that had left, so its issues do not come back to those who could read them then."""
        eng = project("ENG", "10000")
        ana = Permission(entity_type=EntityType.USER, email=ANA, external_id=f"acc-{ANA}", type=PermissionType.READ)
        source.trash.add_user(ANA)
        await source.sync()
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

    @staticmethod
    async def _shared_with_ana(source: _Jira) -> RecordGroup:
        """ENG, synced with one reader; from here on Jira does not share who may open it."""
        eng, _ = project("ENG", "10000")
        source.trash.add_user(ANA)
        await source.sync()
        await source.trash.processor.on_new_record_groups([(eng, [
            Permission(entity_type=EntityType.USER, email=ANA, external_id=f"acc-{ANA}", type=PermissionType.READ)])])
        assert source.trash.group_readers("10000") == {ANA}
        source.connector._projects_scheme_refused = {"ENG"}
        return eng

    @staticmethod
    async def _save_what_is_kept(source: _Jira, eng: RecordGroup, read: list | None) -> None:
        kept = await source.connector._keep_stored_project_access([(eng, read)])
        if kept:
            await source.trash.processor.on_new_record_groups(kept)

    @pytest.mark.parametrize("read", [None, []], ids=["not read", "refused"])
    @pytest.mark.parametrize("full", [False, True], ids=["ordinary sync", "full sync"])
    async def test_a_project_still_in_the_sync_keeps_its_access_when_every_issue_is_deleted(
        self, source: _Jira, read: list | None, full: bool,
    ) -> None:
        """Its issues went to the trash one by one; the project never left, so its last known access stands."""
        eng = await self._shared_with_ana(source)
        await source.trash.processor.on_records_deleted_cascade(
            [source.trash.row(source.item)["_key"]], CONNECTOR_ID, cascade_children=False)
        assert source.trash.where(source.item) == TRASH
        if full:
            source.trash.graph.sync_points.clear()      # as a full sync starts

        await self._save_what_is_kept(source, eng, read)
        assert source.trash.group_readers("10000") == {ANA}

    @pytest.mark.parametrize("read", [None, []], ids=["not read", "refused"])
    @pytest.mark.parametrize(("stops_at", "answer", "left"), [
        ("on_records_deleted_cascade", {"success": False}, LIVE),
        ("on_record_group_deleted", False, TRASH),
    ], ids=["its records", "the project itself"])
    async def test_a_project_whose_removal_stopped_has_no_access_left_to_keep(
        self, source: _Jira, monkeypatch: pytest.MonkeyPatch, stops_at: str, answer: object, left: str, read: list | None,
    ) -> None:
        """Jira lists it again before the removal is retried, and does not share who may open it."""
        eng = await self._shared_with_ana(source)
        source.delete()
        with monkeypatch.context() as cut:
            cut.setattr(source.trash.processor, stops_at, AsyncMock(return_value=answer))
            await source.sync()
        assert source.trash.where(source.item) == left

        await self._save_what_is_kept(source, eng, read)
        assert source.trash.group_readers("10000") == set()

    async def test_a_removal_that_cannot_drop_the_access_removes_nothing_and_is_tried_again(
        self, source: _Jira, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await self._shared_with_ana(source)
        source.delete()
        write = source.trash.processor.on_new_record_groups

        async def refuse_the_drop(groups: list) -> None:
            if any(group.external_group_id == "10000" for group, _ in groups):
                raise RuntimeError("the store is busy")
            await write(groups)

        with monkeypatch.context() as busy:
            busy.setattr(source.trash.processor, "on_new_record_groups", refuse_the_drop)
            await source.sync()
        assert source.trash.where(source.item) == LIVE and source.trash.group_readers("10000") == {ANA}

        await source.sync()
        assert source.trash.where(source.item) == TRASH and source.trash.group_readers("10000") == set()

    @pytest.mark.parametrize("read", [None, []], ids=["not read", "refused"])
    async def test_a_project_removed_by_an_earlier_version_does_not_keep_its_access(self, source: _Jira, read: list | None) -> None:
        """That version left the access on the project it marked as gone."""
        eng = await self._shared_with_ana(source)
        [group] = [g for g in source.trash.graph.collections["recordGroups"].values() if g["externalGroupId"] == "10000"]
        group["isDeletedAtSource"] = True

        await self._save_what_is_kept(source, eng, read)
        assert source.trash.group_readers("10000") == set()
