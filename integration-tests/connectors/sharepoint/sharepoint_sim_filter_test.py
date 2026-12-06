# pyright: ignore-file

"""The sync filters and indexing settings the other SharePoint simulator tests do not cover: folders, creator,
dates, the "not in" operators, and the indexing switches. Each filter is set after a first sync, so what it leaves
out must be gone for everybody, and is then cleared, so it must come back."""

from __future__ import annotations

from typing import Any

import pytest

from connectors.sharepoint.sim_tenants import base_tenant
from connectors.sharepoint.sim_world import SharePointWorld, succeeded

# No ``integration`` marker: dispatch only, so the core shard must not collect these.
pytestmark = [pytest.mark.sharepoint_sim_extended, pytest.mark.asyncio(loop_scope="session")]


def _list(operator: str, values: list[str], kind: str = "list") -> dict[str, Any]:
    return {"operator": operator, "value": values, "type": kind}


def _items(world: SharePointWorld) -> list[dict[str, Any]]:
    return [i for i in world.sim.expected()["items"] if i["kind"] in ("file", "page")]


def _under(world: SharePointWorld, folder_key: str) -> set[str]:
    """Ids of everything below the folder."""
    items = {i["id"]: i for i in world.sim.expected()["items"]}
    folder = world.key(folder_key)

    def inside(item: dict[str, Any]) -> bool:
        while item is not None:
            if item.get("parent") == folder:
                return True
            item = items.get(item.get("parent"))
        return False

    return {i for i, item in items.items() if inside(item)}


async def _synced(world: SharePointWorld, tenant: dict[str, Any] | None = None) -> None:
    assert succeeded(await world.start(tenant or base_tenant()))
    await world.assert_matches_source("before the filter")


async def _apply(world: SharePointWorld, filters: dict[str, Any], label: str, left_out: set[str],
                 allow: tuple[str, ...] = ()) -> None:
    world.left_out = left_out
    assert succeeded(await world.set_filters({"sync": {"values": filters}}))
    await world.assert_matches_source(label, allow=allow)


async def test_filter_001_folders_not_in_then_in(sharepoint_world: SharePointWorld) -> None:
    w = sharepoint_world
    await _synced(w)
    value = f"{w.library('hr-docs')['drive_id']}:{w.key('hr-salaries')}"
    under = _under(w, "hr-salaries")
    assert under
    await _apply(w, {"folder_ids": _list("not_in", [value])}, "FILTER-001 folder excluded", under)
    # "In" narrows library files to the folder; site pages are not files of a folder.
    only = {i["id"] for i in _items(w) if i["kind"] == "file" and i["id"] not in under}
    await _apply(w, {"folder_ids": _list("in", [value])}, "FILTER-001 only that folder", only)
    await _apply(w, {}, "FILTER-001 cleared", set())


async def test_filter_002_created_by(sharepoint_world: SharePointWorld) -> None:
    w = sharepoint_world
    await _synced(w)
    w.ops({"op": "add_file", "parent": "eng-specs", "key": "by-frank", "name": "frank.docx", "created_by": "frank"})
    assert succeeded(await w.sync())
    await w.assert_matches_source("FILTER-002 file added")
    frank = w.key("frank")
    mine = {w.key("by-frank")}
    files = {i["id"] for i in _items(w) if i["kind"] == "file"}
    await _apply(w, {"created_by": _list("in", [frank])}, "FILTER-002 only frank's files", files - mine)
    await _apply(w, {"created_by": _list("not_in", [frank])}, "FILTER-002 all but frank's", mine)
    await _apply(w, {}, "FILTER-002 cleared", set())


