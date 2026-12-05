# pyright: ignore-file

"""``google_drive_individual_sim``: the personal Google Drive connector against the Google Workspace simulator.

The connected account is a simulated person with files of their own, items shared with them and shared drives.
PipesHub must show exactly what that account lists in Drive (outside the trash), to them and to the org admin who
connected it, and nothing to anyone else. Cases are listed in ``GOOGLE_DRIVE_INDIVIDUAL_SIM_ITS.md``.

The stack is the ``google_drive_workspace_sim`` one (``docker-compose.integration.google-sim.yml``): the connector
calls Google's host names, which that file answers with the simulator. Changes are made through the simulator's
Drive v3 API as the people who would make them.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncGenerator
from typing import Any

import pytest
import pytest_asyncio
from connectors.gmail.gmail_sim_world import SourceWorld, admin_login, sim_accounts
from connectors.google_drive_workspace.drive_sim_world import (
    FOLDER,
    SAFE_SUFFIXES,
    GoogleSim,
    _open_status,
    status_fault,
    succeeded,
)
from helper.oauth_token_helper import authenticate_connector_with_refresh_token
from helper.second_user import NO_ACCESS_STATUSES, SecondUser

pytestmark = [pytest.mark.integration, pytest.mark.google_drive_individual_sim, pytest.mark.asyncio(loop_scope="session")]

# The simulator checks that a client id and secret are sent, not what they are.
OAUTH = {"GDRIVE_SIM_CLIENT_ID": "connsim-drive-it.apps.googleusercontent.com",
         "GDRIVE_SIM_CLIENT_SECRET": "connsim-drive-it-client-secret"}
MANUAL_OFF = "AUTO_INDEX_OFF"
PDF = "application/pdf"
SHORTCUT = "application/vnd.google-apps.shortcut"


class DrivePersonalWorld(SourceWorld):
    """``account``: the person whose Drive is connected. ``other``: someone else, who makes changes to share."""

    account: str
    other: str

    async def start(self, *, filters: dict[str, Any] | None = None,
                    indexing: dict[str, bool] | None = None) -> str | None:
        values = {"enable_manual_sync": True, **(indexing or {})}
        config = {"auth": {"clientId": OAUTH["GDRIVE_SIM_CLIENT_ID"], "clientSecret": OAUTH["GDRIVE_SIM_CLIENT_SECRET"]},
                  "filters": {"indexing": {"values": {k: {"operator": "is", "type": "boolean", "value": v}
                                                      for k, v in values.items()}},
                              **({"sync": {"values": filters}} if filters else {})}}
        instance = self.client.create_connector(connector_type="Drive",
                                                instance_name=f"drive-personal-sim-{uuid.uuid4().hex[:8]}",
                                                scope="personal", config=config, auth_type="OAUTH")
        self.connector_id = instance.connector_id
        os.environ.update(OAUTH, GDRIVE_SIM_REFRESH_TOKEN=f"sim-refresh:{self.account}")
        await authenticate_connector_with_refresh_token(
            connector_id=self.connector_id, refresh_token_env_var="GDRIVE_SIM_REFRESH_TOKEN",
            token_url=f"{self.sim.base_url}/token", client_id_env_var="GDRIVE_SIM_CLIENT_ID",
            client_secret_env_var="GDRIVE_SIM_CLIENT_SECRET")
        return await self.enable()

    # ---- Drive, as a person ------------------------------------------------------------------------

    def write(self, person: str, method: str, path: str, body: Any = None, **params: Any) -> dict[str, Any]:
        resp = self.sim.http.request(method, f"{self.sim.base_url}/drive/v3/{path}", json=body,
                                     params={"supportsAllDrives": "true", **params},
                                     headers={"Authorization": f"Bearer sim:{person}"}, timeout=self.sim.timeout)
        assert resp.ok, f"{method} {path} as {person}: {resp.status_code} {resp.text[:300]}"
        return resp.json() if resp.content else {}

    def new(self, person: str, name: str, mime: str = PDF, parent: str | None = None) -> str:
        body = {"name": name, "mimeType": mime, **({"parents": [parent]} if parent else {})}
        return self.write(person, "POST", "files", body)["id"]

    def share(self, item: str, owner: str, with_: str) -> str:
        return self.write(owner, "POST", f"files/{item}/permissions",
                          {"type": "user", "role": "reader", "emailAddress": with_},
                          sendNotificationEmail="false")["id"]

    def meta(self, item: str) -> dict[str, Any]:
        return self.sim.drive(self.account, f"files/{item}", supportsAllDrives="true",
                              fields="id,name,mimeType,parents,driveId,modifiedTime,createdTime,fileExtension,"
                                     "ownedByMe") or {}

    # ---- the oracle ---------------------------------------------------------------------------------

    def listed(self) -> set[str]:
        """What the connected account lists in Drive (its own, shared with it, its shared drives; no trash), less
        shortcuts: the connector stores a shortcut's target, never the shortcut."""
        shortcuts, token = set(), None
        while True:
            body = self.sim.drive(self.account, "files", q=f"mimeType='{SHORTCUT}' and trashed=false", corpora="allDrives",
                                  includeItemsFromAllDrives="true", supportsAllDrives="true", pageSize=1000,
                                  **({"pageToken": token} if token else {}))
            assert body is not None, "listing the shortcuts"
            shortcuts |= {f["id"] for f in body.get("files") or []}
            if not (token := body.get("nextPageToken")):
                return self.sim.listable(self.account) - shortcuts

    async def records(self) -> list[dict[str, Any]]:
        # A placeholder stands for a parent folder the account cannot see; nobody can list or open it (checked
        # by test_gdisim_acc_002_placeholders_stay_closed), so it is not an item of Drive.
        rows = await self.graph.client.execute_query(
            "MATCH (r:Record {connectorId: $c}) WHERE r.isPlaceholder = true RETURN r.id AS id",
            {"c": self.connector_id})
        hidden = {r["id"] for r in rows or []}
        return [r for r in await super().records() if r["id"] not in hidden]

    def access(self, items: set[str] | None = None) -> dict[str, set[str]]:
        items = self.listed() if items is None else items
        creator = next(iter(self.people))
        return {e: set(items) if e in (self.account, creator) else set() for e in self.people}

    async def check(self, label: str, items: set[str] | None = None, *, exact_records: bool = True) -> None:
        await self.assert_people_see(label, self.access(items), exact_records=exact_records)


