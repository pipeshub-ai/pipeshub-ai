"""SharePoint Online: who made and last changed each record, where it sits, and its source dates.

Driven over the same fake Microsoft 365 tenant as test_sharepoint_online_sync_behaviour.py. The payloads
are shaped like Graph's: the SDK parses them. What reaches the graph is checked with the real
record_people linker against a fake store, so the org check and service-account rules are the real ones.
"""

import json
import logging
from datetime import datetime
from types import SimpleNamespace
from typing import TypeVar
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from kiota_serialization_json.json_parse_node_factory import JsonParseNodeFactory
from ms_graph_fakes import (
    FakeCheckpointStore,
    FakeRecordsDb,
    MicrosoftCloudStub,
    json_response,
    page,
)
from msgraph.generated.models.list_ import List_
from msgraph.generated.models.list_item import ListItem
from sharepoint_behaviour_fakes import (
    CREATED,
    DRIVE_ID,
    MODIFIED,
    ROOT_ITEM_ID,
    SITE_ID,
    SITE_URL,
    delta_path,
    delta_url,
    drive_path,
    drive_payload,
    file_item,
    ready_connector,
    root_item,
    route_sharepoint_http,
    serve_item,
    serve_library_permissions,
    serve_site_pages_permissions,
    site_payload,
    site_record_group,
)

from app.connectors.core.base.data_processor.record_people import link_record_people
from app.connectors.sources.microsoft.sharepoint_online.connector import (
    SharePointConnector,
)
from app.models.entities import SourcePerson

PAGES = f"/v1.0/sites/{SITE_ID}/pages"
ANA = {"user": {"id": "u-ana", "displayName": "Ana", "email": "ana@acme.com"}}
BEN = {"user": {"id": "u-ben", "displayName": "Ben"}}
SYSTEM = {"user": {"displayName": "System Account"}}
T = TypeVar("T")


@pytest.fixture
def api(cloud: MicrosoftCloudStub, monkeypatch: pytest.MonkeyPatch) -> MicrosoftCloudStub:
    route_sharepoint_http(monkeypatch, cloud)
    cloud.on("GET", drive_path(), page([drive_payload()]))
    cloud.on("GET", f"/v1.0/drives/{DRIVE_ID}/root", root_item())
    cloud.on("GET", PAGES, page([]))
    serve_library_permissions(cloud)
    serve_site_pages_permissions(cloud)
    return cloud


@pytest.fixture
async def connector(api: MicrosoftCloudStub, db: FakeRecordsDb, checkpoints: FakeCheckpointStore) -> SharePointConnector:
    return await ready_connector(api, db, checkpoints)


def delta_pages(api: MicrosoftCloudStub, pages_by_token: dict) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return json_response(pages_by_token[api.query(request).get("token")])

    api.on("GET", delta_path(), handler)


async def sync_site(connector: SharePointConnector) -> None:
    await connector._sync_site_content(site_record_group(connector))


def serve_site(api: MicrosoftCloudStub) -> None:
    api.on("GET", "/v1.0/sites", page([]))
    api.on("GET", f"/v1.0/sites/{SITE_ID}", site_payload())
    api.on("GET", f"/v1.0/sites/{SITE_ID}/sites", page([]))


def site_page(page_id: str, title: str, created: str, modified: str) -> dict:
    return {"@odata.type": "#microsoft.graph.sitePage", "id": page_id, "name": f"{title}.aspx", "title": title,
            "eTag": "pe1", "webUrl": f"{SITE_URL}/SitePages/{title}.aspx",
            "createdDateTime": created, "lastModifiedDateTime": modified}


def _ms(stamp: str) -> int:
    return int(datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp() * 1000)


def _parse(payload: dict, model: type[T]) -> T:
    node = JsonParseNodeFactory().get_root_parse_node("application/json", json.dumps(payload).encode())
    return node.get_object_value(model)


def list_payload(**extra: object) -> dict:
    return {
        "id": "list-1", "displayName": "Tasks", "eTag": "l1", "webUrl": f"{SITE_URL}/Lists/Tasks",
        "createdDateTime": "2024-01-01T00:00:00Z", "lastModifiedDateTime": "2024-05-01T10:00:00Z",
        "list": {"template": "genericList", "hidden": False}, **extra,
    }


