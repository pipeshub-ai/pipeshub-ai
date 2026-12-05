# pyright: ignore-file

"""
Confluence Data Center on the simulator – what a real Data Center does that a tidy one does not
================================================================================================

Edge cases from the simulator's harness scenarios (connectors-simulator ``harness/confluencedc``), each against one
space (or the whole site where the case needs it), checked by the same parity as the other files
(cdc_sim_world.py). Every fault a test injects must fire, or the test proves nothing.

  TC-CDCSIM-EDGE-001  429s (Retry-After) and transient 503s on content, comment and restriction reads during a sync
  TC-CDCSIM-EDGE-002  Comment and attachment lists capped at 2 rows a page, the next page named by the limit asked
                      for (skips rows when the cap cut the page): nothing is lost (strict xfail)
  TC-CDCSIM-EDGE-003  View restrictions whose user and group lists come one row a page, linked by ``_links.next``
  TC-CDCSIM-EDGE-004  The user list capped at 5 a page: every person still maps to their account
  TC-CDCSIM-EDGE-005  A group's member list without its sub-groups' members (CONFSERVER-101503): people who read only
                      through a nested group keep their access
  TC-CDCSIM-EDGE-006  The site under the context path /confluence: the connector's base URL carries it
"""

from __future__ import annotations

import pytest
from connectors.confluence_dc import cdc_sim_world as cdc
from connectors.confluence_dc.cdc_sim_world import (
    KNOWN_BUGS,
    ConfluenceDcSimWorld,
    KnownBug,
    World,
    list_filter,
    raise_known,
    xfail_known,
)


def _fault(path_regex: str, code: int, **trigger: object) -> dict:
    return {"match": {"method": "GET", "path_regex": path_regex}, "effect": {"type": "status", "code": code},
            "trigger": trigger}


def _busiest_space(world: World) -> str:
    """The shared space with the most comments and attachments."""
    sizes: dict[str, int] = {}
    for it in world.items.values():
        if it.via and not it.archived and it.via in world.space_of and not world.space_of[it.via].startswith("~"):
            sizes[world.space_of[it.via]] = sizes.get(world.space_of[it.via], 0) + 1
    return max(sizes, key=lambda k: (sizes[k], k))


def _space_filter(space: str) -> dict:
    return {"space_keys": list_filter("in", [space])}


def _in(space: str):
    return lambda wd, o: wd.space_of[o] == space


async def _full_sync_of(w: ConfluenceDcSimWorld, space: str) -> None:
    """A sync that reads everything of ``space`` again: the first one, or a full one after the filter is set."""
    if not w.connector_id:
        assert str(await w.start(filters=_space_filter(space), scope=_in(space))).lower() == "succeeded"
    else:
        if getattr(w, "space", None) != space:
            await w.set_filters(filters=_space_filter(space), scope=_in(space))
        await w.sync(full=True)
    w.space = space


