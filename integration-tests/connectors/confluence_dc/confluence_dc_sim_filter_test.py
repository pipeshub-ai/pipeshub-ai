# pyright: ignore-file

"""
Confluence Data Center on the simulator – sync filters and indexing filters
===========================================================================

One connector; each test sets its filters (the connector is turned off to take them, and turning it on again
syncs), then checks that every probed person lists exactly what Data Center lets them read within those filters, and
that nothing outside them is live (cdc_sim_world.py: MISSING and STALE). Narrowing a filter must remove what it now
leaves out, widening it must bring that back.

  TC-CDCSIM-FIL-001  Space keys: one space, then two, then every space but the first (in, in, not_in)
  TC-CDCSIM-FIL-002  Page ids: one page with its subtree, then every page but that subtree; blog post ids in
  TC-CDCSIM-FIL-003  Created after a cut, then modified before a cut (pages and blog posts with their children)
  TC-CDCSIM-IDX-001  Manual indexing: everything synced, nothing queued for indexing
  TC-CDCSIM-IDX-002  Attachment and comment indexing off: they are synced but not indexed, pages are
"""

from __future__ import annotations

import pytest
from connectors.confluence_dc.cdc_sim_world import (
    ConfluenceDcSimWorld,
    World,
    date_filter,
    list_filter,
    xfail_known,
)

# Indexing statuses a record has when the connector asked for it not to be indexed.
NOT_INDEXED = {"AUTO_INDEX_OFF"}


def _spaces(world: World) -> list[str]:
    """Current spaces with content, largest last (so the first two are cheap to sync)."""
    sizes: dict[str, int] = {}
    for key in world.space_of.values():
        sizes[key] = sizes.get(key, 0) + 1
    return sorted(sizes, key=lambda k: (sizes[k], k))


def _gap_cut(times: list[int]) -> int | None:
    """The middle of the widest gap between two neighbouring times, at least an hour wide, with items on both sides
    in reasonable numbers: no item sits within a minute (CQL dates are to the minute) or a time zone of it."""
    ts = sorted(t for t in times if t)
    best, cut = 0, None
    lo, hi = len(ts) // 5, len(ts) - len(ts) // 5
    for a, b in zip(ts[lo:hi], ts[lo + 1:hi + 1]):
        if b - a > best:
            best, cut = b - a, (a + b) // 2
    return cut if best >= 3600 * 1000 else None


