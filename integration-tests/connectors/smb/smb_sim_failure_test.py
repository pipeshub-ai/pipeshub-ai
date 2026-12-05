# pyright: ignore-file

"""SMB on the simulator: accounts the file server turns away, and a share the account may not open.

A server that stops, a missing share and a wrong password are covered on the real Samba share
(``smb_failures_test.py``). Cases are listed in SMB_SIM_ITS.md.
"""

import pytest

from connectors.smb.sim_world import SmbSimWorld, succeeded

pytestmark = [pytest.mark.integration, pytest.mark.smb_sim, pytest.mark.asyncio(loop_scope="session")]


@pytest.mark.parametrize("account", ["svc-disabled", "svc-locked", "svc-expired", "svc-mustchange"])
async def test_smb_sim_fail_001_an_account_turned_away_removes_nothing(
    smb_world: SmbSimWorld, account: str,
) -> None:
    w = smb_world
    assert succeeded(await w.start("home"))
    ids = {r["id"] for r in await w.records()}
    assert ids

    w.client.toggle_sync(w.connector_id, enable=False)
    w.client.update_connector_config(w.connector_id, w.config(username=account))
    assert not succeeded(await w.enable()), f"a sync signed in as {account} was recorded as a success"
    assert {r["id"] for r in await w.records()} == ids
    await w.assert_everyone(list(ids), {"admin": w.admin()}, can_open=True, label=f"after {account} was refused")


async def test_smb_sim_fail_002_share_acl_that_keeps_the_account_out(smb_world: SmbSimWorld) -> None:
    w = smb_world
    assert not succeeded(await w.start("restricted"))
    assert await w.records() == []
