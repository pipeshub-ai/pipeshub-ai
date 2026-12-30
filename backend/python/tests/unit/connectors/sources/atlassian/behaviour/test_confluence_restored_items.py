"""A page restored in Confluence comes back from our trash: Cloud, and Data Center for a team or one person.

Restoring a page, or being let into it again, does not move its last modified time, so the search for recent changes
leaves it out and only the space's own listing has it. The connectors, their clients and the entities processor are
real; Confluence is the stub the sync tests use, and our store keeps what a sync deletes in the trash
(``tests/support/trash_store.py``).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import pytest
import test_confluence_cloud_sync_behaviour as cloud
import test_confluence_dc_personal_sync_behaviour as dc_personal
import test_confluence_dc_team_sync_behaviour as dc_team
from atlassian_behaviour_fakes import AtlassianApiStub, json_response
from test_confluence_cloud_sync_behaviour import (  # noqa: F401 - the fixtures, used by name
    _fresh_notice_memory,
    api,
)

from tests.support.trash_store import LIVE, TRASH, RestoredItemContract, TrashWorld

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import httpx


class _Space:
    """The space ENG with the pages home and plan; plan has a file. ``shown`` is what its listing holds, and the search
    leaves out the ``archived`` ones."""

    item = "11"
    file = "att2"
    version_step = 0

    def __init__(self, stub: AtlassianApiStub, connector_id: str) -> None:
        self.stub = stub
        self.trash = TrashWorld(connector_id)
        self.creator = self.trash.add_user("creator@example.com")
        self.shown = {"10": self.page("10"), "11": self.page("11")}
        self.changed = list(self.shown.values())      # what the search for recent changes returns
        self.archived: set[str] = set()
        self.connector: Any = None

    def page(self, page_id: str) -> dict[str, Any]:
        raise NotImplementedError

    def answer(self, pages: list[dict[str, Any]]) -> dict[str, Any]:
        raise NotImplementedError

    def search(self, request: httpx.Request) -> httpx.Response:
        """The content search: what changed since the last sync, or the pages it asks for by id or by title."""
        cql = AtlassianApiStub.query(request)["cql"]
        if cql.startswith("title IN"):
            return json_response(self.answer([p for p in self.shown.values() if f'"{p["title"]}"' in cql]))
        if not cql.startswith("type=page"):
            return json_response(self.answer([]))
        by_id = re.search(r"(?<!NOT \()\bid in \(([^)]*)\)", cql)
        found = [self.shown.get(i.strip()) for i in by_id.group(1).split(",")] if by_id else self.changed
        left_out = re.search(r"NOT \(id in \(([^)]*)\)", cql)
        hidden = {i.strip() for i in left_out.group(1).split(",")} if left_out else set()
        return json_response(self.answer([p for p in found if p and p["id"] not in hidden | self.archived]))

    async def sync(self) -> None:
        await self.run()
        self.changed = []

    async def full_sync(self) -> None:
        self.trash.graph.sync_points.clear()
        self.changed = list(self.shown.values())
        run = self.trash.processor.begin_full_sync_run(self.connector.connector_id)
        await self.sync()
        self.trash.processor.end_full_sync_run(self.connector.connector_id, run)

    async def run(self) -> None:
        raise NotImplementedError

    def delete(self) -> None:
        del self.shown["11"]

    def restore(self) -> None:
        self.shown["11"] = self.page("11")

    def filter_pages(self, values: dict[str, Any]) -> None:
        raise NotImplementedError

    def in_the_audit_log(self, item: str) -> None:
        """The log now names this page. One person's sync does not read it."""

    def where(self, *items: str) -> list[str | None]:
        return [self.trash.where(item) for item in items]


