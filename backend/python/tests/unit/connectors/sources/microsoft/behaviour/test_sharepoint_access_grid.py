"""Every way a sync or a reindex of SharePoint reaches a stored item, against what it could read of its permissions.

The rule, for a file, a folder, a page, a list item, a library and a site, with a changed eTag or not:
- permissions read: they replace what is stored;
- not read, inside the freshness bound: what is stored stays;
- not read, past the bound: the access goes, whatever stopped the read. The item stays stored, and what is below a
  library or site keeps the access read of it.
"""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from test_sharepoint_online_sync_behaviour import (  # noqa: F401  (fixtures)
    DRIVE_ID,
    PAGES,
    RECORD_GROUPS,
    RECORDS,
    SITE_ID,
    api,
    connector,
    delta_pages,
    delta_url,
    file_item,
    graph_error,
    page,
    root_item,
    serve_eng_and_ops,
    site_page,
    stored_nodes,
)
from test_sharepoint_read_only_runs import confirmed_hours_ago

from app.config.constants.arangodb import ProgressStatus
from app.connectors.sources.microsoft.sharepoint_online.sync_health import (
    SharePointSyncIncomplete,
)
from app.models.entities import RecordType, SharePointListItemRecord
from app.models.permission import EntityType, Permission, PermissionType
from tests.support.log_capture import assert_not_logged

if TYPE_CHECKING:
    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

GRANT = Permission(email="ana@contoso.com", type=PermissionType.READ, entity_type=EntityType.USER)
IDS = {"file": "i1", "folder": "fd1", "page": "pg1", "list_item": "li1"}
INSIDE, PAST = 1.5, 2.5
# What the run reads of the item's permissions, and how long ago they were last confirmed.
ACCESS = [
    pytest.param(True, INSIDE, id="read"),
    pytest.param(False, INSIDE, id="unread-inside"),
    pytest.param(False, PAST, id="unread-past"),
]


def folder_item(etag: str = "fe1") -> dict:
    item = file_item("fd1", "Docs", etag=etag)
    del item["file"]
    return {**item, "folder": {"childCount": 0}}


def serve(api, kind: str = "", *, changed: bool = False) -> None:  # noqa: F811
    """The sites with a folder in the library; ``kind``'s item has a new eTag when ``changed``."""
    file = file_item("i1", "plan.pdf", etag="e2" if changed and kind == "file" else "e1")
    folder = folder_item("fe2" if changed and kind == "folder" else "fe1")
    pages = [site_page("pg1", "Home", etag="pe-new") if changed and kind == "page" else site_page("pg1", "Home"),
             site_page("pg2", "News")]
    delta_pages(api, {None: page([root_item(), folder, file, file_item("i2", "budget.pdf")], delta_link=delta_url("d1"))})
    api.on("GET", PAGES, page(pages))
    api.on("GET", f"{PAGES}/pg1", pages[0])
    api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/i1", file)
    api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/fd1", folder)


@pytest.fixture
async def synced(connector, api, db, monkeypatch: pytest.MonkeyPatch) -> SharePointConnector:  # noqa: F811
    serve_eng_and_ops(api)
    serve(api)
    await connector.run_sync()
    stored = db.records["pg1"]
    db.records["li1"] = SharePointListItemRecord(
        id="record-li1", org_id=stored.org_id, record_name="Row", record_type=RecordType.SHAREPOINT_LIST_ITEM,
        record_status=ProgressStatus.COMPLETED, external_record_id="li1", external_revision_id="le1", version=0,
        origin=stored.origin, connector_name=stored.connector_name, connector_id=stored.connector_id,
        external_record_group_id=SITE_ID,
    )
    db.inherit_edges["li1"] = True
    assert all(db.inherit_edges[external_id] is True for external_id in IDS.values())

    group_edges = db.edge_store.get_edges_from_node

    async def edges(node: str, collection: str, **kwargs: object) -> list:
        """The inherit edge a record was last written with, which the connector reads back to keep it."""
        for external_id, record in db.records.items():
            if node == f"{RECORDS}/{record.id}" and collection == "inheritPermissions":
                return [{"_from": node}] if db.inherit_edges[external_id] else []
        return await group_edges(node, collection, **kwargs)

    monkeypatch.setattr(db.edge_store, "get_edges_from_node", edges)
    return connector


def answer_access(sp: SharePointConnector, monkeypatch: pytest.MonkeyPatch, target: str, *, readable: bool) -> None:
    """The permission read of ``target`` answers GRANT alone, or fails; every other item is read as it is."""
    answer = (False, [GRANT]) if readable else None
    item_access, page_access = sp._drive_item_access, sp._get_page_access

    async def of_item(item: object, *args: object) -> object:
        return answer if item.id == target else await item_access(item, *args)

    async def of_page(site_id: str, page_id: str, *args: object) -> object:
        return answer if page_id == target else await page_access(site_id, page_id, *args)

    monkeypatch.setattr(sp, "_drive_item_access", of_item)
    monkeypatch.setattr(sp, "_get_page_access", of_page)


def access_of(db, external_id: str) -> tuple[bool, list[Permission]]:
    return db.inherit_edges[external_id], db.record_permissions.get(external_id, [])