def people_store(users_by_email: dict | None = None, users_by_source_id: dict | None = None) -> MagicMock:
    """A graph store for record_people: members by email and by the connector's user id; outsiders get person nodes."""
    store = MagicMock()
    store.get_users_by_emails = AsyncMock(
        side_effect=lambda emails, **_: {e: (users_by_email or {})[e] for e in emails if e in (users_by_email or {})}
    )
    store.get_user_by_source_id = AsyncMock(side_effect=lambda sid, connector_id, **_: (users_by_source_id or {}).get(sid))
    store.get_person_by_email = AsyncMock(return_value=None)
    store.get_person_by_source_key = AsyncMock(return_value=None)
    store.is_transient_error = MagicMock(return_value=False)
    store.upsert_person_by_email = AsyncMock(side_effect=lambda person, **_: f"p-{person.email}")
    store.upsert_person_by_source_key = AsyncMock(side_effect=lambda person, **_: f"p-{person.source_key}")
    store.replace_record_entity_relations = AsyncMock()
    return store


def linked(store: MagicMock) -> set[tuple[str, str]]:
    return {
        (edge["_to"], edge["edgeType"])
        for call in store.replace_record_entity_relations.await_args_list for edge in call.args[-1]
    }


class TestListPeople:
    async def test_a_lists_creator_and_last_editor_come_from_the_list_listing(self, connector) -> None:
        record = await connector._create_list_record(
            _parse(list_payload(createdBy=ANA, lastModifiedBy=BEN), List_), SITE_ID
        )

        assert record.authored_by == SourcePerson(source_id="u-ana", email="ana@acme.com", display_name="Ana")
        assert record.last_modified_by == SourcePerson(source_id="u-ben", display_name="Ben")

    async def test_a_list_without_people_names_nobody(self, connector) -> None:
        record = await connector._create_list_record(_parse(list_payload(), List_), SITE_ID)

        assert record.authored_by is None and record.last_modified_by is None

    async def test_a_list_made_by_the_system_account_has_no_author_edge(self, connector) -> None:
        record = await connector._create_list_record(
            _parse(list_payload(createdBy=SYSTEM, lastModifiedBy=SYSTEM), List_), SITE_ID
        )
        record.org_id = "org-1"
        store = people_store()

        await link_record_people(record, store, logging.getLogger("t"))

        assert record.authored_by is not None and record.authored_by.is_service_account
        assert linked(store) == set()
        store.upsert_person_by_email.assert_not_awaited()
        store.upsert_person_by_source_key.assert_not_awaited()

    async def test_a_list_links_its_member_author_and_an_outside_editor(self, connector) -> None:
        outsider = {"user": {"id": "ext-guest", "displayName": "Guest", "email": "guest@partner.com"}}
        record = await connector._create_list_record(
            _parse(list_payload(createdBy=ANA, lastModifiedBy=outsider), List_), SITE_ID
        )
        record.org_id = "org-1"
        store = people_store(users_by_source_id={"u-ana": SimpleNamespace(id="user-ana", org_id="org-1")})

        await link_record_people(record, store, logging.getLogger("t"))

        assert linked(store) == {("users/user-ana", "AUTHORED_BY"), ("person/p-guest@partner.com", "LAST_MODIFIED_BY")}


