"""SharePoint Online: "Reindex" pressed while a sync runs, or twice at once, over the two sites of ``test_sharepoint_online_sync_behaviour``.

Both work on one connector. What a sync notes while it reads (which groups a site has, which of them hold the whole company, what it could not
read) is the sync's own, and so is what a reindex notes. A reindex writes nothing once a sync has started, as in the product (``reindex``).
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import weakref
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from aiolimiter import AsyncLimiter
from azure.core.exceptions import ClientAuthenticationError
from ms_graph_fakes import graph_error, page
from sharepoint_behaviour_fakes import (
    DRIVE_ID,
    LIBRARY_REST,
    SITE_ID,
    delta_path,
    delta_url,
    drive_path,
    drive_payload,
    file_item,
    guid_etag,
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
    M365_GROUP_ID,
    OPS_DRIVE,
    SECURITY_GROUP_ID,
    SHARED_PDF_ID,
    SITE_REST,
    rest_users,
    serve_eng_and_ops,
    serve_group,
    user_member,
)

from app.connectors.core.base.connector.connector_service import (
    connector_sync_lock,
    note_sync_started,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    _REINDEX_STAMP,
    ReindexSuperseded,
    unless_synced_since,
)
from app.connectors.sources.microsoft.common.account_check import GROUP_CHECK_KEY
from app.connectors.sources.microsoft.sharepoint_online.sync_health import (
    SharePointSyncIncomplete,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

ANA = sp_user(11, "ana@contoso.com")
EVERYONE = {"Id": 2, "Title": "Everyone except external users", "LoginName": EEEU_CLAIM, "PrincipalType": 4}
MEMBERS, COMPANY = f"{SITE_ID}-5", "sharepoint-everyone-except-external"
GUESTBOOK_PEOPLE = "/sitegroups/GetById(7)/users"
MEMO_ID, OTHER_TEAM = "0e0e0e0e-0000-4000-8000-0000000000a2", "77777777-0000-4000-8000-0000000000bb"


@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Nothing waits for the connector's own pace. ``before``: what happens before a request is sent, given its number since ``number`` was set to 0."""
    seen: dict[str, Any] = {"number": 0, "before": None}

    async def sent(*_: object) -> None:
        seen["number"] += 1
        if seen["before"]:
            await seen["before"](seen["number"])

    async def at_once(*_: object) -> None:
        return None

    monkeypatch.setattr("app.sources.client.resilience.ResiliencePolicy.acquire", at_once)
    monkeypatch.setattr(AsyncLimiter, "acquire", sent)
    return seen


@pytest.fixture
def api(cloud: Any, monkeypatch: pytest.MonkeyPatch, requests: dict[str, Any]) -> Any:  # noqa: ANN401
    """Eng is a public team: the company is in its members group. plan.pdf has permissions of its own, which name that group."""
    route_sharepoint_http(monkeypatch, cloud)
    cloud.on("GET", drive_path(), page([drive_payload()]))
    cloud.on("GET", f"/v1.0/drives/{DRIVE_ID}/root", root_item())
    serve_site_pages_permissions(cloud)
    serve_eng_and_ops(cloud)
    cloud.on("GET", delta_path(OPS_DRIVE), page([], delta_link=delta_url("o1", OPS_DRIVE)))
    serve_library_permissions(cloud, unique_items=((9, SHARED_PDF_ID),))
    cloud.on("GET", f"{SITE_REST}/sitegroups", rest_users(sp_group(5, "Eng Members"), sp_group(7, "Guestbook")))
    cloud.on("GET", f"{SITE_REST}/sitegroups/GetById(5)/users", rest_users(EVERYONE, ANA))
    cloud.on("GET", f"{SITE_REST}{GUESTBOOK_PEOPLE}", rest_users(ANA))
    open_to(cloud, sp_group(5, "Eng Members"))
    cloud.on("GET", delta_path(), page([root_item(), plan()], delta_link=delta_url("d1")))
    return cloud


