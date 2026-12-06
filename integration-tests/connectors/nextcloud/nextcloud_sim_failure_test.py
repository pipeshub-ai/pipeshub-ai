# pyright: ignore-file

"""
Nextcloud against the simulator: faults, rate limits and listing shapes (marker ``nextcloud_sim``)
================================================================================================

The sync account's own connector; after each run the connector must match the simulator's oracle, or keep what it
had while Nextcloud could not answer (sim_world.py). A fault that never fired fails the test.

  NC-SIM-FAIL-01  WebDAV listings answer 503 a few times: the sync retries and matches
  NC-SIM-FAIL-02  WebDAV and the activity feed are rate limited (429, no Retry-After, as Nextcloud sends): the sync
                  waits and matches
  NC-SIM-FAIL-03  maintenance mode (every request 503) during an incremental and a full sync removes nothing; once
                  it ends, the changes made meanwhile arrive
  NC-SIM-FAIL-04  a server that refuses ``Depth: infinity`` is listed folder by folder, the wide folder (230 files),
                  the deep chain and the unicode, emoji and RTL names of the edge-case folder included
"""

import pytest
from connectors.nextcloud.sim_world import (
    SYNC_EMAIL,
    SYNC_UID,
    NextcloudWorld,
    fault,
    long_case,
    rate_limit,
    succeeded,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.nextcloud_sim,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.timeout(3600),
]

DAV = r"^/remote\.php/dav/files/"
ACTIVITY = r"^/ocs/v[12]\.php/apps/activity/"


async def test_nc_sim_fail_01_transient_503(nextcloud_world: NextcloudWorld) -> None:
    world = nextcloud_world
    sync = await world.connect(SYNC_EMAIL, enable=False)
    world.faults(fault(DAV, 503, "PROPFIND", first_n=2))
    assert succeeded(await world.enable(sync)), "the first sync should retry listings that answered 503"
    world.clear_faults()
    await world.assert_matches_source("after listings that answered 503 twice")


async def test_nc_sim_fail_02_rate_limited(nextcloud_world: NextcloudWorld) -> None:
    world, sim = nextcloud_world, nextcloud_world.sim
    sync = await world.connect(SYNC_EMAIL)
    sim.mkcol(SYNC_UID, "it-429")
    for n in range(12):
        sim.put(SYNC_UID, f"it-429/file-{n}.txt", f"rate limited {n}")
    world.faults(rate_limit(DAV, capacity=3, refill_per_s=1.0), rate_limit(ACTIVITY, capacity=1, refill_per_s=0.5))
    assert succeeded(await world.sync(sync)), "an incremental sync under 429s should finish"
    assert succeeded(await world.sync(sync, full=True)), "a full sync under 429s should finish"
    world.clear_faults()
    await world.assert_matches_source("after syncs under rate limits")


async def test_nc_sim_fail_03_maintenance_mode_removes_nothing(nextcloud_world: NextcloudWorld) -> None:
    world, sim = nextcloud_world, nextcloud_world.sim
    sync = await world.connect(SYNC_EMAIL)
    await world.assert_matches_source("first sync")
    held = {r["externalRecordId"] for r in await world.records(sync)}

    sim.put(SYNC_UID, "made-before-maintenance.txt", "new")
    sim.delete(SYNC_UID, next(i["path"] for i in sim.expected(SYNC_UID)["items"]
                              if i["mount"] == "home" and not i["isFolder"] and "/" not in i["path"]))
    sim.knobs(maintenance=True)
    for full in (False, True):
        outcome = await world.sync(sync, full=full)
        assert not succeeded(outcome), f"a sync during maintenance mode reported success (full={full})"
        assert {r["externalRecordId"] for r in await world.records(sync)} == held, (
            f"maintenance mode removed or added records (full={full})")
    sim.knobs(maintenance=False)
    assert succeeded(await world.sync(sync))
    await world.assert_matches_source("after maintenance mode ended")


@long_case
async def test_nc_sim_fail_04_folder_by_folder_listing(nextcloud_world: NextcloudWorld) -> None:
    world, sim = nextcloud_world, nextcloud_world.sim
    sim.knobs(depth_infinity=False)
    await world.connect(SYNC_EMAIL)
    await world.assert_matches_source("listed folder by folder")
    names = {i["name"] for i in sim.expected(SYNC_UID)["items"] if i["path"].startswith("Edge cases/")}
    assert any(not n.isascii() for n in names), "the edge-case folder should hold non-ASCII names"
