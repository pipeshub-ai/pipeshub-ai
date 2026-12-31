"""SharePoint Online: a group is made after the run had read the groups, or goes while it reads them, over the two sites of
``test_sharepoint_online_sync_behaviour``.

SharePoint makes a group for every sharing link, and a run reads all groups before the first file. The store drops a
grant to a group it does not hold, and Graph's change list does not name the file again.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

import pytest
from aiolimiter import AsyncLimiter
from ms_graph_fakes import graph_error, page
from sharepoint_behaviour_fakes import (
    DRIVE_ID,
    LIBRARY_REST,
    SITE_ID,
    SP_HOST,
    delta_path,
    delta_url,
    drive_path,
    drive_payload,
    file_item,
    guid_etag,
    left_out,
    ready_connector,
    rest_results,
    role_assignment,
    root_item,
    route_sharepoint_http,
    serve_item,
    serve_library_permissions,
    serve_site_pages_permissions,
    sp_group,
    sp_user,
)
from test_sharepoint_online_sync_behaviour import (
    ADMIN_FOLDER_ID,
    EEEU_CLAIM,
    M365_GROUP_ID,
    OPS_DRIVE,
    SECURITY_GROUP_ID,
    SHARED_PDF_ID,
    SITE_REST,
    delta_pages,
    groups_delta_url,
    rest_users,
    serve_eng_and_ops,
    serve_group,
    serve_groups_delta,
    user_member,
)

from app.connectors.sources.microsoft.sharepoint_online.sync_health import (
    SharePointSyncIncomplete,
)
from app.exceptions.graph_db_exceptions import GraphQueryError
from app.models.permission import EntityType

if TYPE_CHECKING:
    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

ANA, BO, RAJ = sp_user(11, "ana@contoso.com"), sp_user(12, "bo@contoso.com"), sp_user(13, "raj@contoso.com")
MEMBERS, LINK = f"{SITE_ID}-5", f"{SITE_ID}-31"
LINK_TITLE = "SharingLinks.0f6e.OrganizationEdit.9a1b"
GROUPS = f"{SITE_REST}/sitegroups"
MEMBERS_PEOPLE, LINK_PEOPLE = f"{GROUPS}/GetById(5)/users", f"{GROUPS}/GetById(31)/users"
SECURITY_CLAIM = {"LoginName": f"c:0t.c|tenant|{SECURITY_GROUP_ID}", "Title": "Project X", "PrincipalType": 4}
M365_CLAIM = {"LoginName": f"c:0o.c|federateddirectoryclaimprovider|{M365_GROUP_ID}", "Title": "Project X Members", "PrincipalType": 4}


@pytest.fixture(autouse=True)
def no_pace(monkeypatch: pytest.MonkeyPatch) -> None:
    """The connector's own requests a second are not what these tests are about."""
    async def at_once(*_: object) -> None:
        return None

    monkeypatch.setattr("app.sources.client.resilience.ResiliencePolicy.acquire", at_once)
    monkeypatch.setattr(AsyncLimiter, "acquire", at_once)