@pytest.fixture
async def connector(api: Any, db: Any, checkpoints: Any, monkeypatch: pytest.MonkeyPatch) -> SharePointConnector:  # noqa: ANN401
    """Over a store that refuses what a reindex has read once a sync has started, as the real one."""
    save, unchanged = db.on_new_records, SimpleNamespace(lock_app_if_unchanged=AsyncMock(return_value=True))

    async def on_new_records(items: list[Any], **options: Any) -> None:  # noqa: ANN401
        if stamp := _REINDEX_STAMP.get():
            await stamp.check(unchanged)
        await save(items, **options)

    monkeypatch.setattr(db, "on_new_records", on_new_records)
    return await ready_connector(api, db, checkpoints)


async def sync(connector: SharePointConnector) -> None:
    """As the sync runner does it."""
    async with connector_sync_lock(connector.connector_id):
        note_sync_started(connector.connector_id)
        await connector.run_sync()


async def reindex(connector: SharePointConnector, db: Any) -> None:  # noqa: ANN401
    """plan.pdf, as the event service does it: in a task of its own, and refused once a sync has started."""
    async def batch() -> None:
        async with unless_synced_since(AsyncMock(get_document=AsyncMock(return_value={"status": "ACTIVE"})), connector.connector_id):
            with contextlib.suppress(ReindexSuperseded):
                await connector.reindex_records([db.records["i1"]])

    await asyncio.create_task(batch(), context=contextvars.Context())


def plan(version: int = 1) -> dict[str, Any]:
    item = file_item("i1", "plan.pdf", etag=guid_etag(SHARED_PDF_ID, version))
    return {**item, "parentReference": {**item["parentReference"], "siteId": SITE_ID}}


def edited(api: Any, version: int) -> None:  # noqa: ANN401
    """The changes name plan.pdf, and so does a read of it."""
    api.on("GET", delta_path(), page([plan(version)], delta_link=delta_url("d1")))
    api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/i1", plan(version))


def open_to(api: Any, *principals: dict[str, Any]) -> None:  # noqa: ANN401
    serve_item(api, "i1", [])
    api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/i1", plan())
    api.on("GET", f"{LIBRARY_REST}/items(9)/roleassignments", rest_results(*(role_assignment(p, "Read") for p in principals)))


def owners_of(team: str) -> dict[str, Any]:
    return {"LoginName": f"c:0o.c|federateddirectoryclaimprovider|{team}_o", "Title": "Owners", "PrincipalType": 4}


def memo(version: int) -> dict[str, Any]:
    return file_item("i2", "memo.pdf", etag=guid_etag(MEMO_ID, version))


def named(db: Any, item: str = "i1") -> set[str]:  # noqa: ANN401
    """Whom the file, plan.pdf by default, names in the store."""
    return {p.email or p.external_id for p in db.record_permissions[item]}


def once(connector: Any, monkeypatch: pytest.MonkeyPatch, path: str, meanwhile: Callable[[], Awaitable[object]]) -> list[str]:  # noqa: ANN401
    """Before the sync's next request to SharePoint for this path is answered, all of that happens. Returns the address it was."""
    ask, happened = connector._sharepoint_rest_pages, []

    async def pages(url: str, **options: Any) -> Any:  # noqa: ANN401
        if not happened and url.partition("?")[0].endswith(path):
            happened.append(url)
            await meanwhile()
        async for body in ask(url, **options):
            yield body

    monkeypatch.setattr(connector, "_sharepoint_rest_pages", pages)
    return happened


