# pyright: ignore-file

"""Full resync, faults and listing edges of Confluence Cloud, against the simulator."""

from __future__ import annotations

import pytest

from connectors.confluence import confluence_sim as sim
from connectors.confluence import confluence_sim_world as cw

# No ``integration`` marker: dispatch only, so the core shard must not collect these.
pytestmark = [pytest.mark.confluence_sim, pytest.mark.asyncio(loop_scope="session")]


async def _started(world: cw.ConfluenceSimWorld) -> None:
    if world.connector_id is None:
        await world.start()


async def test_csim_res_001_full_resync(confluence_site_world: cw.ConfluenceSimWorld) -> None:
    """A full resync keeps every record's id, picks up a page it never saw and drops a trashed one."""
    w = confluence_site_world
    await _started(w)
    before = {r["ext"]: r["id"] for r in await w.records()}
    w.site.page("unseen", "G")
    sim.trash_page(w.site.ids["g_child"])
    w.site.gone.add("g_child")
    await w.sync(full=True)
    await w.assert_matches_source("CSIM-RES-001 full resync")
    after = {r["ext"]: r["id"] for r in await w.records()}
    changed = {e for e in before.keys() & after.keys() if before[e] != after[e]}
    assert not changed, f"records got new ids: {changed}"
    lost = before.keys() - after.keys() - {w.site.ids["g_child"]}
    assert not lost, f"records lost by the full resync: {lost}"


@pytest.mark.parametrize("name,rule", [
    ("token-expired", {"match": {"path_regex": "^/wiki/"}, "trigger": {"after_n": 12},
                       "effect": {"type": "status", "code": 401}}),
    ("space-permissions-503", {"match": {"path_regex": r"^/wiki/api/v2/spaces/\d+/permissions"},
                               "effect": {"type": "status", "code": 503}}),
    ("group-members-503", {"match": {"path_regex": "^/wiki/rest/api/group/(member|[^/]+/membersByGroupId)"},
                           "effect": {"type": "status", "code": 503}}),
    ("group-list-500", {"match": {"method": "GET", "path_regex": "^/wiki/rest/api/group$"},
                        "effect": {"type": "status", "code": 500}}),
    ("user-search-503", {"match": {"path_regex": "^/wiki/rest/api/search/user"},
                         "effect": {"type": "status", "code": 503}}),
])
async def test_csim_edge_001_failed_reads_change_no_access(
    confluence_site_world: cw.ConfluenceSimWorld, name: str, rule: dict,
) -> None:
    """A full sync during which a read fails removes no record and changes nobody's access."""
    w = confluence_site_world
    await _started(w)
    with sim.faults(rule):
        await w.sync(full=True)
        assert sim.faults_fired(), f"{name}: the fault never fired, so the test proves nothing"
    await w.assert_matches_source(f"CSIM-EDGE-001 {name}")
    await w.sync()
    await w.assert_matches_source(f"CSIM-EDGE-001 {name}, next sync")


async def test_csim_edge_002_long_listings(confluence_site_world: cw.ConfluenceSimWorld) -> None:
    """Listings that do not fit one page: more than 100 space permission rows, more pages than one search page
    and more attachments on one page than Confluence expands (25)."""
    w = confluence_site_world
    await _started(w)
    people = [p for p in sim.ok("GET", "/_sim/users") if p["active"] and p["email"]]
    key = w.site.keys["G"]
    for person in people:
        for operation, target in (("read", "space"), ("create", "page"), ("create", "comment")):
            resp = sim.call("POST", f"/wiki/rest/api/space/{key}/permission", {
                "subject": {"type": "user", "identifier": person["account_id"]},
                "operation": {"key": operation, "target": target}})
            assert resp.status_code in (200, 400), f"grant: HTTP {resp.status_code} {resp.text[:200]}"
    rows = sim.ok("GET", f"/wiki/api/v2/spaces/{w.site.spaces['G']['id']}/permissions?limit=250")["results"]
    assert len(rows) > 100, f"only {len(rows)} permission rows"
    for i in range(55):
        w.site.page(f"many_{i}", "O")
    for i in range(30):
        w.site.attach(f"att_many_{i}", "many_0")
    await w.sync()
    # no_product was given a grant above too; that known gap is CSIM-ACC-009's.
    await w.assert_matches_source("CSIM-EDGE-002 long listings", allow=lambda p: p.get("who") == "no_product")