class _Cloud(_Space):
    space = "77"
    nobody = {"results": []}

    def __init__(self, stub: AtlassianApiStub) -> None:
        super().__init__(stub, cloud.CONNECTOR_ID)
        stub.on("GET", f"{cloud.V2}/spaces", {
            "results": [{"id": self.space, "key": "ENG", "name": "Engineering"}], "_links": {"base": cloud.WIKI},
        })
        self.space_access(self.nobody)
        stub.on("GET", f"{cloud.V1}/content/search", self.search)
        stub.on("GET", f"{cloud.V2}/spaces/77/pages", lambda _r: json_response(cloud.in_space(*self.shown)))
        stub.on("GET", f"{cloud.V2}/spaces/77/blogposts", cloud.in_space())
        stub.on("GET", f"{cloud.V1}/audit", {"results": [], "size": 0})
        cloud.serve_bodies(stub)

    def page(self, page_id: str) -> dict[str, Any]:
        return cloud.v1_page(page_id, attachments=[cloud.SPEC] if page_id == "11" else None)

    def answer(self, pages: list[dict[str, Any]]) -> dict[str, Any]:
        return cloud.search_page(pages)

    async def run(self) -> None:
        if self.connector is None:
            self.connector, _ = await cloud.ready_connector(self.trash.processor, self.trash.provider)
        spaces = await self.connector._sync_spaces()
        await self.connector._sync_spaces_content(spaces)
        await self.connector._sync_permission_changes_from_audit_log(spaces)

    def in_the_audit_log(self, item: str) -> None:
        named = [{"objectType": "Page", "name": self.shown[item]["title"]}, {"objectType": "Space", "name": "ENG"}]
        self.stub.on("GET", f"{cloud.V1}/audit", {
            "results": [{"category": "Permissions", "associatedObjects": named}], "size": 1,
        })

    def space_access(self, answer: object) -> None:
        self.stub.on("GET", f"{cloud.V2}/spaces/{self.space}/permissions", answer)

    def filter_pages(self, values: dict[str, Any]) -> None:
        self.connector.sync_filters = type(self.connector.sync_filters).from_dict(values)

    def restrictions(self) -> dict[str, Any]:
        return {"results": []}

    def restrict(self, answer: object) -> None:
        self.stub.on_suffix("GET", "/restriction", answer)


class _DataCenter(_Space):
    harness: Any

    def __init__(self, stub: AtlassianApiStub) -> None:
        super().__init__(stub, self.harness.CONNECTOR_ID)
        stub.on("GET", f"{self.harness.API}/content/search", self.search)
        stub.on("GET", f"{self.harness.API}/content", self._database)

    def page(self, page_id: str) -> dict[str, Any]:
        return self.harness.content(page_id, attachments=[self.harness.attachment(self.file)] if page_id == "11" else None)

    def answer(self, pages: list[dict[str, Any]]) -> dict[str, Any]:
        return self.harness.listing(pages)

    def _database(self, request: httpx.Request) -> httpx.Response:
        asked = AtlassianApiStub.query(request)
        archived = asked.get("status") == "archived"
        return json_response(self.answer([
            page for item, page in self.shown.items() if asked["type"] == "page" and archived == (item in self.archived)
        ]))

    async def run(self) -> None:
        if self.connector is None:
            self.connector = await self.harness.make_connector(self.stub, self.trash.processor, self.trash.provider)
            self.stub.on("GET", f"{self.harness.API}/space", self._spaces())
        await self.connector.run_sync()

    def filter_pages(self, values: dict[str, Any]) -> None:
        self.connector.config_service.config["filters"] = {"sync": {"values": values}}


class _DataCenterTeam(_DataCenter):
    harness = dc_team
    space = "10"
    nobody = json_response([])

    def space_access(self, answer: object) -> None:
        self.stub.on("GET", f"{dc_team.API}/space/ENG/permissions", answer)

    def in_the_audit_log(self, item: str) -> None:
        named = [{"type": "Page", "id": item, "name": "Plan"}, {"type": "Space", "id": self.space, "name": "ENG"}]
        self.stub.on("GET", dc_team.AUDIT, {
            "entities": [{"type": {"category": "Pages and blogs", "action": "Page restored"}, "affectedObjects": named}],
            "pagingInfo": {"lastPage": True},
        })
        self.stub.on("GET", f"{dc_team.API}/content/{item}", {**self.shown[item], "type": "page"})

    def _spaces(self) -> dict[str, Any]:
        return {"results": [dc_team.space("ENG", 10)], "_links": {"base": dc_team.BASE}}

    def restrictions(self) -> dict[str, Any]:
        return dc_team.restricted_to()

    def restrict(self, answer: object) -> None:
        self.stub.on_suffix("GET", "/restriction/byOperation/read", answer)


class _DataCenterPersonal(_DataCenter):
    harness = dc_personal

    def _spaces(self) -> dict[str, Any]:
        return dc_personal.space_page([dc_personal.space("ENG", 10)])


@pytest.fixture(params=[_Cloud, _DataCenterTeam, _DataCenterPersonal], ids=["cloud", "dc-team", "dc-personal"])
def source(request: pytest.FixtureRequest) -> _Space:
    return request.param(request.getfixturevalue("api" if request.param is _Cloud else "atlassian_api"))