class TestTheSyncKeepsItsNotes:
    async def test_the_company_stays_on_what_a_public_team_shared(self, connector, api, db, monkeypatch) -> None:
        """The reindex comes while the people of the site's groups are read, one group after the other."""
        await sync(connector)
        assert named(db) == {MEMBERS, COMPANY}
        happened = once(connector, monkeypatch, GUESTBOOK_PEOPLE, lambda: reindex(connector, db))

        await sync(connector)

        assert happened
        assert named(db) == {MEMBERS, COMPANY}

    async def test_a_group_made_in_that_run_is_stored(self, connector, api, db, monkeypatch) -> None:
        """plan.pdf was shared with an Entra group made after the run had read the groups."""
        await sync(connector)
        serve_group(api, SECURITY_GROUP_ID, [user_member("u-bo", "bo@contoso.com")])
        api.on("GET", f"/v1.0/groups/{SECURITY_GROUP_ID}", {"id": SECURITY_GROUP_ID, "displayName": "Project X"})
        api.on("GET", f"/v1.0/directoryObjects/{SECURITY_GROUP_ID}", {"@odata.type": "#microsoft.graph.group", "id": SECURITY_GROUP_ID})
        edited(api, 2)
        open_to(api, {"LoginName": f"c:0t.c|tenant|{SECURITY_GROUP_ID}", "Title": "Project X", "PrincipalType": 4})
        happened = once(connector, monkeypatch, LIBRARY_REST, lambda: reindex(connector, db))

        await sync(connector)

        assert happened
        assert named(db) == {SECURITY_GROUP_ID}
        assert db.user_groups.get(SECURITY_GROUP_ID) == ["bo@contoso.com"]

    async def test_a_sync_ends_well_whenever_the_reindex_comes(self, connector, api, db, requests) -> None:
        """Before each request of an hour in which plan.pdf was edited."""
        await sync(connector)
        edited(api, 2)
        requests["number"] = 0
        await sync(connector)
        total = requests["number"]
        assert total > 20

        for at in range(1, total + 1):
            async def pressed(number: int, at: int = at) -> None:
                if number == at:
                    requests["before"] = None
                    await reindex(connector, db)

            edited(api, 2 + at)
            requests.update(number=0, before=pressed)
            await sync(connector)
            assert requests["before"] is None, f"before request {at}"
            assert named(db) == {MEMBERS, COMPANY}, f"before request {at}"

    async def test_what_the_reindex_could_not_read_is_not_the_syncs_problem(self, connector, api, db) -> None:
        await sync(connector)
        assert connector._health.error_class is None
        api.on("GET", f"{LIBRARY_REST}/items(9)/roleassignments", graph_error(403, "accessDenied"))

        await reindex(connector, db)

        assert connector._health.error_class is None
        assert named(db) == {MEMBERS, COMPANY}, "it keeps what is stored"