@pytest.fixture(scope="session")
def drive_personal_sim() -> GoogleSim:
    url = os.getenv("GOOGLE_SIM_URL", "").strip()
    if not url:
        from helper.source_credentials import source_unavailable

        source_unavailable("The Google Workspace simulator is not configured.", secrets=["GOOGLE_SIM_URL"])
    sim = GoogleSim(url)
    sim.call("GET", "/_sim/health")
    sim.reset()
    return sim


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def drive_personal_people(drive_personal_sim: GoogleSim, pipeshub_client: Any, users_client: Any,
                                graph_provider: Any) -> tuple[str, str, dict[str, SecondUser]]:
    """The connected account (the active person who lists the most), someone else, and the probed people: the
    org admin (creator) first, then 15 simulated people."""
    sim = drive_personal_sim
    users = [u for u in sim.users() if u.get("active") and u["email"].lower().endswith(SAFE_SUFFIXES)]
    ranked = sorted(users, key=lambda u: (-len(sim.listable(u["email"])), u["email"]))
    account, rest = ranked[0], ranked[1:15]
    emails = [u["email"].lower() for u in [account, *rest]] + ["gsim-outsider@partner.example"]
    admin = admin_login(pipeshub_client)
    people = {admin.email: admin, **await sim_accounts(pipeshub_client, users_client, graph_provider, emails)}
    return account["email"].lower(), rest[0]["email"].lower(), people