class TestConfluence(RestoredItemContract):
    async def test_its_file_comes_back_with_it(self, source: _Space) -> None:
        await self.deleted_at_the_source(source)
        assert source.where(source.file) == [TRASH]

        source.restore()
        await source.sync()

        assert source.where(source.item, source.file) == [LIVE, LIVE]
        assert source.trash.indexed_again(source.file)
        assert source.trash.inherits_from(source.file) == {source.item}

    async def test_a_page_a_filter_now_leaves_out_stays(self, source: _Space) -> None:
        await self.deleted_at_the_source(source)
        source.filter_pages({"page_ids": {"operator": "not_in", "type": "list", "value": [source.item]}})

        source.restore()
        source.in_the_audit_log(source.item)
        await source.sync()

        assert source.where(source.item, source.file) == [TRASH, TRASH]
        assert source.trash.events == []


@pytest.mark.parametrize("kind", [_Cloud, _DataCenterTeam], ids=["cloud", "dc-team"])      # one person's reads none
async def test_a_page_whose_restrictions_cannot_be_read_waits_until_they_can(
    kind: type[_Space], request: pytest.FixtureRequest,
) -> None:
    source = kind(request.getfixturevalue("api" if kind is _Cloud else "atlassian_api"))
    await TestConfluence().deleted_at_the_source(source)
    readable = source.restrictions()

    source.restore()
    source.restrict(json_response({"message": "Service Unavailable"}, status=503))
    await source.sync()
    assert source.where(source.item) == [TRASH]

    source.restrict(readable)
    await source.sync()
    assert source.where(source.item) == [LIVE]


@pytest.mark.parametrize("kind", [_Cloud, _DataCenterTeam], ids=["cloud", "dc-team"])      # one person's space is theirs alone
async def test_a_page_waits_while_the_readers_of_its_space_cannot_be_read(
    kind: type[_Space], request: pytest.FixtureRequest,
) -> None:
    """A page inherits its space, which keeps the readers it had while its permissions can't be read. One of them may be
    out of the space by now."""
    source = kind(request.getfixturevalue("api" if kind is _Cloud else "atlassian_api"))
    await TestConfluence().deleted_at_the_source(source)
    source.trash.grant_on_group(source.space, "out@example.com")

    source.space_access(json_response({"message": "Service Unavailable"}, status=503))
    source.restore()
    await source.sync()
    assert source.trash.group_readers(source.space) == {"out@example.com"}
    assert source.where(source.item, source.file) == [TRASH, TRASH]

    source.space_access(source.nobody)
    await source.sync()
    assert source.trash.group_readers(source.space) == set()
    assert source.where(source.item, source.file) == [LIVE, LIVE]


class TestAPageWaitsForItsSpaceOnEveryPath:
    """Other steps write a page too, after the search for changes held it."""

    async def waits(self, source: _Space, sync: Callable[[], Awaitable[None]]) -> None:
        source.space_access(json_response({"message": "Service Unavailable"}, status=503))
        await sync()
        assert source.where(source.item) == [TRASH]

        source.space_access(source.nobody)
        await sync()
        assert source.where(source.item) == [LIVE]

    @pytest.mark.parametrize("kind", [_Cloud, _DataCenterTeam], ids=["cloud", "dc-team"])
    async def test_named_in_the_audit_log(self, kind: type[_Space], request: pytest.FixtureRequest) -> None:
        """A sync ends by reading again the access of the pages the audit log names. Data Center's names a restored one."""
        source = kind(request.getfixturevalue("api" if kind is _Cloud else "atlassian_api"))
        await TestConfluence().deleted_at_the_source(source)
        source.restore()
        source.in_the_audit_log(source.item)

        await self.waits(source, source.sync)

    async def test_the_homepage_of_its_space(self, atlassian_api: AtlassianApiStub) -> None:
        """Data Center reads it by id when the search does not return it."""
        source = _DataCenterTeam(atlassian_api)
        await TestConfluence().deleted_at_the_source(source)
        source.restore()
        space = {**dc_team.space("ENG", 10), "homepage": {"id": source.item, "title": "Plan"}}
        atlassian_api.on("GET", f"{dc_team.API}/space", {"results": [space], "_links": {"base": dc_team.BASE}})
        atlassian_api.on("GET", f"{dc_team.API}/content/{source.item}", source.page(source.item))

        await self.waits(source, source.sync)

    async def test_archived(self, atlassian_api: AtlassianApiStub) -> None:
        """The search leaves it out, so a full sync of Data Center reads its access by id."""
        source = _DataCenterTeam(atlassian_api)
        await TestConfluence().deleted_at_the_source(source)
        source.restore()
        source.archived.add(source.item)

        await self.waits(source, source.full_sync)
