# pyright: ignore-file

"""
Nextcloud against the simulator: who opens what (marker ``nextcloud_sim``)
===========================================================================

Each person signs in with their own Nextcloud account; their connector must hold exactly their tree (home, shares
received, group folders, external storages, federated shares) and only they may open it. See sim_world.py.

  NC-SIM-ACCESS-01  six people's own connectors on one server; every probed person (16 and the admin) opens exactly
                    their own connector's records (the long variant gives all 16 a connector)
  NC-SIM-ACCESS-02  user, group, link and pending shares, permission bits, a reshare, an expiry, an unshare: one
                    incremental sync follows each, for the sharer, the recipient and the reshare's recipient
  NC-SIM-ACCESS-03  leaving a group drops its group share and group folder, joining one adds them (not in the
                    activity feed: the next full sync), and a disabled sharer's shares go with them
  NC-SIM-ACCESS-04  a disabled account's own connector fails its sync and removes nothing; enabled again, it syncs
  NC-SIM-ACCESS-05  a federated share that goes offline keeps what was synced; back online it matches again
"""

import pytest
from connectors.nextcloud.sim_world import (
    PROBED,
    READ,
    SHARE,
    SHARE_GROUP,
    SHARE_LINK,
    SHARE_USER,
    SYNC_EMAIL,
    SYNC_UID,
    UPDATE,
    NextcloudWorld,
    long_case,
    succeeded,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.nextcloud_sim,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.timeout(5400),
]

ANGELA, DOMINIC = "angela.smith@simcorp.example.com", "dominic.smith@simcorp.example.com"
DEFAULT_OWNERS = (SYNC_EMAIL, "admin@simcorp.example.com", ANGELA, DOMINIC, "paul.hill@simcorp.example.com",
                  "meredith.mcdaniel@simcorp.example.com")


async def _parity(world: NextcloudWorld, owners: tuple[str, ...]) -> None:
    for owner in owners:
        await world.connect(owner, enable=False)
    outcomes = await world.enable_all()
    assert all(succeeded(o) for o in outcomes), outcomes
    await world.assert_matches_source("first sync, one connector each")
    # Nobody without a connector opens anything, and every owner holds their whole tree.
    assert set(world.last_report) == {world.uid_of(o) for o in owners}
    assert all(r["records"] == r["oracle"] == r["owner_opens"] for r in world.last_report.values()), world.last_report


async def test_nc_sim_access_01_own_connectors_open_only_their_own(nextcloud_world: NextcloudWorld) -> None:
    await _parity(nextcloud_world, DEFAULT_OWNERS)


@long_case
async def test_nc_sim_access_01_long_every_probed_person(nextcloud_world: NextcloudWorld) -> None:
    await _parity(nextcloud_world, PROBED)


async def test_nc_sim_access_02_shares_and_reshares(nextcloud_world: NextcloudWorld) -> None:
    world, sim = nextcloud_world, nextcloud_world.sim
    angela, dominic = world.uid_of(ANGELA), world.uid_of(DOMINIC)
    for owner in (SYNC_EMAIL, ANGELA, DOMINIC):
        await world.connect(owner)
    await world.assert_matches_source("first sync")

    sim.mkcol(angela, "it-shares")
    sim.put(angela, "it-shares/read-only.txt", "read only")
    sim.mkcol(angela, "it-shares/editable")
    sim.put(angela, "it-shares/editable/plan.md", "# plan")
    sim.mkcol(angela, "it-shares/reshareable")
    sim.put(angela, "it-shares/reshareable/brief.txt", "brief")
    sim.put(angela, "it-shares/linked.txt", "only a link")
    sim.put(angela, "it-shares/for-staff.txt", "for everyone")
    read_only = sim.share(angela, "it-shares/read-only.txt", SHARE_USER, SYNC_UID, READ)
    editable = sim.share(angela, "it-shares/editable", SHARE_USER, SYNC_UID, READ | UPDATE)
    sim.share(angela, "it-shares/reshareable", SHARE_USER, SYNC_UID, READ | SHARE)
    sim.share(angela, "it-shares/linked.txt", SHARE_LINK)
    sim.share(angela, "it-shares/for-staff.txt", SHARE_GROUP, "all-staff", READ)
    # The sync account reshares what it may, accepts a share waiting for it, and one of its shares expires.
    sim.share(SYNC_UID, "reshareable", SHARE_USER, dominic, READ)
    cases = sim.share_cases()
    sim.ocs(SYNC_UID, "POST", f"shares/pending/{cases['pending'][0]}")
    sim.mutate({"op": "expire_share", "args": {"share_id": cases["expires-later"][0]}})
    await world.sync_all()
    await world.assert_matches_source("after sharing")
    sync_view = {i["path"] for i in sim.expected(SYNC_UID)["items"]}
    assert {"read-only.txt", "editable/plan.md", "reshareable/brief.txt", "for-staff.txt"} <= sync_view
    assert "linked.txt" not in sync_view, "a link share reaches nobody's tree"
    assert "reshareable/brief.txt" in {i["path"] for i in sim.expected(dominic)["items"]}

    # A permission change is not a new item; an unshare removes it, and the reshare made from it with it.
    sim.ocs(angela, "PUT", f"shares/{read_only}", {"permissions": READ | UPDATE})
    sim.ocs(angela, "DELETE", f"shares/{editable}")
    reshareable = next(s["id"] for s in sim.ocs(angela, "GET", "shares") if s["path"].endswith("/reshareable"))
    sim.ocs(angela, "DELETE", f"shares/{reshareable}")
    await world.sync_all()
    await world.assert_matches_source("after unsharing")
    assert "reshareable/brief.txt" not in {i["path"] for i in sim.expected(dominic)["items"]}