@pytest_asyncio.fixture(loop_scope="session")
async def drive_personal(drive_personal_sim: GoogleSim, drive_personal_people: Any, pipeshub_client: Any,
                         graph_provider: Any) -> AsyncGenerator[DrivePersonalWorld, None]:
    drive_personal_sim.reset()
    account, other, people = drive_personal_people
    world = DrivePersonalWorld(drive_personal_sim, pipeshub_client, graph_provider, people)
    world.account, world.other = account, other
    try:
        yield world
    finally:
        world.remove_connector()
        drive_personal_sim.reset()


# ---- access ---------------------------------------------------------------------------------------------------


async def test_gdisim_acc_001_first_sync_access(drive_personal: DrivePersonalWorld) -> None:
    w = drive_personal
    mine = w.new(w.account, "Mine.pdf")
    shared = w.new(w.other, "Shared with me.pdf")
    w.share(shared, w.other, w.account)
    private = w.new(w.other, "Not mine.pdf")
    trashed = w.new(w.account, "Trashed.pdf")
    w.write(w.account, "PATCH", f"files/{trashed}", {"trashed": True})
    assert succeeded(await w.start())
    listed = w.listed()
    assert {mine, shared} <= listed and not {private, trashed} & listed
    await w.check("first sync")


async def test_gdisim_acc_002_placeholders_stay_closed(drive_personal: DrivePersonalWorld) -> None:
    """The parent of a shared item that the account cannot see is stored as a placeholder: nobody opens it."""
    w = drive_personal
    folder = w.new(w.other, "IT hidden parent", FOLDER)
    child = w.new(w.other, "IT shared child.pdf", parent=folder)
    w.share(child, w.other, w.account)
    await w.start()
    rows = await w.graph.client.execute_query(
        "MATCH (r:Record {connectorId: $c}) WHERE r.isPlaceholder = true RETURN r.id AS id, r.externalRecordId AS ext, "
        "r.recordName AS name", {"c": w.connector_id})
    assert folder in {r["ext"] for r in rows}, "the hidden parent is a placeholder"
    assert "IT hidden parent" not in {r["name"] for r in rows}, "and does not carry its name"
    for email, user in w.people.items():
        listed = w.kh_listing(user)
        for r in rows:
            assert r["id"] not in listed, f"{email} lists a placeholder"
            status = _open_status(user, r["id"])
            assert status in NO_ACCESS_STATUSES, f"{email} opens a placeholder: HTTP {status}"


# ---- incremental ------------------------------------------------------------------------------------------------


async def test_gdisim_sync_001_changes(drive_personal: DrivePersonalWorld) -> None:
    w = drive_personal
    folder = w.new(w.account, "IT folder", FOLDER)
    renamed, moved, trashed, deleted = (w.new(w.account, f"IT {n}.pdf") for n in
                                        ("rename", "move", "trash", "delete"))
    revoked = w.new(w.other, "IT revoked.pdf")
    grant = w.share(revoked, w.other, w.account)
    granted = w.new(w.other, "IT granted later.pdf")
    await w.start()
    before = await w.record_ids()
    assert revoked in before and granted not in before

    added = w.new(w.account, "IT added ü 会議.pdf", parent=folder)
    w.write(w.account, "PATCH", f"files/{renamed}", {"name": "IT renamed.pdf"})
    root = w.meta(moved)["parents"][0]
    w.write(w.account, "PATCH", f"files/{moved}", {}, addParents=folder, removeParents=root)
    w.write(w.account, "PATCH", f"files/{trashed}", {"trashed": True})
    w.write(w.account, "DELETE", f"files/{deleted}")
    w.write(w.other, "DELETE", f"files/{revoked}/permissions/{grant}")
    w.share(granted, w.other, w.account)
    w.sim.advance({"kind": "edit", "params": {"file": renamed}})
    assert succeeded(await w.sync())
    after = {r["externalRecordId"]: r for r in await w.records()}
    assert added in after and granted in after
    assert after[renamed]["id"] == before[renamed] and after[renamed]["recordName"] == "IT renamed.pdf"
    assert after[moved]["id"] == before[moved]
    assert not {trashed, deleted, revoked} & set(after)
    await w.check("after the changes")

    w.write(w.account, "PATCH", f"files/{trashed}", {"trashed": False})
    await w.sync()
    assert trashed in await w.external_ids(), "restored from the trash"
    await w.check("after a restore")