def group_access(db, group_id: str) -> tuple[bool, list[Permission]]:
    return bool(db.record_groups[group_id].inherit_permissions), db.record_group_permissions.get(group_id, [])


def expected(*, readable: bool, hours: float) -> tuple[bool, list[Permission]]:
    if readable:
        return False, [GRANT]
    return (True, []) if hours == INSIDE else (False, [])


@pytest.mark.parametrize("run", ["sync", "reindex"])
@pytest.mark.parametrize("changed", [False, True], ids=["same-etag", "new-etag"])
@pytest.mark.parametrize("kind", ["file", "folder", "page"])
@pytest.mark.parametrize(("readable", "hours"), ACCESS)
async def test_an_item_the_run_reached(
    synced, api, db, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,  # noqa: F811
    run: str, kind: str, changed: bool, readable: bool, hours: float,
) -> None:
    target = IDS[kind]
    serve(api, kind, changed=changed)
    answer_access(synced, monkeypatch, target, readable=readable)
    await confirmed_hours_ago(synced, hours)
    caplog.clear()
    caplog.set_level(logging.DEBUG)

    if run == "sync":
        with contextlib.suppress(SharePointSyncIncomplete):  # unread permissions fail the run; what it keeps is the point
            await synced.run_sync()
    else:
        await synced.reindex_records([db.records[target]])
        assert_not_logged(caplog.records, "Error checking")

    assert access_of(db, target) == expected(readable=readable, hours=hours)
    assert db.inherit_edges["i2"] is True, "an item it read keeps its access"


NOT_REACHED = {
    "file, Graph does not answer": ("file", None),
    "folder, Graph does not answer": ("folder", None),
    "page, Graph does not answer": ("page", None),
    "page, access denied": ("page", "denied"),
    "file, not mapped": ("file", "_create_file_record"),
    "edited page, not mapped": ("page", "_create_page_record"),
    "file, an error": ("file", "_process_drive_item"),
    "list item, no permission read exists": ("list_item", "list"),
}


@pytest.mark.parametrize("hours", [INSIDE, PAST])
@pytest.mark.parametrize("case", NOT_REACHED)
async def test_an_item_the_reindex_did_not_reach(
    synced, api, db, monkeypatch: pytest.MonkeyPatch, case: str, hours: float  # noqa: F811
) -> None:
    kind, how = NOT_REACHED[case]
    target = IDS[kind]
    path = f"{PAGES}/{target}" if kind == "page" else f"/v1.0/drives/{DRIVE_ID}/items/{target}"
    if how is None:
        api.on("GET", path, graph_error(503, "serviceNotAvailable"))
    elif how == "denied":
        api.on("GET", path, graph_error(403, "accessDenied"))
    elif how != "list":
        serve(api, kind, changed=True)
        monkeypatch.setattr(synced, how, AsyncMock(side_effect=RuntimeError("store down")) if how == "_process_drive_item"
                            else AsyncMock(return_value=None))
    await confirmed_hours_ago(synced, hours)

    await synced.reindex_records([db.records[target]])

    assert target in db.records, "kept, not deleted"
    assert access_of(db, target) == expected(readable=False, hours=hours)


async def test_an_edited_item_withdrawn_at_a_reindex_is_not_given_back_by_its_write(
    synced, db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The edited record is written with the batch, after the withdrawal; that write must not make it inherit again."""
    stored = db.records["li1"]
    edited = stored.model_copy(update={"external_revision_id": "le2", "inherit_permissions": True})
    monkeypatch.setattr(synced, "_check_and_fetch_updated_list_item_record", AsyncMock(return_value=(edited, [GRANT])))
    await confirmed_hours_ago(synced, PAST)

    await synced.reindex_records([stored])

    assert db.records["li1"].external_revision_id == "le2"
    assert access_of(db, "li1") == (False, [])


@pytest.mark.parametrize("hours", [INSIDE, PAST])
@pytest.mark.parametrize(("part", "group_id"), [("site", SITE_ID), ("library", DRIVE_ID)])
async def test_a_site_or_library_whose_own_permissions_cannot_be_read(
    synced, db, monkeypatch: pytest.MonkeyPatch, part: str, group_id: str, hours: float
) -> None:
    site_permissions, library_access = synced._get_site_permissions, synced._get_library_access

    async def of_site(site_id: str) -> object:
        return None if site_id == group_id else await site_permissions(site_id)

    async def of_library(site_id: str, drive: object) -> object:
        return (True, None) if drive.id == group_id else await library_access(site_id, drive)

    monkeypatch.setattr(synced, "_get_site_permissions", of_site)
    monkeypatch.setattr(synced, "_get_library_access", of_library)
    own = IDS["file"] if part == "library" else IDS["page"]
    answer_access(synced, monkeypatch, own, readable=True)
    before = group_access(db, group_id)
    assert before != (False, [])
    await confirmed_hours_ago(synced, hours)

    with contextlib.suppress(SharePointSyncIncomplete):
        await synced.run_sync()

    assert {f"{RECORD_GROUPS}/{group_id}", f"{RECORDS}/i1", f"{RECORDS}/pg1"} <= stored_nodes(db), "kept, not deleted"
    assert group_access(db, group_id) == (before if hours == INSIDE else (False, []))
    assert access_of(db, own) == (False, [GRANT]), "what is below keeps the access read of it"
