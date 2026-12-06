# pyright: ignore-file

"""Sync filters and indexing settings of Confluence Cloud, against the simulator.

After every filter change each probed person is compared again: what a filter leaves out must be gone for
everybody, what it lets back in must return with its permissions.
"""

from __future__ import annotations

import time

import pytest

from connectors.confluence import confluence_sim_world as cw

# No ``integration`` marker: dispatch only, so the core shard must not collect these.
pytestmark = [pytest.mark.confluence_sim, pytest.mark.asyncio(loop_scope="session")]

OPEN_PAGES = ("home_O", "open", "open_child", "restricted", "restricted_child", "group_restricted", "movable",
              "unicode", "in_folder")
BLOGS = ("blog", "d_blog")


RESTRICTED = ("restricted", "group_restricted")


async def _fresh(world: cw.ConfluenceSimWorld, indexing: dict | None = None) -> None:
    """A new connector with these indexing settings: switching a setting off does not unindex what is indexed."""
    world.remove()
    await world.start(indexing=indexing)


def _queued(records: list[dict], world: cw.ConfluenceSimWorld, keys: tuple[str, ...]) -> list[tuple]:
    ids = {world.site.ids[k] for k in keys}
    return [(r["type"], r["name"], r["indexing"]) for r in records
            if r["ext"] in ids and r["indexing"] != "AUTO_INDEX_OFF"]


async def _started(world: cw.ConfluenceSimWorld) -> None:
    if world.connector_id is None:
        await world.start()


async def test_csim_fil_001_space_keys(confluence_site_world: cw.ConfluenceSimWorld) -> None:
    w, keys = confluence_site_world, confluence_site_world.site.keys
    await _started(w)
    w.spaces = "OG"
    await w.set_filters(sync={"space_keys": cw.list_filter("not_in", [
        k for k in _all_space_keys() if k not in (keys["O"], keys["G"])])})
    await w.assert_matches_source("CSIM-FIL-001 every space but D and the generated ones (not_in)")
    w.spaces = "G"
    await w.set_filters(sync={"space_keys": cw.list_filter("in", [keys["G"]])})
    await w.assert_matches_source("CSIM-FIL-001 narrowed to G")
    w.spaces = "OGD"
    await w.set_filters()
    await w.assert_matches_source("CSIM-FIL-001 widened again")


def _all_space_keys() -> list[str]:
    from connectors.confluence import confluence_sim as sim
    return [s["key"] for s in sim.ok("GET", "/wiki/api/v2/spaces?limit=250")["results"]]


async def test_csim_fil_002_page_and_blogpost_ids(confluence_site_world: cw.ConfluenceSimWorld) -> None:
    """page_ids in keeps the page with its subtree; not_in drops the subtree; blogpost_ids likewise."""
    w = confluence_site_world
    await _started(w)
    ids = w.site.ids
    subtree = ("restricted", "restricted_child", "att_restricted")
    w.only = {*subtree, "blog", "folder"}
    await w.set_filters(sync={"page_ids": cw.list_filter("in", [ids["restricted"]]),
                              "blogpost_ids": cw.list_filter("in", [ids["blog"]])})
    await w.assert_matches_source("CSIM-FIL-002 one subtree and one blogpost", allow=_folder_only)
    w.only = set(w.site.ids) - {*subtree, "blog"}
    await w.set_filters(sync={"page_ids": cw.list_filter("not_in", [ids["restricted"]]),
                              "blogpost_ids": cw.list_filter("not_in", [ids["blog"]])})
    await w.assert_matches_source("CSIM-FIL-002 all but that subtree and blogpost", allow=_folder_only)
    w.only = None
    await w.set_filters()
    await w.assert_matches_source("CSIM-FIL-002 filters cleared")


def _folder_only(problem: dict) -> bool:
    """Folders are not what the id filters name; whether one is kept is not judged here."""
    return problem.get("item") == "folder"


async def test_csim_fil_003_created_and_modified_dates(confluence_site_world: cw.ConfluenceSimWorld) -> None:
    """The test's content is minutes old, the generated site's is months old: one cut an hour ago divides them."""
    w = confluence_site_world
    await _started(w)
    cut = int((time.time() - 3600) * 1000)
    pages_and_blogs = {*OPEN_PAGES, *BLOGS, "home_G", "home_D", "g_page", "g_child", "d_page"}
    attachments = {"att_open", "att_restricted", "att_g"}
    for field in ("created", "modified"):
        w.only = set()
        await w.set_filters(sync={field: cw.date_filter(before=cut)})
        await w.assert_matches_source(f"CSIM-FIL-003 {field} before an hour ago: nothing", allow=_folder_only)
        w.only = pages_and_blogs | attachments
        await w.set_filters(sync={field: cw.date_filter(after=cut)})
        await w.assert_matches_source(f"CSIM-FIL-003 {field} after an hour ago: everything", allow=_folder_only)
    w.only = None
    await w.set_filters()


async def test_csim_idx_001_manual_indexing(confluence_site_world: cw.ConfluenceSimWorld) -> None:
    """Manual indexing: what is synced first and what is added later is openable by the right people, not queued."""
    w = confluence_site_world
    await _fresh(w)
    w.site.page("manual_new", "O")
    await w.sync()
    await w.assert_matches_source("CSIM-IDX-001 manual indexing")
    others = tuple(k for k in w.site.ids if k not in RESTRICTED)
    queued = _queued(await w.records(), w, others)
    assert not queued, f"manual indexing, yet records were queued: {queued[:10]}"


@pytest.mark.xfail(strict=True, reason=(
    "PipesHub bug: a view-restricted page is indexed although indexing is manual. Re-reading its restrictions saves "
    "it without the indexing setting (confluence_cloud/connector.py _with_current_access / _save_with_access)"))
async def test_csim_idx_003_manual_indexing_restricted_pages(confluence_site_world: cw.ConfluenceSimWorld) -> None:
    w = confluence_site_world
    await _fresh(w)
    queued = _queued(await w.records(), w, RESTRICTED)
    assert not queued, f"manual indexing, yet restricted pages were queued: {queued}"


@pytest.mark.parametrize("setting,off_key", [
    ("pages", "open"), ("blogposts", "blog"), ("page_attachments", "att_open"),
])
async def test_csim_idx_002_one_kind_not_indexed(
    confluence_site_world: cw.ConfluenceSimWorld, setting: str, off_key: str,
) -> None:
    """With one kind's indexing off its records are synced and left unindexed; the other kinds are queued."""
    w = confluence_site_world
    await _fresh(w, indexing=cw.off(setting))
    await w.assert_matches_source(f"CSIM-IDX-002 {setting} off")
    records = {r["ext"]: r for r in await w.records()}
    statuses = {k: records[w.site.ids[k]]["indexing"] for k in ("open", "blog", "att_open")}
    assert statuses[off_key] == "AUTO_INDEX_OFF", f"{setting} off, statuses {statuses}"
    on = {k: v for k, v in statuses.items() if k != off_key}
    assert "AUTO_INDEX_OFF" not in on.values(), f"{setting} off also left other kinds unindexed: {on}"