class TestPeopleOfAnotherOrg:
    """The Entra id or address a SharePoint record names may belong to a member of another organisation.
    No edge goes to that user, and no person node stands in for them."""

    async def _linked_file(self, connector, api, db, store: MagicMock) -> set[tuple[str, str]]:
        item = file_item("i1", "plan.pdf")
        item["createdBy"] = ANA
        item["lastModifiedBy"] = ANA
        delta_pages(api, {None: page([item], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])
        await sync_site(connector)
        record = db.by_name("plan.pdf")
        record.org_id = "org-1"
        await link_record_people(record, store, logging.getLogger("t"))
        return linked(store)

    async def test_by_the_entra_id(self, connector, api, db) -> None:
        store = people_store(users_by_source_id={"u-ana": SimpleNamespace(id="user-other", org_id="org-2")})

        assert await self._linked_file(connector, api, db, store) == set()
        store.upsert_person_by_email.assert_not_awaited()
        store.upsert_person_by_source_key.assert_not_awaited()

    async def test_by_the_email(self, connector, api, db) -> None:
        store = people_store(users_by_email={"ana@acme.com": SimpleNamespace(id="user-other", org_id="org-2")})

        assert await self._linked_file(connector, api, db, store) == set()
        store.upsert_person_by_email.assert_not_awaited()
        store.upsert_person_by_source_key.assert_not_awaited()

    async def test_this_orgs_member_is_linked(self, connector, api, db) -> None:
        store = people_store(users_by_email={"ana@acme.com": SimpleNamespace(id="user-ana", org_id="org-1")})

        assert await self._linked_file(connector, api, db, store) == {
            ("users/user-ana", "AUTHORED_BY"), ("users/user-ana", "LAST_MODIFIED_BY"),
        }

    async def test_a_file_that_names_nobody_gets_no_people(self, connector, api, db) -> None:
        delta_pages(api, {None: page([file_item("i1", "plan.pdf")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])

        await sync_site(connector)

        plan = db.by_name("plan.pdf")
        assert plan.authored_by is None and plan.last_modified_by is None


class TestDeltaWithoutPath:
    """Graph's delta leaves parentReference.path out. Where a file sits comes from its parent's id, so the
    folder trail is the stored parent chain: library, then each folder."""

    async def test_files_hang_under_their_folders_by_parent_id(self, connector, api, db) -> None:
        folder = {"id": "f-1", "name": "Contracts", "folder": {"childCount": 1}, "eTag": "fe1",
                  "createdDateTime": CREATED, "lastModifiedDateTime": MODIFIED,
                  "parentReference": {"driveId": DRIVE_ID, "id": ROOT_ITEM_ID}}
        at_root = file_item("i1", "plan.pdf")
        nested = file_item("i2", "msa.pdf", parent_id="f-1")
        for item in (at_root, nested):
            del item["parentReference"]["path"]
        delta_pages(api, {None: page([root_item(), folder, at_root, nested], delta_link=delta_url("d1"))})
        for item_id in ("f-1", "i1", "i2"):
            serve_item(api, item_id, [])

        await sync_site(connector)

        root_external_id = f"{DRIVE_ID}:root:{ROOT_ITEM_ID}"
        assert db.by_name("Contracts").parent_external_record_id == root_external_id
        assert db.by_name("plan.pdf").parent_external_record_id == root_external_id
        assert db.by_name("msa.pdf").parent_external_record_id == "f-1"
        assert {db.by_name(n).external_record_group_id for n in ("Contracts", "plan.pdf", "msa.pdf")} == {DRIVE_ID}
        assert db.by_name("msa.pdf").path is None


class TestSourceDates:
    """Created and modified dates come from the source, never from the time of the sync."""

    async def test_a_library_file(self, connector, api, db) -> None:
        delta_pages(api, {None: page([file_item("i1", "plan.pdf")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])

        await sync_site(connector)

        plan = db.by_name("plan.pdf")
        assert (plan.source_created_at, plan.source_updated_at) == (_ms(CREATED), _ms(MODIFIED))

    async def test_a_page(self, connector, api, db) -> None:
        serve_site(api)
        await connector._get_all_sites()
        listed = site_page("pg1", "Home", "2024-02-01T00:00:00Z", "2024-06-01T08:30:00Z")
        api.on("GET", PAGES, page([listed]))
        delta_pages(api, {None: page([], delta_link=delta_url("d1"))})

        await sync_site(connector)

        home = db.by_name("Home - Eng")
        assert (home.source_created_at, home.source_updated_at) == (_ms("2024-02-01T00:00:00Z"), _ms("2024-06-01T08:30:00Z"))

    async def test_a_list_and_a_list_item(self, connector) -> None:
        a_list = await connector._create_list_record(_parse(list_payload(), List_), SITE_ID)
        item = await connector._create_list_item_record(_parse({
            "id": "7", "eTag": "le1", "createdDateTime": "2024-02-03T04:05:06Z",
            "lastModifiedDateTime": "2024-03-04T05:06:07Z", "fields": {"Title": "Ship it"},
        }, ListItem), SITE_ID, "list-1")

        assert (a_list.source_created_at, a_list.source_updated_at) == (
            _ms("2024-01-01T00:00:00Z"), _ms("2024-05-01T10:00:00Z"))
        assert (item.source_created_at, item.source_updated_at) == (
            _ms("2024-02-03T04:05:06Z"), _ms("2024-03-04T05:06:07Z"))