async def test_gdisim_sync_002_full_resync(drive_personal: DrivePersonalWorld) -> None:
    w = drive_personal
    gone = w.new(w.account, "IT gone.pdf")
    await w.start()
    before = await w.record_ids()
    new = w.new(w.account, "IT before full resync.pdf")
    w.write(w.account, "DELETE", f"files/{gone}")
    assert succeeded(await w.sync(full=True))
    after = await w.record_ids()
    assert new in after and gone not in after
    assert {e: i for e, i in after.items() if e in before} == {e: i for e, i in before.items() if e in after}
    await w.check("after a full resync")


# ---- sync filters -------------------------------------------------------------------------------------------


async def _narrow_to_folder(w: DrivePersonalWorld) -> set[str]:
    """Sync everything, then keep one folder's subtree only; returns it."""
    folder = w.new(w.account, "IT scope", FOLDER)
    sub = w.new(w.account, "IT scope sub", FOLDER, folder)
    inside = {folder, sub, w.new(w.account, "IT in.pdf", parent=folder), w.new(w.account, "IT deep.pdf", parent=sub)}
    outside = w.new(w.account, "IT out.pdf")
    await w.start()
    assert outside in await w.external_ids()
    await w.set_filters({"folder_ids": {"operator": "in", "type": "list", "value": [folder]}})
    assert succeeded(await w.enable())
    return inside


async def test_gdisim_flt_001_folder_ids(drive_personal: DrivePersonalWorld) -> None:
    """Set on a connector that holds everything: only the folder's subtree can be listed or opened."""
    w = drive_personal
    inside = await _narrow_to_folder(w)
    # What is left behind in the graph is TC-GDISIM-FLT-004.
    await w.check("folder filter", inside, exact_records=False)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "Known limit: a filter that excludes more than half of the files leaves their records in the graph, linked "
    "nowhere (drive_full_sync_reconciler.py, _MAX_DELETE_FRACTION)"))
async def test_gdisim_flt_004_excluded_records_removed(drive_personal: DrivePersonalWorld) -> None:
    w = drive_personal
    inside = await _narrow_to_folder(w)
    assert await w.external_ids() == inside


async def test_gdisim_flt_002_extensions(drive_personal: DrivePersonalWorld) -> None:
    w = drive_personal
    pdf = w.new(w.account, "IT ext.pdf")
    txt = w.new(w.account, "IT ext.txt", "text/plain")
    await w.start(filters={"file_extensions": {"operator": "in", "type": "multiselect", "value": ["pdf"]}})
    keep = {i for i in w.listed() if (m := w.meta(i)).get("mimeType") == FOLDER or m.get("fileExtension") == "pdf"}
    assert pdf in keep and txt not in keep
    await w.check("only .pdf", keep)
    await w.set_filters({"file_extensions": {"operator": "in", "type": "multiselect", "value": ["txt"]}})
    await w.enable()
    keep = {i for i in w.listed() if (m := w.meta(i)).get("mimeType") == FOLDER or m.get("fileExtension") == "txt"}
    assert txt in keep
    await w.check("switched to .txt", keep)