async def test_filter_003_dates(sharepoint_world: SharePointWorld) -> None:
    """The tenant's content is dated 2026-10-01; a file added now is dated today. One cut divides them."""
    w = sharepoint_world
    await _synced(w, base_tenant(now="2026-10-01T00:00:00Z"))
    w.ops({"op": "add_file", "parent": "eng-specs", "key": "recent", "name": "recent.docx"})
    assert succeeded(await w.sync())
    await w.assert_matches_source("FILTER-003 file added")
    cut = 1793491200000  # 2026-11-01T00:00:00Z
    recent = {w.key("recent")}
    everything = {i["id"] for i in _items(w)}
    for field in ("created", "modified"):
        await _apply(w, {field: {"type": "datetime", "operator": "is_after", "value": {"start": cut, "end": None}}},
                     f"FILTER-003 {field} after the cut", everything - recent,
                     allow=("OUT_OF_SCOPE",))
        await _apply(w, {field: {"type": "datetime", "operator": "is_before", "value": {"start": None, "end": cut}}},
                     f"FILTER-003 {field} before the cut", recent, allow=("OUT_OF_SCOPE",))
    await _apply(w, {}, "FILTER-003 cleared", set())


@pytest.mark.xfail(strict=True, reason=(
    "PipesHub bug: narrowing a date filter leaves the records of the site pages it now excludes in the graph. "
    "Nobody opens them, but they are not deleted as a file's record is (sharepoint_online/connector.py page "
    "listing filters with _pass_page_date_filters and removes nothing)"))
async def test_filter_005_date_filter_deletes_excluded_pages(sharepoint_world: SharePointWorld) -> None:
    w = sharepoint_world
    await _synced(w, base_tenant(now="2026-10-01T00:00:00Z"))
    cut = 1793491200000  # 2026-11-01T00:00:00Z: every item of the tenant is older
    await _apply(w, {"created": {"type": "datetime", "operator": "is_after", "value": {"start": cut, "end": None}}},
                 "FILTER-005 created after the cut", {i["id"] for i in _items(w)})


async def test_filter_004_not_in_site_library_extension(sharepoint_world: SharePointWorld) -> None:
    w = sharepoint_world
    await _synced(w)
    expected = w.sim.expected()
    items = _items(w)
    fin = w.key("fin")
    await _apply(w, {"site_ids": _list("not_in", [fin])}, "FILTER-004 Finance excluded",
                 {i["id"] for i in items if i["site"] == fin})
    archive = next(lib for lib in expected["libraries"] if lib["key"] == "eng-archive")
    await _apply(w, {"drive_ids": _list("not_in", ["contoso.sharepoint.com/sites/eng/archive"])}, "FILTER-004 Archive excluded",
                 {i["id"] for i in items if i.get("library") == archive["id"]})
    await _apply(w, {"file_extensions": _list("not_in", ["docx"], "multiselect")}, "FILTER-004 docx excluded",
                 {i["id"] for i in items if i["kind"] == "file" and i["name"].endswith(".docx")})
    await _apply(w, {}, "FILTER-004 cleared", set())


@pytest.mark.parametrize("setting,off_type,on_type", [
    ("documents", "FILE", "SHAREPOINT_PAGE"),
    ("pages", "SHAREPOINT_PAGE", "FILE"),
    ("enable_manual_sync", None, None),
])
async def test_index_001_indexing_settings(
    sharepoint_world: SharePointWorld, setting: str, off_type: str | None, on_type: str | None,
) -> None:
    """A kind whose indexing is off (or everything, with manual indexing) is synced with its permissions but left
    unindexed; the other kind is queued."""
    w = sharepoint_world
    manual = setting == "enable_manual_sync"
    value = {"operator": "is", "type": "boolean", "value": manual}
    assert succeeded(await w.start(base_tenant(), filters={"indexing": {"values": {setting: value}}}))
    await w.assert_matches_source(f"INDEX-001 {setting}")

    def statuses(records: list[dict[str, Any]], record_type: str) -> set[str]:
        return {r["indexingStatus"] for r in records if r["recordType"] == record_type and r["mimeType"] != "text/directory"}

    records = await w.records()
    if manual:
        assert statuses(records, "FILE") == {"AUTO_INDEX_OFF"} == statuses(records, "SHAREPOINT_PAGE"), records[:5]
    else:
        assert statuses(records, off_type) == {"AUTO_INDEX_OFF"}, statuses(records, off_type)
        assert "AUTO_INDEX_OFF" not in statuses(records, on_type), statuses(records, on_type)
