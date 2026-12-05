# pyright: ignore-file

"""Paged listings and rejected or throttled calls against the SharePoint simulator."""

from __future__ import annotations

import pytest

from connectors.sharepoint.sim_tenants import base_tenant
from connectors.sharepoint.sim_world import SharePointWorld, succeeded

# No ``integration`` marker: dispatch only, so the core shard must not collect these.
pytestmark = [pytest.mark.sharepoint_sim_extended, pytest.mark.asyncio(loop_scope="session")]

# The listings the simulator can cut into pages, at a few entries a page. Not the user list: its next page of an
# advanced query without ConsistencyLevel is not modelled by the simulator.
SMALL_PAGES = {
    "drives_include_site_pages": False, "page_size_groups": 1, "page_size_sites": 1, "page_size_subsites": 1,
    "page_size_drives": 1, "page_size_delta": 3, "page_size_permissions": 1, "page_size_pages": 2,
    "page_size_rest_items": 1, "page_size_rest_collections": 1,
}


async def test_edge_001_every_listing_paged(sharepoint_world: SharePointWorld) -> None:
    """A first sync, an incremental and a full one with every listing a page or two long."""
    w = sharepoint_world
    assert succeeded(await w.start(base_tenant(), behaviours=SMALL_PAGES))
    await w.assert_matches_source("EDGE-001 first sync, small pages")
    w.ops(*({"op": "add_file", "parent": "eng-specs", "key": f"p{i}", "name": f"p{i}.docx"} for i in range(7)),
          {"op": "add_member", "group": "fin", "member": "frank"})
    assert succeeded(await w.sync())
    await w.assert_matches_source("EDGE-001 incremental, small pages")
    assert succeeded(await w.sync(full=True))
    await w.assert_matches_source("EDGE-001 full, small pages")


@pytest.mark.parametrize("name", ["graph-throttled", "app-disabled"])
async def test_edge_002_refused_calls_change_nothing_for_good(sharepoint_world: SharePointWorld, name: str) -> None:
    """Graph throttling with Retry-After, and the app disabled (tokens revoked) for one sync: no record or
    access is lost, and the next good sync is whole."""
    w = sharepoint_world
    assert succeeded(await w.start(base_tenant()))
    await w.assert_matches_source(f"EDGE-002 {name} before")
    w.ops({"op": "add_file", "parent": "eng-specs", "key": "later", "name": "later.docx"})
    if name == "graph-throttled":
        w.faults({"match": {"path_regex": "^/v1.0/"}, "trigger": {"probability": 1.0},
                  "effect": {"type": "rate_limit", "capacity": 5, "refill_per_s": 3}})
        assert succeeded(await w.sync(full=True))
        w.clear_faults()
    else:
        # Disabled and its issued tokens revoked: a cached token must not carry the sync through.
        w.sim.call("POST", "/_sim/sharepoint/app/disable", {"disabled": True})
        w.sim.call("POST", "/_sim/sharepoint/tokens/revoke")
        try:
            outcome = await w.sync(full=True)
            assert not succeeded(outcome), "a sync the app could not sign in for reported success"
        finally:
            w.sim.call("POST", "/_sim/sharepoint/app/disable", {"disabled": False})
        # Nothing was taken away while it could not sign in.
        await w.assert_matches_source(f"EDGE-002 {name} while disabled", allow=("MISSING",))
        w.client.toggle_sync(w.connector_id, enable=False)
        assert succeeded(await w.enable())
        assert succeeded(await w.sync(full=True))
    await w.assert_matches_source(f"EDGE-002 {name} after")
