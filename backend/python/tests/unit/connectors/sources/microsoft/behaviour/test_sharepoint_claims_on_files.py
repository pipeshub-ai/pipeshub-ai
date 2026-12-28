"""SharePoint Online: a tenant-wide claim that joins or leaves a SharePoint group reaches the files that name the group,
over the two sites of ``test_sharepoint_online_sync_behaviour`` (Eng with plan.pdf and budget.pdf, Ops with ops.pdf).

"Everyone except external users" sits in the members group of a public team and goes when the team is made private. It
is granted beside the group on each file with permissions of its own, and Graph's change list names none of them then.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from aiolimiter import AsyncLimiter
from ms_graph_fakes import graph_error, page
from sharepoint_behaviour_fakes import (
    DRIVE_ID,
    LIBRARY_REST,
    SITE_ID,
    deleted_item,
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
    EEEU_CLAIM,
    INHERITING_ID,
    OPS_DRIVE,
    OPS_ID,
    OPS_REST,
    SHARED_PDF_ID,
    SITE_REST,
    delta_pages,
    rest_users,
    serve_eng_and_ops,
    stored_link,
)

from app.connectors.sources.microsoft.sharepoint_online.connector import (
    PERMISSION_MODEL_VERSION,
)
from app.connectors.sources.microsoft.sharepoint_online.sync_health import (
    SharePointSyncIncomplete,
)

if TYPE_CHECKING:
    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

ANA = sp_user(11, "ana@contoso.com")
EVERYONE = {"Id": 2, "Title": "Everyone except external users", "LoginName": EEEU_CLAIM, "PrincipalType": 4}
COMPANY = "sharepoint-everyone-except-external"
MEMBERS, GUESTBOOK = f"{SITE_ID}-5", f"{SITE_ID}-7"
CLOSED_FOLDER_ID = "cccccccc-0000-4000-8000-000000000012"


@pytest.fixture(autouse=True)
def no_pace(monkeypatch: pytest.MonkeyPatch) -> None:
    """The connector's own requests a second are not what these tests are about."""
    async def at_once(*_: object) -> None:
        return None

    monkeypatch.setattr("app.sources.client.resilience.ResiliencePolicy.acquire", at_once)
    monkeypatch.setattr(AsyncLimiter, "acquire", at_once)


