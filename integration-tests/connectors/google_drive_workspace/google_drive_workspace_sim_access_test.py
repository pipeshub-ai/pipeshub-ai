# pyright: ignore-file

"""
Google Drive (Workspace) on the simulator: who sees what after a first sync
===========================================================================

  TC-GDSIM-ACC-001  Every probed person (the sync account, members, people reached only through groups, domain and
                    "anyone" shares, the second domain, a suspended person, an outside collaborator, the org admin
                    who is in no Google account) sees exactly the items Google lets them open, within the
                    connector's reach; nothing missing, stale or stored twice
  TC-GDSIM-ACC-002  A discoverable domain or "anyone" share on an item that no synced person may read the
                    permissions of reaches its audience [known bug: strict xfail]
  TC-GDSIM-ACC-003  A suspended person sees nothing, and an outside collaborator sees only what was shared with them
"""

import logging
import os

import pytest

from connectors.google_drive_workspace.drive_sim_world import (
    DriveWorld,
    succeeded,
    unreadable_discoverable_share,
)


@pytest.mark.integration
@pytest.mark.google_drive_workspace_sim
@pytest.mark.asyncio(loop_scope="session")
class TestGoogleDriveSimAccess:

    async def test_tc_gdsim_acc_001_first_sync_matches_google(self, drive_world: DriveWorld) -> None:
        w = drive_world
        assert succeeded(await w.start())
        known = await w.assert_matches_source("after the first sync", allow=unreadable_discoverable_share(w))
        logging.getLogger("google-drive-sim").warning(
            "%d probed people; %d difference(s) from the known unreadable-share bug (TC-GDSIM-ACC-002): %s",
            len(w.people), len(known), known[:20])

    @pytest.mark.xfail(strict=True, reason=(
        "The connector reads an item's permissions as a person who listed it; Drive refuses permissions.list to a "
        "reader, so a discoverable domain share on an item no synced person may share is never stored "
        "(GoogleDriveTeamConnector._fetch_permissions keeps only the lister's own grant)"))
    async def test_tc_gdsim_acc_002_unreadable_discoverable_share(self, drive_world: DriveWorld) -> None:
        w = drive_world
        synced = w.synced_people()
        users = {u["email"].lower(): u for u in w.sim.users()}
        primary = users[w.sim.admin().lower()]["domain"]
        # A file whose owner has no PipesHub account, which no synced person may share.
        target = None
        for owner in sorted(e for e, u in users.items() if u.get("active") and e not in synced):
            listing = w.sim.drive(owner, "files", q="'me' in owners and trashed = false",
                                  fields="files(id,mimeType,driveId)", pageSize=100) or {}
            files = [f["id"] for f in listing.get("files", []) if "folder" not in f["mimeType"] and not f.get("driveId")]
            sharers = w.sim.sharers(files)
            target = next((f for f in files if not set(sharers.get(f, [])) & synced), None)
            if target:
                break
        if not target:
            pytest.skip("every file of an owner without an account has a synced sharer")
        creator = os.getenv("PIPESHUB_TEST_USER_EMAIL", "").lower()
        candidates = [e for e in sorted(w.people) if e in synced and e != creator and users[e]["domain"] == primary
                      and target not in w.sim.access(e)[0]]
        reader, viewer = candidates[0], candidates[1]
        # The reader lists it (a user grant); the viewer reaches it only through the discoverable domain share.
        w.sim.advance({"kind": "share_user", "params": {"file": target, "email": reader, "role": "reader"}},
                      {"kind": "share_domain_discoverable", "params": {"file": target, "domain": primary}})
        assert target in w.sim.access(viewer)[0], "the simulator does not let the viewer open the file"
        assert succeeded(await w.start())
        record = next(r["id"] for r in await w.records() if r["externalRecordId"] == target)
        assert record in w.kh_listing(w.people[reader]), "the reader does not see the file"
        assert record in w.kh_listing(w.people[viewer]), (
            f"{viewer} may open {target} through a discoverable share with {primary}, and PipesHub hides it")

    async def test_tc_gdsim_acc_003_suspended_and_outside_people(self, drive_world: DriveWorld) -> None:
        w = drive_world
        assert succeeded(await w.start())
        suspended = {u["email"].lower() for u in w.sim.users() if not u.get("active")} & set(w.people)
        outside = {x["email"].lower() for x in w.sim.externals()} & set(w.people)
        assert suspended, "no suspended person was probed"
        must, _, _ = w.oracle()
        for email in suspended:
            assert not must[email], f"the oracle gives suspended {email} items"
            assert not w.kh_listing(w.people[email]), f"suspended {email} sees records"
        for email in outside:
            records = {r["id"] for r in await w.records() if r["externalRecordId"] in must[email]}
            assert w.kh_listing(w.people[email]) <= records, f"{email} sees more than was shared with them"