@pytest.mark.integration
@pytest.mark.confluence_dc_sim
@pytest.mark.asyncio(loop_scope="session")
class TestConfluenceDcSimFilters:

    async def test_tc_cdcsim_fil_001_space_keys(self, confluence_dc_sim_world: ConfluenceDcSimWorld) -> None:
        w = confluence_dc_sim_world
        world = World.read(w.sim)
        first, second = _spaces(world)[:2]
        assert str(await w.start(filters={"space_keys": list_filter("in", [first])},
                                 scope=lambda wd, o: wd.space_of[o] == first)).lower() == "succeeded"
        await w.assert_matches_source(f"TC-CDCSIM-FIL-001 space {first}")
        await w.set_filters(filters={"space_keys": list_filter("in", [first, second])},
                            scope=lambda wd, o: wd.space_of[o] in (first, second))
        await w.assert_matches_source(f"TC-CDCSIM-FIL-001 spaces {first}, {second}")
        await w.set_filters(filters={"space_keys": list_filter("not_in", [first])},
                            scope=lambda wd, o: wd.space_of[o] != first)
        await w.assert_matches_source(f"TC-CDCSIM-FIL-001 every space but {first}")
        xfail_known(w)

    async def test_tc_cdcsim_fil_002_content_ids(self, confluence_dc_sim_world: ConfluenceDcSimWorld) -> None:
        w = confluence_dc_sim_world
        world = World.read(w.sim)
        space = _spaces(world)[0]
        children: dict[str, int] = {}
        for anc in world.ancestors.values():
            for a in anc:
                children[a] = children.get(a, 0) + 1
        root = max((p for p in world.space_of if world.space_of[p] == space and world.ancestors.get(p)
                    and world.items[p].kind == "page"), key=lambda p: (children.get(p, 0), p))
        if not children.get(root):
            pytest.skip(f"no page with children in {space}")

        def subtree(wd: World, o: str) -> bool:
            return o == root or root in wd.ancestors.get(o, [])

        only = {"space_keys": list_filter("in", [space]), "page_ids": list_filter("in", [root])}
        blog = next((b for b in sorted(world.space_of) if world.space_of[b] == space and
                     world.items[b].kind == "blogpost"), None)
        if blog:
            only["blogpost_ids"] = list_filter("in", [blog])
        in_scope = lambda wd, o: wd.space_of[o] == space and (
            subtree(wd, o) if wd.items[o].kind == "page" else (blog is None or o == blog))
        if w.connector_id:
            await w.set_filters(filters=only, scope=in_scope)
        else:
            assert str(await w.start(filters=only, scope=in_scope)).lower() == "succeeded"
        await w.assert_matches_source(f"TC-CDCSIM-FIL-002 page {root} with its subtree")
        await w.set_filters(filters={"space_keys": list_filter("in", [space]), "page_ids": list_filter("not_in", [root])},
                            scope=lambda wd, o: wd.space_of[o] == space and not (
                                wd.items[o].kind == "page" and subtree(wd, o)))
        await w.assert_matches_source(f"TC-CDCSIM-FIL-002 every page but the subtree of {root}")
        xfail_known(w)

    async def test_tc_cdcsim_fil_003_dates(self, confluence_dc_sim_world: ConfluenceDcSimWorld) -> None:
        w = confluence_dc_sim_world
        world = World.read(w.sim)
        space = _spaces(world)[1]
        owners = [o for o in world.space_of if world.space_of[o] == space]
        created_cut = _gap_cut([world.created[o] for o in owners])
        modified_cut = _gap_cut([world.modified[o] for o in owners])
        if created_cut is None or modified_cut is None:
            pytest.skip(f"no hour-wide gap in the dates of {space}")
        spaces = {"space_keys": list_filter("in", [space])}
        scope = lambda wd, o: wd.space_of[o] == space and wd.created[o] > created_cut
        if w.connector_id:
            await w.set_filters(filters={**spaces, "created": date_filter(after=created_cut)}, scope=scope)
        else:
            assert str(await w.start(filters={**spaces, "created": date_filter(after=created_cut)},
                                     scope=scope)).lower() == "succeeded"
        await w.assert_matches_source(f"TC-CDCSIM-FIL-003 {space} created after {created_cut}")
        await w.set_filters(filters={**spaces, "modified": date_filter(before=modified_cut)},
                            scope=lambda wd, o: wd.space_of[o] == space and wd.modified[o] < modified_cut)
        await w.assert_matches_source(f"TC-CDCSIM-FIL-003 {space} modified before {modified_cut}")
        xfail_known(w)

    async def test_tc_cdcsim_idx_001_manual_indexing(self, confluence_dc_sim_world: ConfluenceDcSimWorld) -> None:
        w = confluence_dc_sim_world
        world = World.read(w.sim)
        space = _spaces(world)[0]
        scope = lambda wd, o: wd.space_of[o] == space
        if w.connector_id:
            await w.set_filters(filters={"space_keys": list_filter("in", [space])}, scope=scope)
        else:
            assert str(await w.start(filters={"space_keys": list_filter("in", [space])}, scope=scope)).lower() \
                == "succeeded"
        await w.assert_matches_source(f"TC-CDCSIM-IDX-001 {space}, manual indexing")
        statuses = {r["type"]: set() for r in await w.records()}
        for r in await w.records():
            statuses[r["type"]].add(r["indexing"])
        queued = {t: s - NOT_INDEXED for t, s in statuses.items() if s - NOT_INDEXED}
        assert not queued, f"manual indexing, yet records were queued for indexing: {queued}"
        xfail_known(w)

    async def test_tc_cdcsim_idx_002_kinds_not_indexed(self, confluence_dc_sim_world: ConfluenceDcSimWorld) -> None:
        w = confluence_dc_sim_world
        world = World.read(w.sim)
        space = next((k for k in _spaces(world) if k.startswith("~")), _spaces(world)[0])
        off = {k: {"operator": "is", "type": "boolean", "value": False}
               for k in ("page_attachments", "page_comments", "blogpost_attachments", "blogpost_comments")}
        indexing = {"values": {**off, "enable_manual_sync": {"operator": "is", "type": "boolean", "value": False}}}
        scope = lambda wd, o: wd.space_of[o] == space
        if w.connector_id:
            await w.set_filters(filters={"space_keys": list_filter("in", [space])}, indexing=indexing, scope=scope)
        else:
            assert str(await w.start(filters={"space_keys": list_filter("in", [space])}, indexing=indexing,
                                     scope=scope)).lower() == "succeeded"
        await w.assert_matches_source(f"TC-CDCSIM-IDX-002 {space}, attachments and comments not indexed")
        records = await w.records()
        children = [r for r in records if r["type"] in ("FILE", "COMMENT", "INLINE_COMMENT")]
        pages = [r for r in records if r["type"] in ("CONFLUENCE_PAGE", "CONFLUENCE_BLOGPOST")]
        assert pages, f"no page of {space} was synced"
        wrong = [(r["type"], r["name"], r["indexing"]) for r in children if r["indexing"] not in NOT_INDEXED]
        assert not wrong, f"attachments or comments with indexing off were queued for indexing: {wrong[:10]}"
        off_pages = [(r["name"], r["indexing"]) for r in pages if r["indexing"] in NOT_INDEXED]
        assert not off_pages, f"pages were left unindexed though page indexing is on: {off_pages[:10]}"
        xfail_known(w)