async def test_nc_sim_access_03_groups_and_disabled_sharers(nextcloud_world: NextcloudWorld) -> None:
    world, sim = nextcloud_world, nextcloud_world.sim
    sync = await world.connect(SYNC_EMAIL)
    await world.assert_matches_source("first sync")
    before = sim.expected(SYNC_UID)["counts"]["records"]

    # Leaving all-staff drops its group shares and its external storage; the owner of a user share is disabled.
    sim.mutate({"op": "group_member", "args": {"uid": SYNC_UID, "gid": "all-staff", "member": False}},
               {"op": "set_enabled", "args": {"uid": "jessica.carr", "enabled": False}})
    after = sim.expected(SYNC_UID)["counts"]["records"]
    assert after < before, (before, after)
    # Neither change is in the activity feed, as on a real server: an incremental sync may lag, a full sync may not.
    assert succeeded(await world.sync(sync))
    assert succeeded(await world.sync(sync, full=True))
    await world.assert_matches_source("after leaving a group and a sharer disabled")

    sim.mutate({"op": "group_member", "args": {"uid": SYNC_UID, "gid": "all-staff", "member": True}},
               {"op": "set_enabled", "args": {"uid": "jessica.carr", "enabled": True}})
    assert succeeded(await world.sync(sync, full=True))
    await world.assert_matches_source("after joining again")
    assert world.last_report[SYNC_UID]["records"] == before


async def test_nc_sim_access_04_disabled_account_removes_nothing(nextcloud_world: NextcloudWorld) -> None:
    world, sim = nextcloud_world, nextcloud_world.sim
    angela = world.uid_of(ANGELA)
    connector = await world.connect(ANGELA)
    await world.assert_matches_source("first sync")
    held = {r["externalRecordId"] for r in await world.records(connector)}

    sim.mutate({"op": "set_enabled", "args": {"uid": angela, "enabled": False}})
    for full in (False, True):
        outcome = await world.sync(connector, full=full)
        assert not succeeded(outcome), f"a sync as a disabled account must not succeed: {outcome}"
        assert {r["externalRecordId"] for r in await world.records(connector)} == held, (
            f"a refused sign-in removed records (full={full})")

    # Enabled again, the person does what the product asks after a rejected sign-in: saves the password again.
    sim.mutate({"op": "set_enabled", "args": {"uid": angela, "enabled": True}})
    sim.put(angela, "back-again.txt", "back")
    assert succeeded(await world.set_password(connector, "it-nextcloud-new-app-password"))
    await world.assert_matches_source("enabled again")


async def test_nc_sim_access_05_federated_share_offline_keeps_records(nextcloud_world: NextcloudWorld) -> None:
    world, sim = nextcloud_world, nextcloud_world.sim
    sync = await world.connect(SYNC_EMAIL)
    await world.assert_matches_source("first sync")
    mount = next(m for m in sim.call("GET", "/_sim/nextcloud/mounts") if m["kind"] == "federated")
    name = mount["mount_point"].strip("/")
    below = {i["fileId"] for i in sim.expected(SYNC_UID)["items"]
             if i["path"] == name or i["path"].startswith(name + "/")}
    assert below

    sim.mutate({"op": "mount_available", "args": {"mount_id": mount["id"], "available": False}})
    for full in (False, True):
        await world.sync(sync, full=full)
        kept = {r["externalRecordId"] for r in await world.records(sync)}
        assert below <= kept, f"an offline federated share lost {len(below - kept)} record(s) (full={full})"

    sim.mutate({"op": "mount_available", "args": {"mount_id": mount["id"], "available": True}})
    assert succeeded(await world.sync(sync, full=True))
    await world.assert_matches_source("federated share back online")