@pytest.fixture
def api(cloud: Any, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    """plan.pdf and offer.pdf have permissions of their own; the listing of Eng's groups knows group 5 alone."""
    route_sharepoint_http(monkeypatch, cloud)
    cloud.on("GET", drive_path(), page([drive_payload()]))
    cloud.on("GET", f"/v1.0/drives/{DRIVE_ID}/root", root_item())
    serve_site_pages_permissions(cloud)
    serve_eng_and_ops(cloud)
    serve_library_permissions(cloud, unique_items=((9, SHARED_PDF_ID), (7, ADMIN_FOLDER_ID)))
    cloud.on("GET", delta_path(OPS_DRIVE), page([], delta_link=delta_url("o1", OPS_DRIVE)))
    delta_pages(cloud, {None: page([root_item(), plan(), offer()], delta_link=delta_url("d1")), "d1": page([], delta_link=delta_url("d1"))})
    for item in ("i1", "i2"):
        serve_item(cloud, item, [])
    cloud.on("GET", f"/v1.0/directoryObjects/{SECURITY_GROUP_ID}", {"@odata.type": "#microsoft.graph.group", "id": SECURITY_GROUP_ID})
    open_to(cloud, sp_group(5, "Eng Members"), sp_group(31, LINK_TITLE))
    return cloud


@pytest.fixture
async def connector(api: Any, db: Any, checkpoints: Any, monkeypatch: pytest.MonkeyPatch) -> SharePointConnector:  # noqa: ANN401
    """Over a store that keeps no grant to a group it does not hold, as the real one."""
    save, update = db.on_new_records, db.on_updated_record_permissions

    def kept(grants: list[Any]) -> list[Any]:
        return [g for g in grants if g.entity_type != EntityType.GROUP or g.external_id in db.user_groups]

    async def on_new_records(items: list[Any], **options: Any) -> None:  # noqa: ANN401
        await save([(record, kept(grants)) for record, grants in items], **options)

    async def on_updated_record_permissions(record: Any, grants: list[Any]) -> None:  # noqa: ANN401
        await update(record, kept(grants))

    monkeypatch.setattr(db, "on_new_records", on_new_records)
    monkeypatch.setattr(db, "on_updated_record_permissions", on_updated_record_permissions)
    return await ready_connector(api, db, checkpoints)


def plan(version: int = 1) -> dict[str, Any]:
    return file_item("i1", "plan.pdf", etag=guid_etag(SHARED_PDF_ID, version))


def offer() -> dict[str, Any]:
    return file_item("i2", "offer.pdf", etag=guid_etag(ADMIN_FOLDER_ID))


def open_to(api: Any, *principals: dict[str, Any]) -> None:  # noqa: ANN401
    """plan.pdf is; offer.pdf always to the members group."""
    api.on("GET", f"{LIBRARY_REST}/items(9)/roleassignments", rest_results(*(role_assignment(p, "Read") for p in principals)))
    api.on("GET", f"{LIBRARY_REST}/items(7)/roleassignments", rest_results(role_assignment(sp_group(5, "Eng Members"), "Read")))


def listed(api: Any, *group_ids: int) -> None:  # noqa: ANN401
    listings(api, group_ids)


def listings(api: Any, *each: tuple[int, ...]) -> None:  # noqa: ANN401
    """What the site's groups are, each time they are asked for; the last answer stays."""
    api.on("GET", GROUPS, [rest_users(*(sp_group(n, LINK_TITLE if n == 31 else "Eng Members") for n in ids)) for ids in each])


def readers(db: Any, item: str = "i1") -> set[str]:  # noqa: ANN401
    """Who may open the file through what is stored."""
    return {email for grant in db.record_permissions[item] for email in db.user_groups.get(grant.external_id, [grant.email])}


class TestASharingLink:
    async def test_whoever_opened_the_link_reads_the_file_after_the_same_run(self, connector, api, db) -> None:
        api.on("GET", LINK_PEOPLE, rest_users(RAJ))

        await connector.run_sync()

        assert readers(db) == {"ana@contoso.com", "raj@contoso.com"}
        assert readers(db, "i2") == {"ana@contoso.com"}

    async def test_every_page_of_its_people_is_read_once_for_all_files_that_name_it(self, connector, api, db) -> None:
        open_to(api, sp_group(31, LINK_TITLE))
        api.on("GET", f"{LIBRARY_REST}/items(7)/roleassignments", rest_results(role_assignment(sp_group(31, LINK_TITLE), "Read")))
        api.on("GET", LINK_PEOPLE, [
            rest_results(BO, next_url=f"https://{SP_HOST}{LINK_PEOPLE}?$skiptoken=2"), rest_users(RAJ),
        ])

        await connector.run_sync()

        assert readers(db) == readers(db, "i2") == {"bo@contoso.com", "raj@contoso.com"}
        assert len(api.calls("GET", LINK_PEOPLE)) == 2

    async def test_when_its_people_cannot_be_read_the_next_run_adds_them(self, connector, api, db) -> None:
        """The file gets everything else that was read, and nobody through the link; the run says so."""
        api.on("GET", LINK_PEOPLE, graph_error(403, "accessDenied"))

        with left_out(connector, rf"members of new group {LINK_TITLE}.*403"):
            await connector.run_sync()
        assert readers(db) == {"ana@contoso.com"} and LINK in {g.external_id for g in db.record_permissions["i1"]}

        listed(api, 5, 31)
        api.on("GET", LINK_PEOPLE, rest_users(RAJ))
        await connector.run_sync()
        assert readers(db) == {"ana@contoso.com", "raj@contoso.com"}

    async def test_somebody_taken_off_the_file_loses_it_also_when_the_link_cannot_be_read(self, connector, api, db) -> None:
        open_to(api, sp_group(5, "Eng Members"), BO)
        await connector.run_sync()
        assert readers(db) == {"ana@contoso.com", "bo@contoso.com"}

        open_to(api, sp_group(5, "Eng Members"), sp_group(31, LINK_TITLE))
        api.on("GET", LINK_PEOPLE, graph_error(403, "accessDenied"))
        delta_pages(api, {"d1": page([plan()], delta_link=delta_url("d2"))})
        with left_out(connector, "members of new group"):
            await connector.run_sync()

        assert readers(db) == {"ana@contoso.com"}

    async def test_a_link_that_is_gone_again_is_no_failure(self, connector, api, db) -> None:
        api.on("GET", LINK_PEOPLE, graph_error(404, "-2146232832, Microsoft.SharePoint.SPException"))

        await connector.run_sync()

        assert readers(db) == {"ana@contoso.com"}
        assert len(api.calls("GET", LINK_PEOPLE)) == 1

    async def test_its_people_lose_the_file_when_it_is_deleted_before_the_next_run(self, connector, api, db) -> None:
        api.on("GET", LINK_PEOPLE, rest_users(RAJ))
        await connector.run_sync()

        await connector.run_sync()

        assert readers(db) == {"ana@contoso.com"}

    async def test_a_new_group_open_to_everyone_opens_the_file_to_them(self, connector, api, db, monkeypatch) -> None:
        api.on("GET", LINK_PEOPLE, rest_users({"Id": 2, "LoginName": EEEU_CLAIM, "PrincipalType": 4}))

        await connector.run_sync()
        assert "sharepoint-everyone-except-external" in {g.external_id for g in db.record_permissions["i1"]}

        listed(api, 5, 31)
        await connector.run_sync()
        assert [api.query(r).get("token") for r in api.calls("GET", delta_path())] == [None, "d1"], "known by now, and as it was"


class TestAGroupThatGoesWhileTheyAreRead:
    """The run listed it, and SharePoint has it no more when the run asks for its people: a sharing link that is removed takes its group with it."""

    async def shared(self, connector: Any, api: Any, db: Any) -> None:  # noqa: ANN401
        """Raj opened the link to plan.pdf, Bo is a member of the site, and a run has read it all."""
        listed(api, 5, 31)
        api.on("GET", LINK_PEOPLE, rest_users(RAJ))
        api.on("GET", MEMBERS_PEOPLE, rest_users(ANA, BO))
        await connector.run_sync()
        assert readers(db) == {"ana@contoso.com", "bo@contoso.com", "raj@contoso.com"}

    async def run_without(self, connector: Any, *titles: str) -> None:  # noqa: ANN401
        """A run that says it could not read the people of these groups, and of no other."""
        with contextlib.suppress(SharePointSyncIncomplete):
            await connector.run_sync()
        problems = [p.partition(" on site ")[0] for p in connector._health.problems]
        assert [p for p in problems if "SharePoint group" in p] == [f"members of SharePoint group {title}" for title in titles]

    @pytest.mark.parametrize("answer", [404, 400, 403])
    async def test_nobody_is_left_in_it_whatever_the_answer_for_its_people_was(self, connector, api, db, answer) -> None:
        await self.shared(connector, api, db)
        listings(api, (5, 31), (5,))
        api.on("GET", LINK_PEOPLE, graph_error(answer, "-2146232832, Microsoft.SharePoint.SPException"))

        await connector.run_sync()

        assert readers(db) == {"ana@contoso.com", "bo@contoso.com"} and db.user_groups[LINK] == []
        asked = len(api.calls("GET", LINK_PEOPLE))
        await connector.run_sync()
        assert len(api.calls("GET", LINK_PEOPLE)) == asked

    async def test_the_groups_are_listed_once_more_however_many_go(self, connector, api, db) -> None:
        await self.shared(connector, api, db)
        listings(api, (5, 31, 32, 33, 34), (5, 33))
        for gone in (31, 32, 34):
            api.on("GET", f"{SITE_REST}/sitegroups/GetById({gone})/users", graph_error(404, "-2146232832"))
        api.on("GET", f"{SITE_REST}/sitegroups/GetById(33)/users", rest_users(RAJ))
        before = len(api.calls("GET", GROUPS))

        await connector.run_sync()
        assert len(api.calls("GET", GROUPS)) - before == 2

        await connector.run_sync()
        assert len(api.calls("GET", GROUPS)) - before == 3, "and once in an hour in which none goes"

    async def test_a_new_connector_is_through_with_its_first_run(self, connector, api, db) -> None:
        listings(api, (5, 31), (5,))
        open_to(api, sp_group(5, "Eng Members"))
        api.on("GET", LINK_PEOPLE, graph_error(404, "-2146232832"))

        await connector.run_sync()
        await connector.run_sync()

        assert LINK not in db.user_groups
        assert [api.query(r).get("token") for r in api.calls("GET", delta_path())] == [None, "d1"], "the changes alone, the second time"

    async def test_a_file_it_opened_to_the_company_is_closed_in_that_run(self, connector, api, db) -> None:
        listed(api, 5, 31)
        api.on("GET", LINK_PEOPLE, rest_users({"Id": 2, "LoginName": EEEU_CLAIM, "PrincipalType": 4}))
        await connector.run_sync()
        assert "sharepoint-everyone-except-external" in {g.external_id for g in db.record_permissions["i1"]}
        listings(api, (5, 31), (5,))
        api.on("GET", LINK_PEOPLE, graph_error(404, "-2146232832"))
        open_to(api, sp_group(5, "Eng Members"))

        await connector.run_sync()

        assert {g.external_id for g in db.record_permissions["i1"]} == {MEMBERS}

    @pytest.mark.parametrize("answer", [404, 403])
    @pytest.mark.parametrize("pages", [1, 2])
    async def test_one_that_is_listed_still_was_not_read(self, connector, api, db, answer, pages) -> None:
        await self.shared(connector, api, db)
        members, link = sp_group(5, "Eng Members"), sp_group(31, LINK_TITLE)
        api.on("GET", GROUPS, [rest_users(members, link)] if pages == 1 else 2 * [
            rest_results(members, next_url=f"https://{SP_HOST}{GROUPS}?$skiptoken=2"), rest_users(link)])
        api.on("GET", LINK_PEOPLE, graph_error(answer, "accessDenied"))

        await self.run_without(connector, LINK_TITLE)

        assert readers(db) == {"ana@contoso.com", "bo@contoso.com", "raj@contoso.com"}

    @pytest.mark.parametrize("answer", [404, 403])
    @pytest.mark.parametrize("pages", [1, 2])
    async def test_without_the_second_listing_it_counts_as_not_read(self, connector, api, db, answer, pages) -> None:
        """Bo has left the site: what was read is written all the same."""
        await self.shared(connector, api, db)
        members, link, refused = sp_group(5, "Eng Members"), sp_group(31, LINK_TITLE), graph_error(answer, "accessDenied")
        api.on("GET", GROUPS, [rest_users(members, link), refused] if pages == 1 else [
            rest_users(members, link), rest_results(members, next_url=f"https://{SP_HOST}{GROUPS}?$skiptoken=2"), refused])
        api.on("GET", LINK_PEOPLE, graph_error(404, "-2146232832"))
        api.on("GET", MEMBERS_PEOPLE, rest_users(ANA))

        await self.run_without(connector, LINK_TITLE)

        assert readers(db) == {"ana@contoso.com", "raj@contoso.com"}

    async def test_beside_one_that_is_refused_only_that_one_counts_as_unread(self, connector, api, db) -> None:
        """What names the others is written as ever."""
        await self.shared(connector, api, db)
        listings(api, (5, 7, 31), (5, 7))
        api.on("GET", LINK_PEOPLE, graph_error(404, "-2146232832"))
        api.on("GET", f"{SITE_REST}/sitegroups/GetById(7)/users", graph_error(403, "accessDenied"))
        open_to(api, sp_group(5, "Eng Members"))

        with left_out(connector):
            await connector.run_sync()

        (problem,) = connector._health.problems
        assert problem.startswith("members of SharePoint group") and connector._health.access_unread == {SITE_ID}
        assert connector._unreadable_site_groups == {SITE_ID: {"7"}}
        assert readers(db) == {"ana@contoso.com", "bo@contoso.com"} and db.user_groups[LINK] == []

    async def test_a_site_that_moved_keeps_the_people_of_all_its_groups(self, connector, api, db) -> None:
        """Its old address answers 404 for each of them, and for their list."""
        await self.shared(connector, api, db)
        moved = graph_error(404, "404 FILE NOT FOUND")
        api.on("GET", GROUPS, [rest_users(sp_group(5, "Eng Members"), sp_group(31, LINK_TITLE)), moved])
        for people in (MEMBERS_PEOPLE, LINK_PEOPLE):
            api.on("GET", people, moved)

        await self.run_without(connector, "Eng Members", LINK_TITLE)

        assert readers(db) == {"ana@contoso.com", "bo@contoso.com", "raj@contoso.com"}


class TestWhatStaysUnknown:
    async def test_a_site_whose_groups_were_not_listed_answers_for_none_of_them(self, connector, api, db) -> None:
        api.on("GET", LINK_PEOPLE, rest_users(RAJ))
        api.on("GET", f"{SITE_REST}/sitegroups", graph_error(403, "accessDenied"))

        with left_out(connector, "SharePoint groups of site Eng"):
            await connector.run_sync()

        assert "i1" not in db.records and not api.calls("GET", LINK_PEOPLE)

    async def test_a_listed_group_that_could_not_be_read_is_not_asked_for_again(self, connector, api, db) -> None:
        listed(api, 5, 31)
        api.on("GET", LINK_PEOPLE, graph_error(403, "accessDenied"))

        with left_out(connector, "permissions in library"):
            await connector.run_sync()

        assert "i1" not in db.records and len(api.calls("GET", LINK_PEOPLE)) == 1

    async def test_a_reindex_reads_no_group(self, connector, api, db) -> None:
        """It lists none, and it does not know which accounts are blocked."""
        open_to(api, sp_group(5, "Eng Members"))
        await connector.run_sync()
        edited = plan(2)
        edited["parentReference"]["siteId"] = SITE_ID
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/i1", edited)

        for principal in (sp_group(31, LINK_TITLE), SECURITY_CLAIM):
            open_to(api, principal)
            await connector.reindex_records([db.records["i1"]])

        assert not api.calls("GET", LINK_PEOPLE) and not api.calls("GET", f"/v1.0/groups/{SECURITY_GROUP_ID}")
        assert not {LINK, SECURITY_GROUP_ID} & set(db.user_groups)


@pytest.mark.parametrize(("claim", "group_id"), [(SECURITY_CLAIM, SECURITY_GROUP_ID), (M365_CLAIM, M365_GROUP_ID)], ids=["security", "m365"])
class TestAnEntraGroup:
    async def test_its_people_read_the_file_after_the_same_run(self, connector, api, db, claim, group_id) -> None:
        open_to(api, sp_group(5, "Eng Members"), claim)
        api.on("GET", f"/v1.0/groups/{group_id}", {"id": group_id, "displayName": "Project X"})
        serve_group(api, group_id, [user_member("u-raj", "raj@contoso.com")])

        await connector.run_sync()

        assert readers(db) == {"ana@contoso.com", "raj@contoso.com"}
        assert [g.name for g, _ in db.user_group_writes if g.source_user_group_id == group_id] == ["Project X"]

    async def test_one_the_store_holds_is_not_read_again(self, connector, api, db, claim, group_id) -> None:
        open_to(api, claim)
        db.user_groups[group_id] = ["raj@contoso.com"]

        await connector.run_sync()

        assert readers(db) == {"raj@contoso.com"}
        assert not api.calls("GET", f"/v1.0/groups/{group_id}")

    async def test_one_graph_does_not_know_grants_nobody_and_is_asked_for_once(self, connector, api, db, claim, group_id) -> None:
        """SharePoint keeps the claims of deleted groups."""
        open_to(api, sp_group(5, "Eng Members"), claim)
        api.on("GET", f"{LIBRARY_REST}/items(7)/roleassignments", rest_results(role_assignment(claim, "Read")))
        api.on("GET", f"/v1.0/groups/{group_id}", graph_error(404, "Request_ResourceNotFound"))

        await connector.run_sync()

        assert readers(db) == {"ana@contoso.com"} and readers(db, "i2") == set()
        assert group_id not in db.user_groups
        assert len(api.calls("GET", f"/v1.0/groups/{group_id}")) == 1

    async def test_when_its_people_cannot_be_read_a_later_run_adds_them(self, connector, api, db, claim, group_id) -> None:
        open_to(api, sp_group(5, "Eng Members"), claim)
        api.on("GET", f"/v1.0/groups/{group_id}", {"id": group_id, "displayName": "Project X"})
        api.on("GET", f"/v1.0/groups/{group_id}/transitiveMembers", graph_error(403, "Authorization_RequestDenied"))
        with left_out(connector, f"members of new group {group_id}"):
            await connector.run_sync()
        assert readers(db) == {"ana@contoso.com"}

        serve_groups_delta(api, {"D1": page([{"id": group_id, "displayName": "Project X"}], delta_link=groups_delta_url("D2"))})
        serve_group(api, group_id, [user_member("u-raj", "raj@contoso.com")])
        await connector.run_sync()

        assert readers(db) == {"ana@contoso.com", "raj@contoso.com"}


async def test_a_store_that_does_not_answer_leaves_the_file_for_the_next_run(connector, api, db, monkeypatch) -> None:
    open_to(api, SECURITY_CLAIM)
    db.user_groups[SECURITY_GROUP_ID] = ["raj@contoso.com"]

    async def no_answer(*_: object, raise_on_error: bool = False) -> None:
        """As the store does: not asked to raise, it answers an outage like a group it does not hold."""
        if raise_on_error:
            raise GraphQueryError("database unavailable")

    with monkeypatch.context() as down:
        down.setattr(db, "get_user_group_by_external_id", no_answer)
        with pytest.raises(SharePointSyncIncomplete, match="item i1"):
            await connector.run_sync()
    assert "i1" not in db.records

    await connector.run_sync()
    assert readers(db) == {"raj@contoso.com"}
