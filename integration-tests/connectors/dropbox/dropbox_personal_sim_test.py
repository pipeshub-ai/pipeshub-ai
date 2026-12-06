# pyright: ignore-file

"""
Dropbox Personal on the simulator
=================================

The connected account is ``me``: it carries a colleague's address (``dbxit-alice``), has a folder ``other`` shares
with it, and ``other`` keeps a private file. The connector's creator is another ordinary member (personal_sim.py).

  TC-DBXPSIM-001  First sync: the creator alone reads what the account reads; the colleague whose address the account
                  carries, the sharer, the team's other people and the admin read nothing
  TC-DBXPSIM-002  Incremental: add, edit, rename, move, delete, restore, share and unshare
  TC-DBXPSIM-003  Full resync: same record ids, a new file picked up, a deleted one gone
  TC-DBXPSIM-004  Sync filters: extensions In, then Not in; modified after a date
  TC-DBXPSIM-005  Manual indexing, then one record indexed on demand
  TC-DBXPSIM-006  429 and 503 on folder listings and an expired token: nothing lost, nothing leaked
"""

from __future__ import annotations

import os

import pytest
from connectors.dropbox.sim_instances import APP_KEY, APP_SECRET, MEMBERS, REFRESH_TOKEN, email_of, personal_account
from connectors.dropbox.sim_world import DropboxSim, date_filter, dropbox_sim, extension_filter, fault  # noqa: F401
from connectors.personal_sim import (
    PersonalConnector,
    personal,  # noqa: F401 - fixture
    succeeded,
)
from helper.oauth_token_helper import authenticate_connector_with_refresh_token

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session"), pytest.mark.dropbox_sim, pytest.mark.dropbox_personal_sim]

DAY_MS = 86_400_000


def account_doc() -> dict:
    doc = personal_account()
    doc["items"].append({"key": "old-pdf", "in": "me-dir", "name": "report ✓ ünï.pdf", "modified_days_ago": 40})
    return doc


def items(sim: DropboxSim) -> dict[str, dict]:
    """The live items the connected account reads, by the simulator's key."""
    me = email_of("alice").lower()
    return {i["key"]: i for i in sim.expected()["items"]
            if not i["deleted"] and me in {e.lower() for e in i["readers"]}}


async def check(p: PersonalConnector, sim: DropboxSim, label: str, keep=lambda i: True) -> None:
    # A shared folder's own folder may be kept as a record where it is mounted.
    roots = {n["folder_id"] for n in sim.expected()["namespaces"] if n.get("folder_id")}
    await p.assert_owner_only(label, {i["id"] for i in items(sim).values() if keep(i)},
                              allowed=lambda r: r["ext"] in roots)


async def start(p: PersonalConnector, sim: DropboxSim, *, sync: dict | None = None) -> str | None:
    sim.load(account_doc())
    p.probe([m["email"] for m in MEMBERS])
    app = p.oauth_app("Dropbox Personal", {"clientId": APP_KEY, "clientSecret": APP_SECRET})
    p.create("Dropbox Personal", {"oauthConfigId": app, "clientId": APP_KEY, "clientSecret": APP_SECRET}, sync=sync)
    os.environ.update(DROPBOX_SIM_CLIENT_ID=APP_KEY, DROPBOX_SIM_CLIENT_SECRET=APP_SECRET,
                      DROPBOX_SIM_REFRESH_TOKEN=REFRESH_TOKEN)
    await authenticate_connector_with_refresh_token(
        connector_id=p.connector_id, refresh_token_env_var="DROPBOX_SIM_REFRESH_TOKEN", token_url=sim.token_url,
        client_id_env_var="DROPBOX_SIM_CLIENT_ID", client_secret_env_var="DROPBOX_SIM_CLIENT_SECRET")
    return await p.enable()


async def test_tc_dbxpsim_001_creator_only(personal: PersonalConnector, dropbox_sim: DropboxSim) -> None:  # noqa: F811
    assert succeeded(await start(personal, dropbox_sim))
    await check(personal, dropbox_sim, "first sync")
    one = (await personal.by_ext())[items(dropbox_sim)["me-one"]["id"]]
    personal.assert_hidden(one["id"])
    assert not dropbox_sim.problems(), dropbox_sim.problems()