@pytest.mark.integration
@pytest.mark.confluence_dc_sim
@pytest.mark.asyncio(loop_scope="session")
class TestConfluenceDcSimEdges:

    async def test_tc_cdcsim_edge_001_throttled_and_flaky(self, confluence_dc_sim_world: ConfluenceDcSimWorld) -> None:
        w = confluence_dc_sim_world
        space = _busiest_space(World.read(w.sim))
        w.faults(_fault(r"^/rest/api/content/\d+/child/comment$", 429, every_nth=4, max_times=10),
                 _fault(r"^/rest/api/content/\d+/restriction/", 503, every_nth=5, max_times=6),
                 _fault(r"^/rest/api/content/search$", 503, every_nth=3, max_times=2))
        await _full_sync_of(w, space)
        fired = w.clear_faults()
        # What a fault kept out of that sync must arrive with the next one, without faults.
        await w.sync()
        await w.assert_matches_source(f"TC-CDCSIM-EDGE-001 {space} after {fired} injected 429s and 503s, and one "
                                      "more sync")
        xfail_known(w)

    @pytest.mark.xfail(strict=True, raises=KnownBug, reason=KNOWN_BUGS["comment-pages-follow-next-link"])
    async def test_tc_cdcsim_edge_002_child_list_paging_by_limit(self,
                                                                 confluence_dc_sim_world: ConfluenceDcSimWorld) -> None:
        w = confluence_dc_sim_world
        space = _busiest_space(World.read(w.sim))
        w.sim.knob("child-list-paging", {"max": 2, "next": "limit"})
        await _full_sync_of(w, space)
        await w.assert_matches_source(
            f"TC-CDCSIM-EDGE-002 {space}, child lists 2 a page, next by the limit asked for",
            known=lambda p: "comment-pages-follow-next-link" if p.get("kind") == "comment"
            and p["type"] in ("DENIED", "MISSING") else None)
        raise_known(w, "comment-pages-follow-next-link")

    @pytest.mark.xfail(strict=True, raises=KnownBug, reason=KNOWN_BUGS["restriction-lists-not-paged"])
    async def test_tc_cdcsim_edge_003_restriction_paging(self, confluence_dc_sim_world: ConfluenceDcSimWorld) -> None:
        w = confluence_dc_sim_world
        space = _busiest_space(World.read(w.sim))
        w.sim.knob("child-list-paging", {"max": 1000, "next": "rows"})
        w.sim.knob("restriction-list-paging", {"max": 1, "mode": "links"})
        await _full_sync_of(w, space)
        await w.assert_matches_source(f"TC-CDCSIM-EDGE-003 {space}, restriction lists one row a page",
                                      known=lambda p: "restriction-lists-not-paged" if p["type"] == "DENIED" else None)
        raise_known(w, "restriction-lists-not-paged")

    async def test_tc_cdcsim_edge_004_user_list_paging(self, confluence_dc_sim_world: ConfluenceDcSimWorld) -> None:
        w = confluence_dc_sim_world
        w.sim.knob("restriction-list-paging", {"max": 1000, "mode": "rows"})
        w.sim.knob("user-list-max", {"max": 5})
        space = _busiest_space(World.read(w.sim))
        await _full_sync_of(w, space)
        await w.assert_matches_source(f"TC-CDCSIM-EDGE-004 {space}, users listed 5 a page")
        xfail_known(w)

    @pytest.mark.xfail(strict=True, raises=KnownBug, reason=KNOWN_BUGS["nested-members-from-member-list-only"])
    async def test_tc_cdcsim_edge_005_nested_members_not_listed(self,
                                                                confluence_dc_sim_world: ConfluenceDcSimWorld) -> None:
        w = confluence_dc_sim_world
        world = World.read(w.sim)
        team = min((k for k in set(world.space_of.values()) if not k.startswith("~")),
                   key=lambda k: len({r for it in world.items.values() if world.space_of.get(world.owner(it)) == k
                                      for r in it.readers}))
        groups = [g["name"] for g in w.sim.space_reads(team) if g["type"] == "group"
                  and not g["name"].startswith("confluence-")]
        if not groups:
            pytest.skip(f"no team group holds View on {team}")
        child = next((g["name"] for g in w.sim.dc("GET", "/rest/api/group", params={"limit": 200})["results"]
                      if g["name"] not in groups and not g["name"].startswith(("confluence-", "jira-", "atlassian-"))
                      and any((m.get("email") or "").lower() in {v.email for v in w.people}
                              for m in w.sim.dc("GET", f"/rest/api/group/{g['name']}/member",
                                                params={"limit": 200})["results"])), None)
        if child is None:
            pytest.skip("no team group with probed members to nest")
        w.sim.change("nest", parent=groups[0], child=child)
        w.sim.knob("nested-member-listing", {"value": "direct"})
        await _full_sync_of(w, team)
        await w.assert_matches_source(f"TC-CDCSIM-EDGE-005 {team} read through {child} nested in {groups[0]}, "
                                      "member lists without sub-groups",
                                      known=lambda p: "nested-members-from-member-list-only" if p["type"] == "DENIED"
                                      else None)
        raise_known(w, "nested-members-from-member-list-only")

    async def test_tc_cdcsim_edge_006_context_path(self, confluence_dc_sim_world: ConfluenceDcSimWorld,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
        w = confluence_dc_sim_world
        w.remove()
        w.connector_id, w.space = None, None
        w.sim.knob("nested-member-listing", {"value": "flat"})
        w.sim.knob("context-path", {"value": "/confluence"})
        monkeypatch.setattr(cdc, "CONNECTOR_URL", f"{cdc.CONNECTOR_URL}/confluence")
        world = World.read(w.sim)
        space = next((k for k in sorted(set(world.space_of.values())) if k.startswith("~")), _busiest_space(world))
        assert str(await w.start(filters=_space_filter(space), scope=_in(space))).lower() == "succeeded"
        await w.assert_matches_source(f"TC-CDCSIM-EDGE-006 {space} under /confluence")
        xfail_known(w)
