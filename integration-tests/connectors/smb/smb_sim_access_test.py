# pyright: ignore-file

"""SMB on the simulator: who can open what.

The connector is app-level (``network_share/permissions.py``): NTFS and share ACLs are not read, so a team
connector's records are open to everyone in the organisation. These tests pin that down with the people whom the
file server treats most differently, including some it lets in nowhere, so a change in either direction shows.
Cases are listed in SMB_SIM_ITS.md.
"""

import pytest
from helper.second_user import SecondUser, create_second_user, delete_second_user

from connectors.smb.sim_world import SmbSimWorld, succeeded

pytestmark = [pytest.mark.integration, pytest.mark.smb_sim, pytest.mark.asyncio(loop_scope="session")]


async def test_smb_sim_acc_001_team_records_open_to_the_whole_org(
    smb_world: SmbSimWorld, smb_sim_people: dict[str, SecondUser],
) -> None:
    w = smb_world
    # The people differ on the server: some read nothing there, some almost everything, one is the sync account.
    readable = {i: len(w.sim.readable_by(int(i))) for i in smb_sim_people}
    assert min(readable.values()) == 0 and max(readable.values()) > 200 and len(set(readable.values())) > 5, readable

    assert succeeded(await w.start())
    await w.assert_matches("first sync")
    ids = [r["id"] for r in await w.records()]
    await w.assert_everyone(ids, {**smb_sim_people, "admin": w.admin()}, can_open=True,
                            label="app-level team connector")


async def test_smb_sim_acc_002_source_acl_changes_change_nobody(
    smb_world: SmbSimWorld, smb_sim_people: dict[str, SecondUser],
) -> None:
    """Grants, revokes and broken inheritance on the share: who opens what stays the same, and what the sync
    account itself loses closes to everyone."""
    w = smb_world
    assert succeeded(await w.start())
    ids = await w.by_external_id()
    before = {i: w.sim.readable_by(int(i)) for i in smb_sim_people}
    kinds = {c["kind"] for c in w.sim.advance(150)}
    assert {"smb_acl_granted", "smb_acl_revoked", "smb_inheritance_broken"} <= kinds
    assert any(before[i] != w.sim.readable_by(int(i)) for i in smb_sim_people)

    assert succeeded(await w.sync())
    await w.assert_matches("after the ACL changes")
    now = [r["id"] for r in await w.records()]
    await w.assert_everyone(now, smb_sim_people, can_open=True, label="after the ACL changes")
    gone = [r["id"] for r in ids.values() if r["id"] not in set(now)]
    assert gone
    await w.assert_everyone(gone, smb_sim_people, can_open=False, label="items that left the sync")


async def test_smb_sim_acc_003_a_user_added_after_the_sync_opens_everything(smb_world: SmbSimWorld) -> None:
    w = smb_world
    assert succeeded(await w.start("home"))
    late = create_second_user(w.client)
    try:
        await w.assert_everyone([r["id"] for r in await w.records()], {"late": late}, can_open=True,
                                label="a user who joined after the sync")
    finally:
        delete_second_user(w.client, late)


async def test_smb_sim_acc_004_personal_connector_cannot_reach_a_private_server(smb_world: SmbSimWorld) -> None:
    """Anyone may create a personal connector, so it must not dial addresses inside the deployment."""
    w = smb_world
    outcome = await w.start(scope="personal")
    assert outcome == "refused"
    assert await w.records() == []