class TestTheNotesOfAReindex:
    async def test_the_notes_are_its_own_and_nothing_else(self, connector) -> None:
        """All that a run starts afresh is a note: a cache that is added there later, too. The rest are the same objects."""
        await sync(connector)
        before = dict(vars(connector))

        one, two = connector._beside_sync(), connector._beside_sync()

        assert vars(connector) == before, "the sync still has all of its own"
        connector._reset_permission_caches()
        notes = {name for name, value in vars(connector).items() if value is not before[name]} | {"_health", "_group_grace"}
        assert {"_library_scopes", "_org_wide_site_groups", "_listed_site_groups"} < notes
        for name in notes:
            assert len({id(before[name]), id(vars(one)[name]), id(vars(two)[name])}) == 3, name
        assert {name for name, value in vars(one).items() if value is not before[name]} == notes

    async def test_a_batch_leaves_nothing_behind(self, connector) -> None:
        """In a process that has not synced yet: the reader of the files' metadata is made once for all batches, and a copy goes with its caches as
        soon as its batch has ended, not when the garbage collector comes."""
        one, two = connector._beside_sync(), connector._beside_sync()

        assert one._metadata_reader() is two._metadata_reader() is connector._metadata_reader()
        ended = weakref.ref(one)
        del one
        assert ended() is None

    async def test_what_a_sync_has_counted_meanwhile_stays(self, connector, api, db, monkeypatch) -> None:
        """Microsoft refuses the owners of two teams: the first in two syncs, the second in one. A reindex asks for the first, and its answer comes
        when a sync has passed that was refused the second. The reindex is no sync, and what it knew when it began is not written back."""
        first, second = f"{M365_GROUP_ID}/owners", f"{OTHER_TEAM}/owners"
        serve_library_permissions(api, unique_items=((9, SHARED_PDF_ID), (10, MEMO_ID)))
        for item, number, key in (("i1", 9, first), ("i2", 10, second)):
            serve_item(api, item, [])
            api.on("GET", f"{LIBRARY_REST}/items({number})/roleassignments", rest_results(role_assignment(owners_of(key.partition("/")[0]), "Read")))
            api.on("GET", f"/v1.0/groups/{key}", page([]))
        api.on("GET", delta_path(), page([root_item(), plan(), memo(1)], delta_link=delta_url("d1")))
        await sync(connector)
        await connector.user_sync_point.update_sync_point(GROUP_CHECK_KEY, {"streaks": json.dumps({first: 2, second: 1}), "pending_notice": "[]"})
        api.on("GET", delta_path(), page([], delta_link=delta_url("d1")))
        await sync(connector)
        for key in (first, second):
            api.on("GET", f"/v1.0/groups/{key}", graph_error(403, "Authorization_RequestDenied"))
        ask, asked, passed = connector._fetch_graph_group_members, asyncio.Event(), asyncio.Event()

        async def members(group_id: str, **options: Any) -> list[dict]:  # noqa: ANN401
            if group_id == M365_GROUP_ID:
                asked.set()
                await passed.wait()
            return await ask(group_id, **options)

        monkeypatch.setattr(connector, "_fetch_graph_group_members", members)
        edited(api, 2)
        pressed = asyncio.create_task(reindex(connector, db))
        await asked.wait()
        api.on("GET", delta_path(), page([memo(2)], delta_link=delta_url("d1")))
        with contextlib.suppress(SharePointSyncIncomplete):
            await sync(connector)
        passed.set()
        await pressed

        state = await connector.user_sync_point.read_sync_point(GROUP_CHECK_KEY)
        assert (json.loads(state["streaks"]), json.loads(state["pending_notice"])) == ({first: 2, second: 2}, [])

    async def test_a_team_closed_after_three_syncs_is_closed_for_a_reindex_too(self, connector, api, db, checkpoints) -> None:
        """Microsoft refuses the owners of a team, and memo.pdf, which names them, is edited before every sync: after the third they count as nobody.
        Then plan.pdf, open like its library until now, is closed to all but them, and read by a reindex first."""
        for number in (9, 10):
            api.on("GET", f"{LIBRARY_REST}/items({number})/roleassignments", rest_results(role_assignment(owners_of(M365_GROUP_ID), "Read")))
        serve_item(api, "i2", [])
        serve_library_permissions(api, unique_items=((10, MEMO_ID),))
        api.on("GET", f"/v1.0/groups/{M365_GROUP_ID}/owners", graph_error(403, "Authorization_RequestDenied"))
        for version in (1, 2, 3):
            api.on("GET", delta_path(), page([root_item(), plan(), memo(version)], delta_link=delta_url("d1")))
            with contextlib.suppress(SharePointSyncIncomplete):
                await sync(connector)
            assert list(connector._group_grace.streaks.values()) == [version]
        assert db.inherit_edges["i1"]
        checkpoints.inheriting.add(f"records/{db.records['i1'].id}")
        serve_library_permissions(api, unique_items=((9, SHARED_PDF_ID), (10, MEMO_ID)))
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/i1", plan(2))

        await reindex(connector, db)

        assert (db.inherit_edges["i1"], named(db)) == (False, set())

    async def test_a_sign_in_that_stopped_working_is_reported_once(self, connector, api, db, monkeypatch) -> None:
        """SharePoint refuses it, Graph does not. A reindex of many records comes in batches, each with notes of its own."""
        await sync(connector)
        signs_in = connector.credential.get_token

        async def get_token(scope: str, **options: Any) -> Any:  # noqa: ANN401
            if "sharepoint.com" in scope:
                raise ClientAuthenticationError("the certificate has expired")
            return await signs_in(scope, **options)

        monkeypatch.setattr(connector.credential, "get_token", get_token)

        for _ in range(3):
            await reindex(connector, db)
            await asyncio.sleep(0)

        assert len(connector._notification_service.sent) == 1