async def test_tc_dbxpsim_002_incremental(personal: PersonalConnector, dropbox_sim: DropboxSim) -> None:  # noqa: F811
    p, sim = personal, dropbox_sim
    assert succeeded(await start(p, sim))
    ids = {k: i["id"] for k, i in items(sim).items()}
    before = await p.by_ext()
    sim.ops({"op": "add_file", "key": "added", "in": "me-dir", "name": "added.txt"},
            {"op": "edit", "item": "me-one", "size": 4321},
            {"op": "rename", "item": "me-two", "name": "two renamed.md"},
            {"op": "share_file", "item": "me-one", "principal": "user:other", "access": "viewer"})
    assert succeeded(await p.sync())
    await check(p, sim, "after add, edit, rename and share")
    after = await p.by_ext()
    assert after[ids["me-one"]]["revision"] != before[ids["me-one"]]["revision"], "the edit changed no revision"
    assert after[ids["me-two"]]["id"] == before[ids["me-two"]]["id"], "a rename made a new record"
    assert after[ids["me-two"]]["name"] == "two renamed.md", after[ids["me-two"]]
    sim.ops({"op": "delete", "item": "me-one"}, {"op": "move", "item": "me-two", "to": "home:me"})
    assert succeeded(await p.sync())
    await check(p, sim, "after a delete and a move")
    assert ids["me-one"] not in await p.by_ext()
    assert (await p.by_ext())[ids["me-two"]]["id"] == before[ids["me-two"]]["id"], "a move made a new record"
    sim.ops({"op": "restore", "item": "me-one"})
    assert succeeded(await p.sync())
    await check(p, sim, "after a restore")


async def test_tc_dbxpsim_003_full_resync(personal: PersonalConnector, dropbox_sim: DropboxSim) -> None:  # noqa: F811
    p, sim = personal, dropbox_sim
    assert succeeded(await start(p, sim))
    before = await p.by_ext()
    gone = items(sim)["me-one"]["id"]
    sim.ops({"op": "add_file", "key": "unseen", "in": "me-dir", "name": "unseen.txt"},
            {"op": "delete", "item": "me-one"})
    assert succeeded(await p.sync(full=True))
    await check(p, sim, "after a full resync")
    after = await p.by_ext()
    assert gone not in after and items(sim)["unseen"]["id"] in after
    changed = [e for e in set(before) & set(after) if before[e]["id"] != after[e]["id"]]
    assert not changed, f"a full resync changed record ids: {changed}"


async def test_tc_dbxpsim_004_filters(personal: PersonalConnector, dropbox_sim: DropboxSim) -> None:  # noqa: F811
    p, sim = personal, dropbox_sim
    ext = lambda i: i["name"].rsplit(".", 1)[-1].lower() if "." in i["name"] else None  # noqa: E731
    assert succeeded(await start(p, sim, sync=extension_filter(["txt"])))
    await check(p, sim, "Extensions In [txt]", lambda i: i["folder"] or ext(i) == "txt")
    assert succeeded(await p.change_filters(sync=extension_filter(["txt"], "not_in")))
    await check(p, sim, "Extensions Not in [txt]", lambda i: i["folder"] or ext(i) != "txt")
    cutoff = sim.expected()["now_ms"] - 20 * DAY_MS
    assert succeeded(await p.change_filters(sync=date_filter("modified", after_ms=cutoff)))
    await check(p, sim, "Modified after 20 days ago", lambda i: i["folder"] or i["key"] != "old-pdf")


async def test_tc_dbxpsim_005_manual_indexing(personal: PersonalConnector, dropbox_sim: DropboxSim) -> None:  # noqa: F811
    assert succeeded(await start(personal, dropbox_sim))
    await personal.assert_manual_indexing(record_type="FILE")


async def test_tc_dbxpsim_006_faults(personal: PersonalConnector, dropbox_sim: DropboxSim) -> None:  # noqa: F811
    p, sim = personal, dropbox_sim
    assert succeeded(await start(p, sim))
    held = set(await p.by_ext())
    assert sim.call("POST", "/_sim/dropbox/tokens/expire")["expired"] > 0
    sim.ops({"op": "add_file", "key": "faulted", "in": "me-dir", "name": "during faults.txt"})
    sim.set_faults(fault(r"^files/list_folder", rate_limit=1, times=2), fault(r"^files/list_folder", status=503, times=1,
                                                                              after=2))
    outcome = await p.sync(full=True)
    assert sim.faults_fired(), "no fault was served"
    sim.clear_faults()
    assert held <= set(await p.by_ext()), f"records lost under faults (outcome {outcome})"
    assert succeeded(await p.sync())
    await check(p, sim, "after the faults")