@pytest.mark.parametrize(("field", "key"), [("modified", "modifiedTime"), ("created", "createdTime")])
async def test_gdisim_flt_003_dates(drive_personal: DrivePersonalWorld, field: str, key: str) -> None:
    """A date bound between the account's items; folders always pass."""
    from datetime import datetime

    w = drive_personal
    metas = {i: w.meta(i) for i in w.listed()}
    ms = {i: int(datetime.fromisoformat(m[key].replace("Z", "+00:00")).timestamp() * 1000)
          for i, m in metas.items() if m.get(key)}
    times = sorted(set(ms.values()))
    cut = (times[len(times) // 2 - 1] + times[len(times) // 2]) // 2000 * 1000
    keep = {i for i, m in metas.items() if m["mimeType"] == FOLDER or ms.get(i, 0) >= cut}
    await w.start(filters={field: {"operator": "is_after", "type": "datetime", "value": {"start": cut, "end": None}}})
    await w.check(f"{field} after", keep)


# ---- indexing -------------------------------------------------------------------------------------------------


async def test_gdisim_idx_001_manual_indexing(drive_personal: DrivePersonalWorld, pipeshub_client: Any) -> None:
    from helper.graph_provider_utils import async_poll_until

    w = drive_personal
    item = w.new(w.account, "IT manual.pdf")
    await w.start()
    assert {r["indexingStatus"] for r in await w.records()} == {MANUAL_OFF}
    pipeshub_client.reindex_record((await w.record_ids())[item])

    async def asked() -> bool | None:
        by = {r["externalRecordId"]: r["indexingStatus"] for r in await w.records()}
        return by[item] != MANUAL_OFF or None

    await async_poll_until(asked, timeout=120, interval=3, description="indexed on demand")


async def test_gdisim_idx_002_shared_not_indexed(drive_personal: DrivePersonalWorld) -> None:
    w = drive_personal
    mine = w.new(w.account, "IT own.pdf")
    shared = w.new(w.other, "IT theirs.pdf")
    w.share(shared, w.other, w.account)
    await w.start(indexing={"enable_manual_sync": False, "shared": False})
    status = {r["externalRecordId"]: r["indexingStatus"] for r in await w.records()}
    assert status[shared] == MANUAL_OFF and status[mine] != MANUAL_OFF


# ---- edges --------------------------------------------------------------------------------------------------


async def test_gdisim_edge_001_pages_rate_limit_and_5xx(drive_personal: DrivePersonalWorld) -> None:
    w = drive_personal
    w.sim.faults(status_fault(r"/drive/v3/files$", 429, first_n=3), status_fault(r"/drive/v3/files$", 503, after_n=4, max_times=1),
                 {"match": {"path_regex": r"/drive/v3/files$", "method": "GET"},
                  "effect": {"type": "page_token", "mode": "short"}, "trigger": {"every_nth": 2}})
    await w.start()
    assert w.sim.clear_faults(), "the faults fired"
    await w.sync()
    await w.check("after 429s, a 503 and short pages")


async def test_gdisim_edge_002_change_feed_down(drive_personal: DrivePersonalWorld) -> None:
    w = drive_personal
    await w.start()
    new = w.new(w.account, "IT during outage.pdf")
    w.sim.faults(status_fault(r"/drive/v3/changes$", 503))
    await w.sync()
    assert w.sim.clear_faults()
    await w.sync()
    assert new in await w.external_ids(), "the change is picked up by the next run"
    await w.check("after the change feed was down")


async def test_gdisim_edge_003_access_revoked(drive_personal: DrivePersonalWorld) -> None:
    """The person removes the app in Google: the run fails and nothing is removed."""
    w = drive_personal
    await w.start()
    before = await w.record_ids()
    w.sim.call("POST", "/_sim/google/oauth/revoke", {"email": w.account})
    w.sim.faults(status_fault(r"^/drive/", 401), status_fault(r"/token$", 400, method="POST"))
    outcome = await w.sync()
    w.sim.clear_faults()
    assert not succeeded(outcome), outcome
    assert await w.record_ids() == before
