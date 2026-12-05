# pyright: ignore-file

"""
Confluence Data Center on the simulator – who reads what after a first sync and a full resync
=============================================================================================

  TC-CDCSIM-ACC-001  First sync of the whole site: every probed person (at least 15: the connector's account, a
                     reader of everything, people reading through a group, a nested group, a team-only space, a
                     personal space, a user grant or a view restriction, unlicensed and disabled accounts, a PipesHub
                     user not on the site, the creator) lists exactly what Data Center lets them read, pages, blog
                     posts, comments and attachments each; the archived space is left out. Strict xfail while the
                     known bugs of CONFLUENCE_DC_SIM_ITS.md hold (it fails once they are fixed)
  TC-CDCSIM-RES-001  A full resync keeps every record id, picks up a page the connector never saw, drops a trashed
                     one, and parity holds
"""

import pytest
from connectors.confluence_dc.cdc_sim_world import (
    KINDS,
    KNOWN_BUGS,
    ConfluenceDcSimWorld,
    KnownBug,
    World,
    raise_known,
    xfail_known,
)


@pytest.mark.integration
@pytest.mark.confluence_dc_sim
@pytest.mark.asyncio(loop_scope="session")
class TestConfluenceDcSimAccess:

    @pytest.mark.xfail(strict=True, raises=KnownBug, reason="; ".join(KNOWN_BUGS))
    async def test_tc_cdcsim_acc_001_first_sync_parity(self, confluence_dc_sim_world: ConfluenceDcSimWorld) -> None:
        w = confluence_dc_sim_world
        assert str(await w.start()).lower() == "succeeded"
        counts = await w.assert_matches_source("TC-CDCSIM-ACC-001 first sync")
        assert len(w.people) >= 15, f"only {len(w.people)} people probed"
        assert {v.category for v in w.people} >= {"sync-account", "not-on-site", "creator", "unlicensed", "disabled"}
        world = World.read(w.sim)
        archived = [i for i in world.items.values() if i.archived]
        assert archived, "the simulated site has no archived space: the test proves less than it says"
        for kind in KINDS:
            assert any(c[kind] for c in counts.values()), f"no probed person reads any {kind}"
        raise_known(w)

    async def test_tc_cdcsim_res_001_full_resync(self, confluence_dc_sim_world: ConfluenceDcSimWorld) -> None:
        w = confluence_dc_sim_world
        if not w.connector_id:
            assert str(await w.start()).lower() == "succeeded"
        before = {r["ext"]: r["id"] for r in await w.records()}
        world = World.read(w.sim)
        space = next(k for k in sorted(set(world.space_of.values())) if not k.startswith("~"))
        leaf = next(i for i in sorted(world.space_of) if world.space_of[i] == space and i in before
                    and world.items[i].kind == "page" and not any(world.ancestors.get(j, [])[-1:] == [i]
                                                                  for j in world.space_of))
        new = w.create(space, "Never seen by the connector", "Made after the last sync.")
        w.trash(leaf)
        await w.sync(full=True)
        after = {r["ext"]: r["id"] for r in await w.records()}
        assert new in after, "the full resync did not pick up a page it never saw"
        assert leaf not in after, "the full resync kept a trashed page"
        kept = {e: i for e, i in before.items() if e in after}
        assert all(after[e] == i for e, i in kept.items()), "a full resync changed record ids"
        await w.assert_matches_source("TC-CDCSIM-RES-001 after a full resync")
        xfail_known(w)