@pytest.fixture
def api(cloud: Any, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    """plan.pdf was shared once, so it has permissions of its own that name the members group; budget.pdf takes the site's."""
    route_sharepoint_http(monkeypatch, cloud)
    cloud.on("GET", drive_path(), page([drive_payload()]))
    cloud.on("GET", f"/v1.0/drives/{DRIVE_ID}/root", root_item())
    serve_site_pages_permissions(cloud)
    serve_eng_and_ops(cloud)
    serve_library_permissions(cloud, unique_items=((9, SHARED_PDF_ID),))
    cloud.on("GET", f"{LIBRARY_REST}/items(9)/roleassignments", rest_results(role_assignment(sp_group(5, "Eng Members"), "Edit")))
    list_library(cloud, plan(), budget())
    for listing in (delta_path(OPS_DRIVE, OPS_ID), delta_path(OPS_DRIVE)):  # where it begins, and where its saved link goes on
        cloud.on("GET", listing, page([], delta_link=delta_url("o1", OPS_DRIVE)))
    return cloud


@pytest.fixture
async def connector(api: Any, db: Any, checkpoints: Any) -> SharePointConnector:  # noqa: ANN401
    return await ready_connector(api, db, checkpoints)


def plan() -> dict[str, Any]:
    return file_item("i1", "plan.pdf", etag=guid_etag(SHARED_PDF_ID))


def budget(name: str = "budget.pdf") -> dict[str, Any]:
    return file_item("i2", name, etag=guid_etag(INHERITING_ID))


def list_library(api: Any, *items: dict[str, Any]) -> None:  # noqa: ANN401
    """The whole library when it is asked for without a place, and nothing new since."""
    delta_pages(api, {None: page([root_item(), *items], delta_link=delta_url("d1")), "d1": page([], delta_link=delta_url("d1"))})
    for item in items:
        serve_item(api, item["id"], [])


def in_group(api: Any, *principals: dict[str, Any], group: int = 5, rest: str = SITE_REST) -> None:  # noqa: ANN401
    api.on("GET", f"{rest}/sitegroups/GetById({group})/users", rest_users(*principals))


def groups(db: Any, item: str) -> set[str]:  # noqa: ANN401
    """The groups a file names; the real store keeps no grant to a group it does not hold."""
    return {p.external_id for p in db.record_permissions[item]}


def places(api: Any, drive: str = DRIVE_ID) -> list[str | None]:  # noqa: ANN401
    """From where each listing of the library started or went on; None is its beginning."""
    return [api.query(r).get("token") for r in api.requests if api.path_of(r).endswith(f"/drives/{drive}/root/delta")]


class TestATeamMadePrivateOrPublic:
    @pytest.mark.parametrize("made", ["private", "public"])
    async def test_what_was_shared_in_it_follows_in_the_same_run(self, connector, api, db, made) -> None:
        before, after = ((EVERYONE, ANA), (ANA,)) if made == "private" else ((ANA,), (EVERYONE, ANA))
        in_group(api, *before)
        await connector.run_sync()
        assert (COMPANY in groups(db, "i1")) is (made == "private")

        in_group(api, *after)
        await connector.run_sync()

        assert groups(db, "i1") == ({MEMBERS} if made == "private" else {MEMBERS, COMPANY})
        assert db.record_permissions["i2"] == [] and db.records["i2"].inherit_permissions, "it takes the site's access"
        assert db.content_updates == [], "no text changed, so nothing is indexed again"

    async def test_only_the_site_it_happened_in_is_listed_again_and_once(self, connector, api, db) -> None:
        in_group(api, EVERYONE, ANA)
        await connector.run_sync()
        await connector.run_sync()
        assert places(api) == [None, "d1"]

        in_group(api, ANA)
        await connector.run_sync()
        await connector.run_sync()

        assert places(api) == [None, "d1", "d1", None, "d1"], "its changes as ever, and then all of it"
        assert places(api, OPS_DRIVE) == [None, "o1", "o1", "o1"]

    async def test_an_ordinary_person_in_the_group_lists_nothing_again(self, connector, api, db) -> None:
        """Whoever joins or leaves is read with the group in every run."""
        in_group(api, EVERYONE, ANA)
        await connector.run_sync()

        in_group(api, EVERYONE, ANA, sp_user(12, "bo@contoso.com"))
        await connector.run_sync()

        assert db.user_groups[MEMBERS] == ["ana@contoso.com", "bo@contoso.com"]
        assert places(api) == [None, "d1"]

    async def test_a_new_group_that_holds_the_claim_lists_nothing_again(self, connector, api, db) -> None:
        """Whatever it is given is a change of that file, which the change list names. Once known, it counts as the others."""
        await connector.run_sync()
        api.on("GET", f"{SITE_REST}/sitegroups", rest_users(sp_group(5, "Eng Members"), sp_group(7, "Guestbook")))
        in_group(api, EVERYONE, group=7)
        api.on("GET", f"{LIBRARY_REST}/items(9)/roleassignments", rest_results(role_assignment(sp_group(7, "Guestbook"), "Read")))
        delta_pages(api, {"d1": page([plan()], delta_link=delta_url("d2")), "d2": page([], delta_link=delta_url("d2")),
                          None: page([root_item(), plan()], delta_link=delta_url("d3"))})

        await connector.run_sync()
        await connector.run_sync()
        assert places(api) == [None, "d1", "d2"]
        assert groups(db, "i1") == {GUESTBOOK, COMPANY}

        in_group(api, group=7)
        await connector.run_sync()
        assert groups(db, "i1") == {GUESTBOOK}

    @pytest.mark.parametrize("made", ["before the groups were listed", "after they were listed"])
    @pytest.mark.parametrize("holds", ["the company", "one person"])
    async def test_a_group_made_in_the_hour_the_team_turns_private_opens_what_it_was_given(self, connector, api, db, holds, made) -> None:
        in_group(api, EVERYONE, ANA)
        await connector.run_sync()

        in_group(api, ANA)
        in_group(api, EVERYONE if holds == "the company" else sp_user(12, "bo@contoso.com"), group=7)
        members, guestbook = sp_group(5, "Eng Members"), sp_group(7, "Guestbook")
        api.on("GET", f"{SITE_REST}/sitegroups", rest_users(members, *([guestbook] if made.startswith("before") else [])))
        api.on("GET", f"{LIBRARY_REST}/items(9)/roleassignments",
               rest_results(role_assignment(members, "Edit"), role_assignment(guestbook, "Read")))
        delta_pages(api, {"d1": page([plan()], delta_link=delta_url("d2")), "d2": page([], delta_link=delta_url("d2")),
                          None: page([root_item(), plan(), budget()], delta_link=delta_url("d2"))})
        await connector.run_sync()
        given = {MEMBERS, GUESTBOOK} | ({COMPANY} if holds == "the company" else set())
        assert groups(db, "i1") == given

        api.on("GET", f"{SITE_REST}/sitegroups", rest_users(members, guestbook))
        await connector.run_sync()
        await connector.run_sync()
        assert groups(db, "i1") == given
        assert places(api) == [None, "d1", None, "d2", "d2"]

    async def test_a_deleted_group_takes_the_claim_with_it(self, connector, api, db) -> None:
        in_group(api, EVERYONE)
        await connector.run_sync()

        api.on("GET", f"{SITE_REST}/sitegroups", rest_users(sp_group(3, "Eng Owners")))
        in_group(api, ANA, group=3)
        for holder in (SITE_REST, f"{LIBRARY_REST}/items(9)"):
            api.on("GET", f"{holder}/roleassignments", rest_results(role_assignment(sp_group(3, "Eng Owners"), "Read")))
        await connector.run_sync()

        assert groups(db, "i1") == {f"{SITE_ID}-3"}


class TestWhatWasNotRead:
    async def test_a_site_whose_groups_cannot_be_read_waits_for_a_run_that_can(self, connector, api, db) -> None:
        in_group(api, EVERYONE, ANA)
        await connector.run_sync()
        in_group(api, ANA)
        api.on("GET", f"{SITE_REST}/sitegroups", graph_error(403, "accessDenied"))

        with left_out(connector, "SharePoint groups of site Eng"):
            await connector.run_sync()
        assert groups(db, "i1") == {MEMBERS, COMPANY}, "what is stored stays"
        assert places(api) == [None, "d1"], "and nothing is listed for it"

        api.on("GET", f"{SITE_REST}/sitegroups", rest_users(sp_group(5, "Eng Members")))
        await connector.run_sync()
        assert groups(db, "i1") == {MEMBERS}

    async def test_a_group_that_cannot_be_read_neither_counts_as_changed_nor_hides_another_ones_change(self, connector, api, db) -> None:
        api.on("GET", f"{SITE_REST}/sitegroups", rest_users(sp_group(5, "Eng Members"), sp_group(7, "Guestbook")))
        in_group(api, EVERYONE, group=7)
        await connector.run_sync()

        in_group(api, group=7)
        api.on("GET", f"{SITE_REST}/sitegroups/GetById(7)/users", graph_error(403, "accessDenied"))
        with left_out(connector, "members of SharePoint group Guestbook"):
            await connector.run_sync()
        assert places(api) == [None, "d1"], "whether it still holds the claim is not known"

        in_group(api, EVERYONE, ANA)
        with left_out(connector, "members of SharePoint group Guestbook"):
            await connector.run_sync()
        assert groups(db, "i1") == {MEMBERS, COMPANY}
        assert places(api) == [None, "d1", "d1", None]

    async def test_a_group_the_list_lacked_in_that_hour_loses_the_claim_all_the_same(self, connector, api, db) -> None:
        """The answer looks whole. The site still names the group, so it is read on its own, as one made just now would be."""
        in_group(api, EVERYONE, ANA)
        await connector.run_sync()
        assert groups(db, "i1") == {MEMBERS, COMPANY}

        in_group(api, ANA)
        in_group(api, ANA, group=3)
        api.on("GET", f"{SITE_REST}/sitegroups", rest_users(sp_group(3, "Eng Owners")))
        await connector.run_sync()
        assert groups(db, "i1") == {MEMBERS}
        assert places(api) == [None, "d1", None]

        api.on("GET", f"{SITE_REST}/sitegroups", rest_users(sp_group(3, "Eng Owners"), sp_group(5, "Eng Members")))
        await connector.run_sync()
        assert groups(db, "i1") == {MEMBERS}
        assert places(api) == [None, "d1", None, "d1"], "and that was all"

    async def test_a_file_whose_access_cannot_be_read_is_asked_for_again(self, connector, api, db) -> None:
        in_group(api, EVERYONE, ANA)
        await connector.run_sync()
        in_group(api, ANA)
        api.on("GET", f"{LIBRARY_REST}/items(9)/roleassignments", graph_error(403, "accessDenied"))

        with left_out(connector, "permissions in library"):
            await connector.run_sync()
        assert groups(db, "i1") == {MEMBERS, COMPANY}

        api.on("GET", f"{LIBRARY_REST}/items(9)/roleassignments", rest_results(role_assignment(sp_group(5, "Eng Members"), "Edit")))
        await connector.run_sync()
        assert groups(db, "i1") == {MEMBERS}

    async def test_a_listing_cut_half_way_costs_no_change_and_is_done_again(self, connector, api, db) -> None:
        """What the change list names is done first, as in any run, so a deletion does not wait for the listing."""
        in_group(api, EVERYONE, ANA)
        await connector.run_sync()
        assert "i2" in db.records

        in_group(api, ANA)
        delta_pages(api, {"d1": page([deleted_item("i2")], delta_link=delta_url("d2")),
                          None: page([root_item()], next_link=delta_url("p2")), "p2": graph_error(403, "accessDenied")})
        with left_out(connector, "changes of library"):
            await connector.run_sync()
        assert "i2" not in db.records
        assert groups(db, "i1") == {MEMBERS, COMPANY}

        delta_pages(api, {"d2": page([], delta_link=delta_url("d2")),
                          None: page([root_item()], next_link=delta_url("p2")), "p2": page([plan()], delta_link=delta_url("d3"))})
        await connector.run_sync()

        assert groups(db, "i1") == {MEMBERS}
        assert places(api) == [None, "d1", None, "p2", "d2", None, "p2"]

    async def test_changes_cut_between_two_pages_do_not_cost_the_listing(self, connector, api, db) -> None:
        """The place of the second page is saved by then, and none of the changes names plan.pdf."""
        in_group(api, EVERYONE, ANA)
        await connector.run_sync()
        in_group(api, ANA)
        changes = {"d1": page([budget()], next_link=delta_url("d1b")), None: page([root_item(), plan(), budget()], delta_link=delta_url("d3"))}
        delta_pages(api, {**changes, "d1b": graph_error(403, "accessDenied")})
        with left_out(connector, "changes of library"):
            await connector.run_sync()
        delta_pages(api, {**changes, "d1b": page([], delta_link=delta_url("d2"))})

        await connector.run_sync()

        assert groups(db, "i1") == {MEMBERS}
        assert places(api) == [None, "d1", "d1b", "d1b", None]

    @pytest.mark.parametrize("times", [1, 2])
    async def test_a_new_folder_not_read_whole_in_that_hour_is_read_by_the_listing(self, connector, api, db, monkeypatch, times) -> None:
        """What is under a restored folder fails once, and the listing after the changes reads it all. It fails again there:
        the next run goes on from the same place and lists the library once more."""
        in_group(api, EVERYONE, ANA)
        await connector.run_sync()
        restored = {**budget("Old offers"), "id": "f1", "file": None, "folder": {"childCount": 1}}
        inside = {**file_item("i3", "in it.pdf"), "parentReference": {"driveId": DRIVE_ID, "id": "f1"}}
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/f1/children", page([inside]))
        serve_item(api, "f1", [])
        delta_pages(api, {"d1": page([restored], delta_link=delta_url("d2")), "d3": page([], delta_link=delta_url("d3")),
                          None: page([root_item(), plan(), budget(), restored, inside], delta_link=delta_url("d3"))})
        create, failed = connector._create_file_record, []

        async def fails_first(item: Any, *rest: Any) -> Any:  # noqa: ANN401
            if item.id == "i3" and len(failed) < times:
                failed.append(item.id)
                return None
            return await create(item, *rest)

        in_group(api, ANA)
        monkeypatch.setattr(connector, "_create_file_record", fails_first)
        with pytest.raises(SharePointSyncIncomplete, match="item i3"):
            await connector.run_sync()
        assert groups(db, "i1") == {MEMBERS}
        assert ("i3" in db.records) is (times == 1)

        await connector.run_sync()

        assert "i3" in db.records
        assert places(api) == [None, "d1", None, *(["d3"] if times == 1 else ["d1", None])]

    async def test_a_team_public_again_before_the_listing_was_through_is_listed_again(self, connector, api, db, monkeypatch) -> None:
        """By then some of its files are written for the private team, although the claims are those saved at first."""
        in_group(api, EVERYONE, ANA)
        await connector.run_sync()

        async def unreadable(*_: object) -> None:
            return None

        in_group(api, ANA)
        delta_pages(api, {"d1": page([budget()], delta_link=delta_url("d2")),
                          None: page([root_item()], next_link=delta_url("p2")), "p2": graph_error(403, "accessDenied")})
        with monkeypatch.context() as broken:
            broken.setattr(connector, "_create_file_record", unreadable)
            with pytest.raises(SharePointSyncIncomplete, match="item i2"):
                await connector.run_sync()

        in_group(api, EVERYONE, ANA)
        list_library(api, plan(), budget())
        await connector.run_sync()

        assert places(api) == [None, "d1", None, "p2", "d1", None], "the changes that failed again, and then all of it"

    async def test_the_first_listing_of_a_new_library_starts_over_when_it_was_cut(self, connector, api, db) -> None:
        in_group(api, EVERYONE, ANA)
        api.on("GET", drive_path(), page([]))
        await connector.run_sync()
        api.on("GET", drive_path(), page([drive_payload()]))
        delta_pages(api, {None: page([root_item()], next_link=delta_url("p2")), "p2": graph_error(403, "accessDenied")})
        with left_out(connector, "changes of library"):
            await connector.run_sync()
        delta_pages(api, {None: page([root_item()], next_link=delta_url("p2")), "p2": page([plan()], delta_link=delta_url("d1"))})

        await connector.run_sync()

        assert places(api) == [None, "p2", None, "p2"]
        assert groups(db, "i1") == {MEMBERS, COMPANY}


class TestAFileThatCannotBeRead:
    """A listing that came to its end is not repeated every hour for ever, for one file: in the next four runs, then once a day.
    Such a run tells the admin and the ones in between are quiet. The file keeps what it had, so none of them passes for a success."""

    AT_FIRST = [1, 2, 3, 4, 5]  # the hours in which the library is listed, before it is once a day

    @pytest.fixture
    def hours(self, connector: Any, api: Any, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
        """Hourly runs by a clock of their own: what each of them told, and which of them listed the library from its beginning."""
        now, passed = [1_800_000_000_000], [0]
        for module in (type(connector).__module__, "app.connectors.core.base.connector.connector_service"):  # its runs, and its notices
            monkeypatch.setattr(f"{module}.get_epoch_timestamp_in_ms", lambda: now[0])

        async def run(count: int, drive: str = DRIVE_ID) -> tuple[list[str], list[int]]:
            said, listed = [], []
            for _ in range(count):
                now[0] += 3_600_000
                passed[0] += 1
                before = len(places(api, drive))
                await connector.run_sync()
                said.append("; ".join(connector._health.problems))
                if None in places(api, drive)[before:]:
                    listed.append(passed[0])
            return said, listed
        run.now = now
        return run

    @pytest.fixture
    async def made_private(self, connector: Any, api: Any, db: Any) -> None:  # noqa: ANN401
        """The team is made private in the hour in which plan.pdf cannot be read any more; notes.pdf was shared once, too."""
        serve_library_permissions(api, unique_items=((9, SHARED_PDF_ID), (12, CLOSED_FOLDER_ID)))
        api.on("GET", f"{LIBRARY_REST}/items(12)/roleassignments", rest_results(role_assignment(sp_group(5, "Eng Members"), "Edit")))
        list_library(api, plan(), budget(), file_item("i3", "notes.pdf", etag=guid_etag(CLOSED_FOLDER_ID)))
        in_group(api, EVERYONE, ANA)
        await connector.run_sync()
        assert groups(db, "i1") == groups(db, "i3") == {MEMBERS, COMPANY}
        in_group(api, ANA)
        self.refuse(api)

    @staticmethod
    def refuse(api: Any) -> None:  # noqa: ANN401
        api.on("GET", f"{LIBRARY_REST}/items(9)/roleassignments", graph_error(403, "accessDenied"))

    @pytest.fixture
    async def offers(self, connector: Any, api: Any, db: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        """The folder Offers and the file in it. It was shared once and still names everybody: the team is made private in the hour in
        which the folder cannot be read any more."""
        db.keep_trash()
        folder = {**budget("Offers"), "id": "f1", "eTag": guid_etag(CLOSED_FOLDER_ID), "file": None, "folder": {"childCount": 1}}
        inside = {**file_item("i3", "in it.pdf"), "parentReference": {"driveId": DRIVE_ID, "id": "f1"}}
        serve_library_permissions(api, unique_items=((9, SHARED_PDF_ID), (12, CLOSED_FOLDER_ID)))
        self.serve_offers(api)
        list_library(api, plan(), budget(), folder, inside)
        in_group(api, EVERYONE, ANA)
        await connector.run_sync()
        in_group(api, ANA)
        self.serve_offers(api, refused=True)
        return [folder, inside]

    @staticmethod
    def serve_offers(api: Any, *, refused: bool = False) -> None:  # noqa: ANN401
        readers = rest_results(role_assignment(sp_group(5, "Eng Members"), "Edit"))
        api.on("GET", f"{LIBRARY_REST}/items(12)/roleassignments", graph_error(403, "accessDenied") if refused else readers)

    @staticmethod
    def allow(api: Any) -> None:  # noqa: ANN401
        api.on("GET", f"{LIBRARY_REST}/items(9)/roleassignments", rest_results(role_assignment(sp_group(5, "Eng Members"), "Edit")))

    async def test_all_others_are_closed_in_the_first_run_and_two_days_have_six_listings(self, made_private, hours, connector, db) -> None:
        said, listed = await hours(1)
        assert groups(db, "i3") == {MEMBERS} and groups(db, "i1") == {MEMBERS, COMPANY}

        more, again = await hours(47)

        assert listed + again == [*self.AT_FIRST, 29]
        told = [n for n, run in enumerate(said + more, 1) if run]
        assert told == [*self.AT_FIRST, 29] and all(DRIVE_ID in (said + more)[n - 1] for n in told)
        await asyncio.sleep(0)  # a notice is sent by a task of its own
        assert len(connector._notification_service.sent) == 4, "the platform keeps back a repeated one: hours 1, 2, 4 and 29"
        assert groups(db, "i3") == {MEMBERS} and groups(db, "i1") == {MEMBERS, COMPANY}

    async def test_the_quiet_runs_are_no_success_either(self, made_private, hours, connector, api) -> None:
        ends = []
        for hour in range(1, 31):
            if hour == 29:
                self.allow(api)
            await hours(1)
            ends.append(connector.full_sync_coverage().read_failed)

        assert ends == [True] * 28 + [False] * 2

    @pytest.mark.parametrize(("refused", "right_in"), [(1, 2), (2, 3), (4, 5), (5, 29), (29, 53)],
                             ids=["once", "twice", "four times", "five times", "six times, the last a day later"])
    async def test_it_is_right_with_the_first_listing_that_can_read_it(self, made_private, hours, api, db, refused, right_in) -> None:
        await hours(refused)
        self.allow(api)

        said, listed = await hours(right_in - refused)
        assert groups(db, "i1") == {MEMBERS} and listed == [right_in] and said[-1] == ""

        assert await hours(2) == (["", ""], [])

    async def test_its_next_change_is_read_as_ever(self, made_private, hours, api, db) -> None:
        """Changed while it is refused, it is asked for in every run, since the change list's place stays."""
        delta_pages(api, {"d1": page([plan()], delta_link=delta_url("d2")), "d2": page([], delta_link=delta_url("d2")),
                          None: page([root_item(), plan(), budget()], delta_link=delta_url("d3")), "d3": page([], delta_link=delta_url("d3"))})
        await hours(5)
        self.allow(api)

        await hours(1)

        assert groups(db, "i1") == {MEMBERS}

    async def test_a_restored_file_does_not_wait_for_it(self, made_private, hours, connector, api, db) -> None:
        """A file gives nobody access to another one."""
        db.keep_trash()
        await hours(5)
        await db.on_records_deleted_cascade([db.records["i2"].id], connector.connector_id)
        delta_pages(api, {"d1": page([budget()], delta_link=delta_url("d2")), "d2": page([], delta_link=delta_url("d2"))})

        assert await hours(1) == ([""], [])
        assert "i2" in db.records

    @pytest.mark.parametrize("restored_in", [1, 6])
    async def test_a_restored_file_waits_for_a_folder_that_cannot_be_read(self, offers, hours, connector, api, db, restored_in) -> None:
        """What is restored in it stays away until a listing that can read the folder: between two listings, and in the hour in which
        the team is made private, when no change names the folder."""
        listed = (await hours(restored_in - 1))[1]
        await db.on_records_deleted_cascade([db.records["i3"].id], connector.connector_id)
        delta_pages(api, {"d1": page(offers[1:], delta_link=delta_url("d2")), "d2": page([], delta_link=delta_url("d2")),
                          None: page([root_item(), plan(), budget(), *offers], delta_link=delta_url("d3")),
                          "d3": page([], delta_link=delta_url("d3"))})

        listed += (await hours(8 - restored_in))[1]
        assert listed == self.AT_FIRST and groups(db, "f1") == {MEMBERS, COMPANY} and "i3" not in db.records
        self.serve_offers(api)
        assert await hours(21) == ([""] * 21, []) and "i3" not in db.records

        assert (await hours(1))[1] == [29]
        assert "i3" in db.records and groups(db, "f1") == {MEMBERS}

    async def test_it_is_listed_again_in_an_hour_in_which_the_groups_can_be_read(self, made_private, hours, api) -> None:
        """Without them no access can be told, so the listing would be for nothing, and one of the five gone."""
        groups_of_site = f"{SITE_REST}/sitegroups"
        assert (await hours(1))[1] == [1]
        api.on("GET", groups_of_site, graph_error(503, "serviceNotAvailable"))
        assert (await hours(1))[1] == []

        api.on("GET", groups_of_site, rest_results(sp_group(5, "Eng Members")))
        assert (await hours(6))[1] == [3, 4, 5, 6]

    async def test_it_waits_also_when_the_run_no_longer_knows_the_groups(self, offers, hours, connector, api, db, monkeypatch) -> None:
        """What a library is owed does not hang on them, only the next listing does. Here they are gone as the library begins, in an
        hour between two listings."""
        assert (await hours(5))[1] == self.AT_FIRST
        await db.on_records_deleted_cascade([db.records["i3"].id], connector.connector_id)
        delta_pages(api, {"d1": page(offers[1:], delta_link=delta_url("d2")), "d2": page([], delta_link=delta_url("d2"))})
        root = connector._drive_root_id

        async def forgets(drive_id: str) -> str | None:
            connector._reset_permission_caches()
            return await root(drive_id)

        monkeypatch.setattr(connector, "_drive_root_id", forgets)

        assert (await hours(1))[1] == [] and connector.full_sync_coverage().read_failed is True
        assert "i3" not in db.records and groups(db, "f1") == {MEMBERS, COMPANY}

    @pytest.mark.parametrize("why", ["the filter changed", "the link was refused"])
    async def test_it_is_owed_nothing_more_once_it_was_listed_for_another_reason(self, offers, hours, connector, api, db, why) -> None:
        """Between two listings Offers can be read again, and in that hour the library is listed from its beginning anyway."""
        assert (await hours(6))[1] == self.AT_FIRST
        self.serve_offers(api)
        await db.on_records_deleted_cascade([db.records["i3"].id], connector.connector_id)
        refused = why == "the link was refused"
        delta_pages(api, {"d1": graph_error(410, "resyncRequired") if refused else page(offers[1:], delta_link=delta_url("d2")),
                          None: page([root_item(), plan(), budget(), *offers], delta_link=delta_url("d3")), "d3": page([], delta_link=delta_url("d3"))})
        if not refused:
            api.on("GET", "/v1.0/users", page([
                {"id": f"u{n}", "displayName": name, "mail": f"{name}@contoso.com", "accountEnabled": True} for n, name in enumerate(("ana", "bo"), 1)
            ], count=2))
            bo = {"operator": "not_in", "type": "list", "value": ["bo@contoso.com"]}
            connector.config_service.config["filters"] = {"sync": {"values": {"created_by": bo}}}

        assert await hours(1) == ([""], [7]) and connector.full_sync_coverage().read_failed is False
        assert "i3" in db.records and groups(db, "f1") == {MEMBERS}
        assert (await hours(2))[1] == []

    @pytest.mark.parametrize("ends", ["its root cannot be read", "its changes cannot be read", "the service stops"])
    async def test_an_hour_that_ends_early_leaves_it_owed(self, offers, hours, connector, api, checkpoints, ends) -> None:
        """Between two listings. What is owed stays as it was saved: such an hour is no success, and the next listing keeps its time."""
        assert (await hours(5))[1] == self.AT_FIRST
        owed = stored_link(checkpoints)["owed"]
        assert owed[0] == 5 and owed[2] == 1

        def stops(_request: Any) -> None:  # noqa: ANN401
            raise asyncio.CancelledError

        if ends == "the service stops":
            api.on("GET", delta_path(), stops)
            with pytest.raises(asyncio.CancelledError):
                await hours(1)
        else:
            api.on("GET", f"/v1.0/drives/{DRIVE_ID}/root" if "root" in ends else delta_path(), graph_error(403, "accessDenied"))
            said, listed = await hours(1)
            assert DRIVE_ID in said[0] and listed == [] and connector.full_sync_coverage().read_failed is True
        assert stored_link(checkpoints)["owed"] == owed

        api.on("GET", f"/v1.0/drives/{DRIVE_ID}/root", root_item())
        list_library(api, plan(), budget(), *offers)
        assert (await hours(23))[1] == [29]

    async def test_the_claim_moves_again_meanwhile(self, made_private, hours, api, db) -> None:
        await hours(5)
        in_group(api, EVERYONE, ANA)
        assert (await hours(1))[1] == [6] and groups(db, "i3") == {MEMBERS, COMPANY}
        in_group(api, ANA)

        said, listed = await hours(6)

        assert groups(db, "i3") == {MEMBERS} and listed == [7, 8, 9, 10, 11] and [bool(run) for run in said] == [True] * 5 + [False]

    async def test_a_claim_counts_once_all_of_its_group_is_read(self, connector, hours, api, db) -> None:
        """For two hours the people of an Entra group that is in it as well cannot be read."""
        partners = "eeeeeeee-0000-4000-8000-000000000007"
        claim = {"LoginName": f"c:0o.c|federateddirectoryclaimprovider|{partners}", "Title": "Partners", "PrincipalType": 4}
        in_group(api, ANA)
        await connector.run_sync()
        in_group(api, EVERYONE, ANA, claim)
        api.on("GET", f"/v1.0/groups/{partners}/transitiveMembers", graph_error(500, "generalException"))
        said, listed = await hours(2)
        assert all("members of SharePoint group" in run for run in said) and listed == [] and groups(db, "i1") == {MEMBERS}

        api.on("GET", f"/v1.0/groups/{partners}/transitiveMembers", page([]))

        assert await hours(1) == ([""], [3]) and groups(db, "i1") == {MEMBERS, COMPANY}

    async def test_no_other_library_is_listed_for_it(self, connector, hours, api, checkpoints) -> None:
        """After the update each library is listed once; then only the one the file is in."""
        in_group(api, ANA)
        await connector.run_sync()
        for key in (f"{SITE_ID}/{DRIVE_ID}", f"{OPS_ID}/{OPS_DRIVE}"):
            checkpoints.values_for(key).pop("readWith")
        self.refuse(api)

        assert (await hours(4, OPS_DRIVE))[1] == [1]
        assert places(api).count(None) == 1 + 4

    async def test_a_clock_that_was_ahead_does_not_stop_it(self, made_private, hours) -> None:
        await hours(5)
        hours.now[0] -= 30 * 86_400_000

        assert (await hours(1))[1] == [6]

    async def test_a_run_without_a_licence_does_not_list_for_it(self, made_private, hours, db, monkeypatch) -> None:
        await hours(1)
        with monkeypatch.context() as unlicensed:
            unlicensed.setattr(db, "skips_permission_writes", AsyncMock(return_value=True))
            assert await hours(2) == (["", ""], [])

        assert (await hours(1))[1] == [4]

    @pytest.mark.parametrize("before", ["the listing", "it is noted"])
    async def test_a_run_that_dies_lists_again(self, made_private, hours, connector, api, db, monkeypatch, before) -> None:
        """Right after the changes were saved, or at the end of the listing."""
        save = connector.drive_delta_sync_point.update_sync_point

        async def dies(key: str, sync_point_data: dict[str, Any], *rest: object) -> Any:  # noqa: ANN401
            if sync_point_data.get("owed") if before == "it is noted" else set(sync_point_data) == {"readWith", "owed", "owedDrafts"}:
                raise asyncio.CancelledError
            return await save(key, sync_point_data, *rest)

        with monkeypatch.context() as patch:
            patch.setattr(connector.drive_delta_sync_point, "update_sync_point", dies)
            with pytest.raises(asyncio.CancelledError):
                await hours(1)
        self.allow(api)

        assert (await hours(2))[1] == [2] and groups(db, "i1") == {MEMBERS}

    async def test_a_restore_held_back_by_its_own_site_has_nothing_listed_every_hour(self, connector, hours, api, db) -> None:
        """budget.pdf lies in the trash although the library has it, and no change names it: only the listing finds it, and it waits for one
        in which the permissions of the site can be read."""
        db.keep_trash()
        in_group(api, EVERYONE, ANA)
        await connector.run_sync()
        await db.on_records_deleted_cascade([db.records["i2"].id], connector.connector_id)
        in_group(api, ANA)
        roles = f"{SITE_REST}/roleassignments"
        api.on("GET", roles, graph_error(403, "accessDenied"))

        assert (await hours(27))[1] == self.AT_FIRST and "i2" not in db.records
        api.on("GET", roles, rest_results(role_assignment(sp_group(5, "Eng Members"), "Edit")))

        said, listed = await hours(3)
        assert "i2" in db.records and listed == [29] and said == ["", "", ""]


class TestWithASyncFilter:
    """The listing after a claim moved keeps to the filters as any complete one: budget.pdf is left out by each of these."""

    JUNE = 1_717_200_000_000  # 2024-06-01; the files of these tests were edited in May

    @staticmethod
    def leave_out_budget(api: Any, connector: Any, by: str) -> None:  # noqa: ANN401
        values, items = {}, [plan(), budget()]
        if by == "folder":
            api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/f1", {**budget("Old offers"), "id": "f1", "file": None, "folder": {"childCount": 1}})
            values["folder_ids"] = {"operator": "not_in", "type": "list", "value": [f"{DRIVE_ID}:f1"]}
            items[1]["parentReference"] = {"driveId": DRIVE_ID, "id": "f1"}
        elif by == "creator":
            api.on("GET", "/v1.0/users", page([
                {"id": f"u{n}", "displayName": name, "mail": f"{name}@contoso.com", "accountEnabled": True} for n, name in enumerate(("ana", "bo"), 1)
            ], count=2))
            values["created_by"] = {"operator": "not_in", "type": "list", "value": ["bo@contoso.com"]}
            items[1]["createdBy"] = {"user": {"id": "u2", "email": "bo@contoso.com"}}
        else:
            values["modified"] = {"operator": "is_after", "type": "datetime", "value": {"start": TestWithASyncFilter.JUNE, "end": None}}
            items[0]["lastModifiedDateTime"] = "2024-07-01T10:00:00Z"
        list_library(api, *items)
        connector.config_service.config["filters"] = {"sync": {"values": values}}

    @pytest.mark.parametrize("by", ["folder", "creator", "date"])
    async def test_it_writes_and_removes_nothing_else(self, connector, api, db, by) -> None:
        self.leave_out_budget(api, connector, by)
        in_group(api, EVERYONE, ANA)
        await connector.run_sync()
        stored = set(db.records)
        assert "i1" in stored and "i2" not in stored

        in_group(api, ANA)
        await connector.run_sync()

        assert groups(db, "i1") == {MEMBERS}
        assert set(db.records) == stored and db.deleted == []
        assert places(api)[-1] is None, "it was listed"


class TestWhatIsStoredAlready:
    @pytest.fixture
    async def updated(self, connector: Any, api: Any, db: Any, checkpoints: Any) -> SharePointConnector:  # noqa: ANN401
        """As an earlier version left it: the team is private by now, plan.pdf still open to the company, the link saved."""
        in_group(api, ANA)
        await connector.run_sync()
        stored_link(checkpoints).pop("readWith", None)
        db.record_permissions["i1"] = [type("Grant", (), {"external_id": COMPANY})()]
        return connector

    async def test_the_first_run_reads_every_library_once(self, updated, api, db) -> None:
        await updated.run_sync()
        await updated.run_sync()

        assert groups(db, "i1") == {MEMBERS}
        assert places(api) == [None, "d1", None, "d1"]

    async def test_without_a_licence_no_library_is_read_for_it_and_the_first_run_with_one_does(self, updated, api, db, monkeypatch) -> None:
        with monkeypatch.context() as unlicensed:
            unlicensed.setattr(db, "skips_permission_writes", AsyncMock(return_value=True))
            await updated.run_sync()
            await updated.run_sync()
        assert places(api) == [None, "d1", "d1"]

        await updated.run_sync()

        assert groups(db, "i1") == {MEMBERS}
        assert places(api) == [None, "d1", "d1", "d1", None]


@pytest.mark.parametrize("private", [False, True])
async def test_a_file_restored_in_that_hour_comes_back_once(connector, api, db, private) -> None:
    """It takes the site's access, so it is held to the end of its library, and the library's place with it."""
    db.keep_trash()
    in_group(api, EVERYONE, ANA)
    await connector.run_sync()
    await db.on_records_deleted_cascade([db.records["i2"].id], connector.connector_id)
    delta_pages(api, {"d1": page([budget()], delta_link=delta_url("d2")), None: page([root_item(), plan(), budget()], delta_link=delta_url("d3")),
                      "d2": page([], delta_link=delta_url("d2")), "d3": page([], delta_link=delta_url("d3"))})
    if private:
        in_group(api, ANA)

    await connector.run_sync()
    assert db.records["i2"].inherit_permissions and db.restored == ["i2"]
    await connector.run_sync()

    assert places(api) == ([None, "d1", None, "d3"] if private else [None, "d1", "d2"])


async def test_a_library_that_comes_back_with_a_file_from_the_trash_is_listed_once(connector, api, db) -> None:
    """Its place is saved after the file was written back, and what it was read with beside it."""
    db.keep_trash()
    in_group(api, EVERYONE, ANA)
    await connector.run_sync()
    await db.on_records_deleted_cascade([db.records["i2"].id], connector.connector_id)
    await connector._forget_library(SITE_ID, DRIVE_ID)

    await connector.run_sync()
    assert db.restored == ["i2"]
    await connector.run_sync()

    assert places(api) == [None, None, "d1"]


async def test_a_closed_folder_restored_in_that_hour_comes_back_with_its_files(connector, api, db) -> None:
    """The site's permissions cannot be read in that run, so what comes back in it waits for the next one. The listing in between
    finds the folder there already and must not lose that."""
    db.keep_trash()
    in_group(api, EVERYONE, ANA)
    offers = {**budget("Offers"), "id": "f1", "eTag": guid_etag(CLOSED_FOLDER_ID), "file": None, "folder": {"childCount": 1}}
    inside = {**file_item("i3", "in it.pdf"), "parentReference": {"driveId": DRIVE_ID, "id": "f1"}}
    everything = [root_item(), plan(), budget(), offers, inside]
    api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/f1/children", page([inside]))
    serve_library_permissions(api, unique_items=((9, SHARED_PDF_ID), (12, CLOSED_FOLDER_ID)))
    api.on("GET", f"{LIBRARY_REST}/items(12)/roleassignments", rest_results(role_assignment(ANA, "Edit")))
    serve_item(api, "f1", [])
    delta_pages(api, {None: page(everything, delta_link=delta_url("d1"))})
    await connector.run_sync()
    await db.on_records_deleted_cascade([db.records["f1"].id], connector.connector_id)
    assert not {"f1", "i3"} & set(db.records)

    in_group(api, ANA)
    delta_pages(api, {"d1": page([offers], delta_link=delta_url("d2")), None: page(everything, delta_link=delta_url("d3"))})
    roles = f"{SITE_REST}/roleassignments"
    api.on("GET", roles, graph_error(403, "accessDenied"))
    with left_out(connector, "permissions of site Eng"):
        await connector.run_sync()
    assert "f1" in db.records and "i3" not in db.records
    api.on("GET", roles, rest_results(role_assignment(sp_group(5, "Eng Members"), "Edit")))
    await connector.run_sync()

    assert {"f1", "i3"} <= set(db.records) and groups(db, "i1") == {MEMBERS}
    assert places(api) == [None, "d1", None, "d1", None]


async def test_each_site_answers_for_its_own_groups(connector, api, db) -> None:
    """Group numbers are only unique within a site: Ops has another group 5."""
    api.on("GET", f"{OPS_REST}/sitegroups", rest_users(sp_group(5, "Ops Members")))
    in_group(api, ANA, rest=OPS_REST)
    in_group(api, EVERYONE, ANA)
    await connector.run_sync()

    in_group(api, EVERYONE, ANA, rest=OPS_REST)
    await connector.run_sync()

    assert places(api) == [None, "d1"]
    assert places(api, OPS_DRIVE) == [None, "o1", None]


class TestANewPermissionModel:
    """The rules an item's access is read with change with an update; what is stored was read with the old ones."""

    OPS = f"{OPS_ID}/{OPS_DRIVE}"

    @pytest.fixture
    async def updated(self, connector: Any, checkpoints: Any) -> SharePointConnector:  # noqa: ANN401
        """Read completely by an earlier version, which knew the claims already."""
        await connector.run_sync()
        for library in (stored_link(checkpoints), checkpoints.values_for(self.OPS)):
            library["readWith"] = [entry.replace(f"model:{PERMISSION_MODEL_VERSION}", "model:2") for entry in library["readWith"]]
        return connector

    async def test_every_library_is_read_once(self, updated, api) -> None:
        for _ in range(3):
            await updated.run_sync()

        assert places(api) == [None, "d1", None, "d1", "d1"]
        assert places(api, OPS_DRIVE) == [None, "o1", None, "o1", "o1"]

    async def test_a_site_that_cannot_be_read_holds_up_no_other(self, updated, api) -> None:
        api.on("GET", drive_path(OPS_ID), graph_error(423, "resourceLocked"))
        for _ in range(3):
            with left_out(updated, "libraries of site"):
                await updated.run_sync()
        assert places(api) == [None, "d1", None, "d1", "d1"]

        api.on("GET", drive_path(OPS_ID), page([drive_payload(OPS_DRIVE, "Ops Docs")]))
        await updated.run_sync()
        assert places(api, OPS_DRIVE) == [None, "o1", None], "its turn comes when it can be read"

    async def test_a_run_that_is_stopped_goes_on_with_the_libraries_it_had_not_read(self, updated, api, db, checkpoints) -> None:
        def stop(_: Any) -> None:  # noqa: ANN401
            raise asyncio.CancelledError

        api.on("GET", delta_path(OPS_DRIVE, OPS_ID), stop)
        with pytest.raises(asyncio.CancelledError):
            await updated.run_sync()
        api.on("GET", delta_path(OPS_DRIVE, OPS_ID), page([], delta_link=delta_url("o2", OPS_DRIVE)))

        await (await ready_connector(api, db, checkpoints)).run_sync()

        assert places(api) == [None, "d1", None, "d1"]
        assert places(api, OPS_DRIVE) == [None, "o1", None, "o1", None]
