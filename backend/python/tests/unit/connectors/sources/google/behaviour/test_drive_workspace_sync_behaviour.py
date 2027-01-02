"""Google Drive for Workspace sync, driven over a fake Drive + Admin API with the real Google client.

The connector signs in the way production does: a real service-account key signs
a domain-wide-delegation JWT per impersonated user, the fake token endpoint reads
the impersonated subject out of it, and every Drive call is answered as that user.
Our databases are in-memory fakes.
"""

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, call

import pytest
from drive_world import FOLDER, DriveWorld, FileState
from fastapi.responses import StreamingResponse
from google.auth.exceptions import RefreshError
from google_behaviour_fakes import (
    ApiRequest,
    FakeConfigService,
    FakeEntitiesProcessor,
    FakeGoogleHttp,
    FakeSyncPointStore,
    google_error,
)
from googleapiclient.errors import HttpError

from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.sources.google.common.connector_google_exceptions import (
    DriveSyncIncomplete,
    GoogleDriveError,
)
from app.connectors.sources.google.drive.team.connector import GoogleDriveTeamConnector
from app.models.entities import FileRecord, User
from app.models.permission import EntityType, Permission, PermissionType
from tests.support.log_capture import logged_line

CONNECTOR_ID = "drive-workspace-1"
ADMIN = "admin@example.com"
ALICE = "alice@example.com"
BOB = "bob@example.com"
PARTNER = "dana@partner.org"
_real_sleep = asyncio.sleep


class Workspace:
    def __init__(
        self,
        http: FakeGoogleHttp,
        records: FakeEntitiesProcessor,
        sync_points: FakeSyncPointStore,
        service_account: dict[str, Any],
    ) -> None:
        self.http = http
        self.records = records
        self.sync_points = sync_points
        self.world = DriveWorld(http)
        self.world.admin_email = ADMIN
        for email in (ADMIN, ALICE, BOB):
            self.world.add_user(email)
        records.active_users = [User(id=f"u-{e.split('@')[0]}", email=e, is_active=True) for e in (ALICE, BOB)]
        self.config: dict[str, Any] = {
            "auth": {"serviceAccountJson": json.dumps(service_account), "adminEmail": ADMIN},
        }
        self.config_service = FakeConfigService(CONNECTOR_ID, self.config)
        self.connector: Optional[GoogleDriveTeamConnector] = None

    def filters(self, **sync_values: object) -> None:
        self.config["filters"] = {"sync": {"values": sync_values}}

    async def connector_(self) -> GoogleDriveTeamConnector:
        if self.connector is None:
            self.connector = GoogleDriveTeamConnector(
                logging.getLogger("drive-workspace-behaviour"),
                self.records,
                self.sync_points,
                self.config_service,
                CONNECTOR_ID,
                "team",
                "admin-user",
            )
            assert await self.connector.init()
        return self.connector

    async def sync(self) -> None:
        """One run. A run that left part of Drive unread ends with DriveSyncIncomplete, after doing everything
        else it could; that is recorded in `incomplete` rather than raised, so a test checks what the run did
        and, where it matters, that it was reported as incomplete."""
        try:
            await (await self.connector_()).run_sync()
            self.incomplete = False
        except DriveSyncIncomplete:
            self.incomplete = True

    def names(self) -> set[str]:
        return {r.record_name for r in self.records.records.values() if not r.is_placeholder}

    def grants(self, external_id: str) -> set[tuple[Optional[str], str, str]]:
        return {
            (p.email or p.external_id, p.entity_type.name, p.type.name)
            for p in self.records.permissions.get(external_id, [])
        }

    def user_checkpoint(self, email: str) -> Optional[str]:
        user_id = self.world.users[email].user_id
        value = self.sync_points.value(f"/users/{user_id}")
        return value.get("pageToken") if value else None

    def impersonated(self) -> set[str]:
        return {r.identity for r in self.http.requests if r.path.startswith("/drive/v3/")}


@pytest.fixture(autouse=True)
def no_pacing_delays(monkeypatch: pytest.MonkeyPatch) -> None:
    """The per-user pause between sync batches is pacing, not behaviour."""

    async def _sleep(delay: float, *args: object, **kwargs: object) -> None:
        await _real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _sleep)


@pytest.fixture
async def ws(
    google_http: FakeGoogleHttp,
    records: FakeEntitiesProcessor,
    sync_points: FakeSyncPointStore,
    service_account_info: dict[str, Any],
) -> AsyncIterator[Workspace]:
    workspace = Workspace(google_http, records, sync_points, service_account_info)
    yield workspace
    if workspace.connector is not None:
        await workspace.connector.cleanup()
    assert not google_http.unrouted, google_http.unrouted


def reader(email: str) -> dict[str, Any]:
    return {"type": "user", "role": "reader", "emailAddress": email}


# --- identities, users and groups --------------------------------------------


async def test_an_outsiders_address_handed_to_another_google_account_loses_the_earlier_accounts_shares(ws: Workspace) -> None:
    """Someone outside the Workspace is never listed. Once a share names their address under another permissionId, the
    earlier account's shares stop reaching that address, even on items not read again."""
    ws.world.add_item("old", "old.txt", parent="root-bob", owner=BOB, perms=[{**reader(PARTNER), "id": "perm-partner-1"}])
    await ws.sync()
    assert PARTNER in {p.email for p in ws.records.permissions["old"]}

    ws.world.add_item("new", "new.txt", parent="root-bob", owner=BOB, perms=[{**reader(PARTNER), "id": "perm-partner-2"}])
    await ws.sync()

    assert PARTNER in {p.email for p in ws.records.permissions["new"]}
    assert PARTNER not in {p.email for p in ws.records.permissions["old"]}
    accounts = ws.records.source_accounts(CONNECTOR_ID)
    assert accounts.holds(PARTNER, "perm-partner-2") and not accounts.holds(PARTNER, "perm-partner-1")


async def test_the_new_holder_of_a_reused_address_gets_the_shares_naming_its_permission_id_only(ws: Workspace) -> None:
    """Drive names a grantee by its permissionId, not its Directory id. Once Alice's address belongs to a new
    account, its permissionId is noted against that account, so a share naming it passes the check and one naming
    the earlier account's does not. The groups the connector builds for her name her by her Directory id."""
    alice = ws.world.users[ALICE]
    ws.records.reuse_address(CONNECTOR_ID, ALICE, alice.user_id)
    ws.world.add_item("mine", "mine.txt", parent="root-bob", owner=BOB,
                      perms=[{**reader(ALICE), "id": alice.permission_id}])

    await ws.sync()

    accounts = ws.records.source_accounts(CONNECTOR_ID)
    assert [p.external_id for p in ws.records.permissions["mine"] if p.email == ALICE] == [alice.permission_id]
    assert accounts.holds(ALICE, alice.permission_id)
    assert not accounts.holds(ALICE, "perm-of-the-deleted-account")
    own = [p for perms in ws.records.record_group_permissions.values() for p in perms if p.email == ALICE]
    assert own and {p.external_id for p in own} == {alice.user_id}


async def test_an_address_the_listing_hands_to_a_new_account_gets_its_shares_on_that_first_run(ws: Workspace) -> None:
    """Inside a sync run the listing's change of hands is judged once the listing is done. The permissionIds are read
    after that, so the new account's shares are written on the run that first lists it, not one run later."""
    from app.connectors.core.base.data_processor.source_accounts import (
        _bucket,
        source_accounts_key,
    )
    from app.connectors.core.sync.full_sync_coverage import FullSyncSeen
    from app.connectors.core.sync.run_context import reset_run_sync_id, set_run_sync_id

    alice = ws.world.users[ALICE]
    accounts = ws.records.source_accounts(CONNECTOR_ID)
    accounts.config_service.values[source_accounts_key(CONNECTOR_ID, _bucket(ALICE))] = {
        "linked": {ALICE: "directory-id-of-the-earlier-account"}}
    accounts.config_service.values[source_accounts_key(CONNECTOR_ID)] = {"seeded": True, "version": "v1"}
    ws.world.add_item("mine", "mine.txt", parent="root-bob", owner=BOB,
                      perms=[{**reader(ALICE), "id": alice.permission_id}])

    # As the processor reports a full sync with no gap: only then does the end of the listing judge a change of hands.
    ws.records._full_sync_run = lambda _connector_id: FullSyncSeen()
    linked = ws.records.on_new_app_users

    async def check_then_link(users: list[Any]) -> None:
        # As the processor: the account check runs on the listing before it links anyone.
        assert await accounts.before_link(users)
        await linked(users)

    ws.records.on_new_app_users = check_then_link
    token = set_run_sync_id("full-1")
    try:
        await ws.sync()
    finally:
        reset_run_sync_id(token)

    assert accounts.holder_ids(ALICE) == {alice.user_id}
    assert [p.external_id for p in ws.records.permissions["mine"] if p.email == ALICE] == [alice.permission_id]


def _asked_for_a_full_sync(ws: Workspace) -> AsyncMock:
    ws.records.owe_full_sync = AsyncMock()
    return ws.records.owe_full_sync


def _drive_does_not_say_who_alice_is(ws: Workspace, status: int = 500, reason: str = "backendError") -> None:
    # Only that question fails. Were her own Drive's sync to fail with it, that sync's first full read would bring the
    # items shared with her once Drive answers, before any full sync.
    ws.http.fail("GET", r".*/drive/v3/about", status, reason,
                 when=lambda req: ws.world.email_of(req.identity) == ALICE and req.query.get("fields") == "user(permissionId)")


def _refuse_grants_of_other_accounts(ws: Workspace) -> None:
    """As the processor: a grant at a re-used address that does not name its present holder is not written."""
    accounts = ws.records.source_accounts(CONNECTOR_ID)
    new_records, new_permissions = ws.records.on_new_records, ws.records.on_updated_record_permissions

    async def held(permissions: list[Any]) -> list[Any]:
        await accounts.ensure_loaded([p.email for p in permissions if p.email])
        return [p for p in permissions if not p.email or accounts.holds(p.email, p.external_id)]

    async def on_new_records(batch: list[tuple[Any, list[Any]]], **kwargs: object) -> None:
        await new_records([(record, await held(permissions)) for record, permissions in batch], **kwargs)

    async def on_updated_record_permissions(record: object, permissions: list[Any]) -> None:
        await new_permissions(record, await held(permissions))

    ws.records.on_new_records = on_new_records
    ws.records.on_updated_record_permissions = on_updated_record_permissions


@pytest.mark.parametrize(("status", "reason"), [(500, "backendError"), (404, "notFound")])
async def test_a_permission_id_drive_did_not_give_does_not_stop_the_run_and_its_shares_come_with_a_full_sync(
    ws: Workspace, caplog: pytest.LogCaptureFixture, status: int, reason: str,
) -> None:
    """Without the new holder's permissionId its shares are refused and the items' sync points move past them. The run
    goes on for everyone else and says how many accounts wait. Once Drive answers, also for an account it refused before,
    a full sync is asked for, once, which writes them."""
    asked = _asked_for_a_full_sync(ws)
    _refuse_grants_of_other_accounts(ws)
    alice = ws.world.users[ALICE]
    ws.records.reuse_address(CONNECTOR_ID, ALICE, alice.user_id)
    ws.world.add_item("mine", "mine.txt", parent="root-bob", owner=BOB,
                      perms=[{**reader(ALICE), "id": alice.permission_id}])
    _drive_does_not_say_who_alice_is(ws, status, reason)

    with caplog.at_level(logging.WARNING):
        await ws.sync()

    assert {p.email for p in ws.records.permissions["mine"]} == {BOB}
    logged_line(caplog.records, logging.WARNING, "The shares of 1 account(s) at a re-used address were left out")
    assert ("Could not read the Drive permission id" in caplog.text) == (status == 500)
    await ws.sync()
    asked.assert_not_awaited()          # still unread: a full sync would write nothing more

    ws.http.clear_faults()
    await ws.sync()

    asked.assert_awaited_once_with(CONNECTOR_ID)
    assert {p.email for p in ws.records.permissions["mine"]} == {BOB}, "an item that did not change is not read again"
    caplog.clear()
    await _runner_full_sync(ws, delete_sync_points=True)

    assert {p.email: p.external_id for p in ws.records.permissions["mine"]}[ALICE] == alice.permission_id
    assert "were left out" not in caplog.text
    await ws.sync()
    asked.assert_awaited_once()


@pytest.mark.parametrize("listing", ["whole", "cut", "delegated admin's", "unreadable row", "row without an address"])
async def test_an_account_a_whole_listing_no_longer_shows_is_not_waited_for(ws: Workspace, listing: str) -> None:
    """Alice's account was deleted before its permissionId was read. A listing that may leave people out, or that lists her
    in a row that cannot be used, forgets nobody."""
    _asked_for_a_full_sync(ws)
    alice = ws.world.users[ALICE].user_id
    ws.records.reuse_address(CONNECTOR_ID, ALICE, alice)
    _drive_does_not_say_who_alice_is(ws)
    await ws.sync()

    def waiting() -> list[str]:
        return ws.sync_points.value("/unread_permission_ids")["accounts"]

    assert waiting() == [alice]
    ws.http.clear_faults()
    lost_row = {"unreadable row": {"name": "Alice"}, "row without an address": {"primaryEmail": ""}}.get(listing)
    if lost_row:
        ws.world.directory_rows[ALICE] = lost_row
    else:
        ws.world.users.pop(ALICE)
        ws.records.active_users = [u for u in ws.records.active_users if u.email != ALICE]
    ws.world.cut_user_listing = set() if listing == "cut" else None
    ws.world.delegated_admin = listing == "delegated admin's"
    await ws.sync()

    assert waiting() == ([] if listing == "whole" else [alice])


async def test_an_account_a_cut_full_sync_left_out_is_still_waited_for(ws: Workspace) -> None:
    """A full sync starts by deleting sync points. Its listing leaves Alice out, so nothing reads her permissionId then: the
    run that does must still know that her shares were left out."""
    asked = _asked_for_a_full_sync(ws)
    ws.records.reuse_address(CONNECTOR_ID, ALICE, ws.world.users[ALICE].user_id)
    _drive_does_not_say_who_alice_is(ws)
    await ws.sync()
    ws.http.clear_faults()

    ws.world.cut_user_listing = {ALICE}
    ws.sync_points.prepare_full_sync()
    ws.records.begin_full_sync_run(CONNECTOR_ID)
    await ws.sync()
    ws.records.full_sync_seen = None
    asked.assert_not_awaited()

    ws.world.cut_user_listing = None
    await ws.sync()
    asked.assert_awaited_once_with(CONNECTOR_ID)


async def test_a_full_sync_that_reads_the_permission_id_asks_for_no_other(ws: Workspace) -> None:
    asked = _asked_for_a_full_sync(ws)
    ws.records.reuse_address(CONNECTOR_ID, ALICE, ws.world.users[ALICE].user_id)
    _drive_does_not_say_who_alice_is(ws)
    await ws.sync()

    ws.http.clear_faults()
    ws.records.begin_full_sync_run(CONNECTOR_ID)
    await ws.sync()

    asked.assert_not_awaited()


@pytest.mark.parametrize("answers_again", [True, False])
async def test_a_full_sync_that_could_not_be_asked_for_is_asked_for_by_the_next_run(
    ws: Workspace, caplog: pytest.LogCaptureFixture, *, answers_again: bool,
) -> None:
    """The next run knows Alice's permission id, from Drive or, when Drive fails again, from the run that noted it."""
    asked = _asked_for_a_full_sync(ws)
    asked.side_effect = [RuntimeError("the full sync could not be written"), None]
    ws.records.reuse_address(CONNECTOR_ID, ALICE, ws.world.users[ALICE].user_id)
    _drive_does_not_say_who_alice_is(ws)
    await ws.sync()
    ws.http.clear_faults()

    caplog.clear()
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError, match="full sync"):
        await ws.sync()
    logged_line(caplog.records, logging.WARNING, "The shares of 1 account(s) at a re-used address were left out")
    if not answers_again:
        _drive_does_not_say_who_alice_is(ws)
    caplog.clear()
    await ws.sync()

    asked.assert_has_awaits([call(CONNECTOR_ID)] * 2)
    assert asked.await_count == 2
    assert "were left out" not in caplog.text
    assert ws.sync_points.value("/unread_permission_ids")["accounts"] == []


async def test_a_permission_id_noted_before_stays_good_when_drive_does_not_answer_again(ws: Workspace) -> None:
    """An account's permissionId does not change: one noted by an earlier run still passes its shares."""
    asked = _asked_for_a_full_sync(ws)
    alice = ws.world.users[ALICE]
    ws.records.reuse_address(CONNECTOR_ID, ALICE, alice.user_id)
    await ws.sync()
    _drive_does_not_say_who_alice_is(ws)

    await ws.sync()
    ws.http.clear_faults()
    await ws.sync()

    accounts = ws.records.source_accounts(CONNECTOR_ID)
    await accounts.ensure_loaded([ALICE])
    assert accounts.holds(ALICE, alice.permission_id)
    asked.assert_not_awaited()


async def test_an_unlicensed_run_reads_no_permission_id_and_an_unread_one_does_not_stop_it(ws: Workspace) -> None:
    """Without a licence no share is read or written, so a re-used address's holder needs no permissionId: Drive failing
    to answer for one must not stop everyone else's items from syncing."""
    alice = ws.world.users[ALICE]
    ws.records.reuse_address(CONNECTOR_ID, ALICE, alice.user_id)
    ws.world.add_item("b1", "bob.txt", parent="root-bob", owner=BOB)
    ws.records.skips_permission_writes = AsyncMock(return_value=True)
    ws.http.fail("GET", r".*/drive/v3/about", 500, "backendError",
                 when=lambda req: ws.world.email_of(req.identity) == ALICE)

    await ws.sync()

    assert "bob.txt" in ws.names()


async def test_an_account_suspended_in_the_listing_loses_its_shares_though_a_permission_id_could_not_be_read(
    ws: Workspace,
) -> None:
    """With a permissionId unread, what the complete listing proves is still applied: Bob, suspended in it, keeps no
    share."""
    alice = ws.world.users[ALICE]
    ws.world.add_item("b1", "shared.txt", parent="root-alice", owner=ALICE, perms=[reader(BOB)])
    await ws.sync()
    assert BOB in {p.email for p in ws.records.permissions["b1"]}

    ws.records.reuse_address(CONNECTOR_ID, ALICE, alice.user_id)
    ws.world.users[BOB].suspended = True
    ws.http.fail("GET", r".*/drive/v3/about", 500, "backendError",
                 when=lambda req: ws.world.email_of(req.identity) == ALICE)

    await ws.sync()
    assert BOB not in {p.email for p in ws.records.permissions["b1"]}


async def test_each_users_drive_is_read_as_that_user_through_domain_wide_delegation(ws: Workspace) -> None:
    ws.world.add_item("a1", "alice.txt", parent="root-alice", owner=ALICE)
    ws.world.add_item("b1", "bob.txt", parent="root-bob", owner=BOB)

    await ws.sync()

    assert ws.names() == {"alice.txt", "bob.txt"}
    assert {ALICE, BOB, ADMIN} <= ws.impersonated()
    assert {ADMIN, ALICE, BOB} <= ws.http.impersonated_subjects()
    assert ws.grants("a1") == {(ALICE, "USER", "OWNER")}
    assert ws.grants("b1") == {(BOB, "USER", "OWNER")}


async def test_service_account_sign_in_uses_delegated_tokens_and_writes_no_settings(ws: Workspace) -> None:
    ws.world.add_item("a1", "alice.txt", parent="root-alice", owner=ALICE)

    await ws.sync()
    await ws.sync()

    assert ws.names() == {"alice.txt"}
    assert {t["grant_type"] for t in ws.http.token_requests} == {"urn:ietf:params:oauth:grant-type:jwt-bearer"}
    assert ws.config_service.writes == []
    assert "credentials" not in ws.config


async def test_a_listed_creator_is_never_linked_to_the_admin(ws: Workspace) -> None:
    ws.records.authenticator_emails["admin-user"] = ALICE

    await ws.sync()

    assert ws.records.linked_authenticators == []
    assert ws.records.authenticator_links == {}
    assert ws.records.app_users[ADMIN].source_user_id == ws.world.users[ADMIN].user_id


async def test_an_unlisted_creator_is_linked_to_the_admin(ws: Workspace) -> None:
    ws.records.authenticator_emails["admin-user"] = "vendor@elsewhere.com"

    await ws.sync()

    admin_id = ws.world.users[ADMIN].user_id
    assert ws.records.linked_authenticators == [(CONNECTOR_ID, "admin-user", ADMIN, admin_id)]
    assert ws.records.app_users[ADMIN].source_user_id == admin_id


async def test_a_stale_link_goes_on_the_next_sync(ws: Workspace) -> None:
    ws.records.authenticator_emails["admin-user"] = ALICE
    ws.records.authenticator_links[CONNECTOR_ID] = ("admin-user", ADMIN, ws.world.users[ADMIN].user_id)

    await ws.sync()

    assert ws.records.authenticator_links == {}


async def test_an_alias_creator_is_not_linked(ws: Workspace) -> None:
    ws.world.aliases["alice.a@example.com"] = ALICE
    ws.records.authenticator_emails["admin-user"] = "Alice.A@example.com"

    await ws.sync()

    assert ws.records.linked_authenticators == []
    assert ws.records.authenticator_links == {}


async def test_an_admin_alias_creator_keeps_the_link(ws: Workspace) -> None:
    ws.world.aliases["root@example.com"] = ADMIN
    ws.records.authenticator_emails["admin-user"] = "root@example.com"

    await ws.sync()

    assert ws.records.authenticator_links[CONNECTOR_ID][1] == ADMIN


async def test_an_admin_email_configured_as_an_alias_registers_the_primary_account(ws: Workspace) -> None:
    ws.world.aliases["it@example.com"] = ADMIN
    ws.config["auth"]["adminEmail"] = "it@example.com"
    ws.records.authenticator_emails["admin-user"] = "vendor@elsewhere.com"

    await ws.sync()

    assert ws.records.linked_authenticators == [(CONNECTOR_ID, "admin-user", ADMIN, ws.world.users[ADMIN].user_id)]


async def test_users_and_groups_are_read_to_the_last_page(ws: Workspace) -> None:
    for n in range(3):
        ws.world.add_user(f"extra{n}@example.com")
    ws.world.add_group("eng@example.com", [ALICE, BOB, "extra0@example.com", "extra1@example.com", "extra2@example.com"])
    ws.world.add_group("ops@example.com", [BOB])
    ws.world.add_group("empty-ish@example.com", [ALICE])

    await ws.sync()

    assert set(ws.records.app_users) == {ADMIN, ALICE, BOB, "extra0@example.com", "extra1@example.com", "extra2@example.com"}
    assert {m.email for m in ws.records.user_groups["eng@example.com"][1]} == {
        ALICE, BOB, "extra0@example.com", "extra1@example.com", "extra2@example.com"
    }
    assert set(ws.records.user_groups) == {
        "eng@example.com", "ops@example.com", "empty-ish@example.com", "workspace-members", "domain-members:example.com"
    }


async def test_a_failed_group_member_read_leaves_the_stored_group_alone(ws: Workspace) -> None:
    ws.world.add_group("eng@example.com", [ALICE, BOB])
    await ws.sync()
    ws.http.fail("GET", "/admin/directory/v1/groups/eng@example.com/members", 500, "backendError")

    await ws.sync()

    assert {m.email for m in ws.records.user_groups["eng@example.com"][1]} == {ALICE, BOB}


async def test_removing_the_last_member_of_a_group_removes_their_group_access(ws: Workspace) -> None:
    ws.world.add_group("eng@example.com", [BOB])
    await ws.sync()
    ws.world.groups["eng@example.com"]["members"] = []

    await ws.sync()

    assert ws.records.user_groups["eng@example.com"][1] == []


async def test_directory_quota_errors_are_retried_with_backoff(ws: Workspace, backoff_sleeps: list[float]) -> None:
    ws.http.fail("GET", "/admin/directory/v1/users", 429, "rateLimitExceeded", times=2)

    await ws.sync()

    assert ALICE in ws.records.app_users
    assert len(backoff_sleeps) == 2


async def test_a_user_whose_delegation_is_refused_does_not_stop_the_others(ws: Workspace) -> None:
    ws.world.add_item("a1", "alice.txt", parent="root-alice", owner=ALICE)
    ws.world.add_item("b1", "bob.txt", parent="root-bob", owner=BOB)
    ws.http.refused_subjects.add(ALICE)

    await ws.sync()

    assert ws.names() == {"bob.txt"}
    assert ws.user_checkpoint(ALICE) is None
    assert ws.user_checkpoint(BOB) is not None


async def test_only_users_active_in_pipeshub_are_synced(ws: Workspace) -> None:
    ws.world.add_item("a1", "alice.txt", parent="root-alice", owner=ALICE)
    ws.world.add_item("b1", "bob.txt", parent="root-bob", owner=BOB)
    ws.records.active_users = [u for u in ws.records.active_users if u.email == ALICE]

    await ws.sync()

    assert ws.names() == {"alice.txt"}
    assert BOB not in {r.identity for r in ws.http.calls("GET", "/drive/v3/(files|changes)")}


# --- sharing ------------------------------------------------------------------


async def test_user_group_domain_and_link_sharing_is_mapped(ws: Workspace) -> None:
    ws.world.add_group("eng@example.com", [BOB])
    ws.world.add_item("shared", "plan.txt", parent="root-alice", owner=ALICE, perms=[
        {"type": "user", "role": "writer", "emailAddress": BOB},
        {"type": "user", "role": "commenter", "emailAddress": "outsider@other.org"},
        {"type": "group", "role": "reader", "emailAddress": "eng@example.com"},
        {"type": "domain", "role": "reader", "domain": "example.com"},
    ])
    ws.world.add_item("linked", "open.txt", parent="root-alice", owner=ALICE, perms=[
        {"type": "user", "role": "writer", "emailAddress": BOB},
        {"type": "anyone", "role": "reader", "allowFileDiscovery": False},
    ])

    await ws.sync()

    grants = ws.grants("shared")
    assert {(ALICE, "USER", "OWNER"), (BOB, "USER", "WRITE"), ("eng@example.com", "GROUP", "READ")} <= grants
    assert ("outsider@other.org", "USER", "READ") in grants, "a commenter is stored as a reader"
    assert {g[1] for g in grants} == {"USER", "GROUP"}, "domain sharing names nobody, so it is not stored as a grant"
    assert ws.grants("linked") == {(ALICE, "USER", "OWNER"), (BOB, "USER", "WRITE")}, (
        "link sharing names nobody, so it is not stored as a grant"
    )


async def test_without_a_licence_key_no_sharing_or_group_is_read_and_the_files_still_sync(ws: Workspace) -> None:
    ws.world.add_group("eng@example.com", [BOB])
    ws.world.add_item("shared", "plan.txt", parent="root-alice", owner=ALICE, perms=[
        {"type": "user", "role": "writer", "emailAddress": BOB},
        {"type": "group", "role": "reader", "emailAddress": "eng@example.com"},
    ])
    ws.records.skips_permission_writes = AsyncMock(return_value=True)  # unlicensed: the processor keeps what is stored

    await ws.sync()

    assert "plan.txt" in ws.names()
    assert not ws.incomplete, "an item whose sharing is not read is not a failed item"
    assert ws.http.calls("GET", "/drive/v3/files/[^/]+/permissions") == []
    assert ws.http.calls("GET", "/admin/directory/v1/groups(/[^/]+/members)?") == []
    assert ws.grants("shared") == set()


def discoverable(kind: str, **extra: object) -> dict:
    return {"type": kind, "role": "reader", "allowFileDiscovery": True, **extra}


async def test_a_discoverable_domain_or_anyone_share_grants_the_enabled_people_of_the_audience(ws: Workspace) -> None:
    ws.world.add_item("f-domain", "pricing.txt", parent="root-alice", owner=ALICE, perms=[discoverable("domain", domain="example.com")])
    ws.world.add_item("f-anyone", "open.txt", parent="root-alice", owner=ALICE, perms=[discoverable("anyone")])
    ws.world.add_item("f-partner", "p.txt", parent="root-alice", owner=ALICE, perms=[discoverable("domain", domain="partner.com")])
    ws.world.add_item("f-link", "l.txt", parent="root-alice", owner=ALICE, perms=[
        {"type": "domain", "role": "reader", "domain": "example.com", "allowFileDiscovery": False},
        {"type": "anyone", "role": "reader", "allowFileDiscovery": False},
    ])
    await ws.sync()

    assert ("domain-members:example.com", "GROUP", "READ") in ws.grants("f-domain")
    assert ("workspace-members", "GROUP", "READ") in ws.grants("f-anyone")
    for external_id in ("f-partner", "f-link"):
        assert {g[1] for g in ws.grants(external_id)} == {"USER"}, external_id
    assert {m.email for m in ws.records.user_groups["workspace-members"][1]} == {ADMIN, ALICE, BOB}


def _forget_the_marker(ws: Workspace) -> None:
    """An install from before discoverable shares were stored: synced, with no marker."""
    for key in [k for k in ws.sync_points.sync_points if k.endswith("discoverable_shares_read")]:
        del ws.sync_points.sync_points[key]


def _share_without_a_change(ws: Workspace, file_id: str, share: dict) -> None:
    """A share the change feed never reports: only a full read of the file finds it."""
    ws.world.files[file_id].perms = [*ws.world.files[file_id].perms, share]


async def test_the_first_run_reads_every_drive_in_full_once_so_stored_shares_get_their_audience_grant(ws: Workspace) -> None:
    ws.world.add_item("f1", "a.txt", parent="root-alice", owner=ALICE)
    await ws.sync()
    _forget_the_marker(ws)
    _share_without_a_change(ws, "f1", discoverable("anyone"))

    await ws.sync()
    assert ("workspace-members", "GROUP", "READ") in ws.grants("f1"), "the checkpoints were cleared and the drive read again"
    marker_writes = [k for k, _ in ws.sync_points.writes if k.endswith("discoverable_shares_read")]
    assert len(marker_writes) == 2  # once on the first run, once on this one

    _share_without_a_change(ws, "f1", {"type": "user", "role": "reader", "emailAddress": BOB})
    await ws.sync()
    assert (BOB, "USER", "READ") not in ws.grants("f1"), "incremental again: an unreported change is not read"
    assert len([k for k, _ in ws.sync_points.writes if k.endswith("discoverable_shares_read")]) == 2


async def test_a_run_that_fails_after_the_marker_still_reads_in_full_next_time(ws: Workspace) -> None:
    ws.world.add_item("f1", "a.txt", parent="root-alice", owner=ALICE)
    await ws.sync()
    _forget_the_marker(ws)
    _share_without_a_change(ws, "f1", discoverable("anyone"))
    ws.http.fail("GET", "/drive/v3/files", 500, None, when=lambda r: r.identity == ALICE)

    await ws.sync()
    assert ws.incomplete is True
    assert ws.user_checkpoint(ALICE) is None, "the checkpoint stays cleared, so the next run starts from the beginning"

    ws.http.clear_faults()
    await ws.sync()
    assert ("workspace-members", "GROUP", "READ") in ws.grants("f1")


async def test_a_suspended_person_is_not_in_the_audience(ws: Workspace) -> None:
    ws.world.users[BOB].suspended = True
    await ws.sync()
    assert BOB not in {m.email for m in ws.records.user_groups["workspace-members"][1]}


async def test_audience_groups_dropped_while_unlicensed_are_written_by_the_first_licensed_run(ws: Workspace) -> None:
    """Without a licence the processor drops group writes without raising: the groups' new members must not be
    recorded as written, or the first licensed run keeps the people the source no longer counts."""
    await ws.sync()
    new = "carol@example.com"
    assert new not in {m.email for m in ws.records.user_groups["workspace-members"][1]}

    licensed = False
    write = ws.records.on_new_user_groups

    async def gated_write(groups: list) -> None:
        if licensed:
            await write(groups)

    async def skips(_: str | None) -> bool:
        return not licensed

    ws.records.on_new_user_groups = gated_write
    ws.records.skips_permission_writes = skips
    ws.world.add_user(new)
    await ws.sync()
    assert new not in {m.email for m in ws.records.user_groups["workspace-members"][1]}, "nothing written while unlicensed"

    licensed = True
    await ws.sync()
    assert new in {m.email for m in ws.records.user_groups["workspace-members"][1]}


async def test_a_members_only_drive_ignores_a_discoverable_share_and_a_domain_only_drive_keeps_it(ws: Workspace) -> None:
    ws.world.add_drive("sd-m", "Members", {ALICE: "organizer"}, MEMBERS_ONLY)
    ws.world.add_item("fm", "m.txt", parent="sd-m", perms=[discoverable("domain", domain="example.com")])
    ws.world.add_drive("sd-d", "Domain", {ALICE: "organizer"}, DOMAIN_ONLY)
    ws.world.add_item("fd", "d.txt", parent="sd-d", perms=[discoverable("domain", domain="example.com")])
    await ws.sync()
    assert "domain-members:example.com" not in {g[0] for g in ws.grants("fm")}
    assert "domain-members:example.com" in {g[0] for g in ws.grants("fd")}


async def test_a_domain_share_and_a_domain_link_share_grant_no_one(ws: Workspace) -> None:
    ws.records.active_users = [u for u in ws.records.active_users if u.email == ALICE]
    ws.world.folder("dir", "Partners", parent="root-alice", owner=ALICE, perms=[
        {"type": "domain", "role": "reader", "domain": "partner.com"},
    ])
    ws.world.add_item("f-domain", "pricing.txt", parent="root-alice", owner=ALICE, perms=[
        {"type": "domain", "role": "writer", "domain": "example.com"},
    ])
    ws.world.add_item("f-link", "roadmap.txt", parent="root-alice", owner=ALICE, perms=[
        {"type": "domain", "role": "reader", "domain": "example.com", "allowFileDiscovery": False},
    ])
    ws.world.add_item("f-later", "notes.txt", parent="root-alice", owner=ALICE)
    await ws.sync()
    ws.world.share("f-later", {"type": "domain", "role": "reader", "domain": "example.com"})
    await ws.sync()

    for external_id in ("dir", "f-domain", "f-link", "f-later"):
        assert ws.grants(external_id) == {(ALICE, "USER", "OWNER")}, (
            f"{external_id}: a share with a domain must not become a grant to the organization"
        )


async def test_a_file_shared_with_a_colleague_is_filed_under_their_shared_with_me(ws: Workspace) -> None:
    ws.world.add_item("shared", "plan.txt", parent="root-alice", owner=ALICE, perms=[reader(BOB)])

    await ws.sync()

    record = ws.records.records["shared"]
    assert (BOB, "USER", "READ") in ws.grants("shared")
    assert "0S:bob@example.com" in record.shared_with_me_record_group_ids
    assert ws.records.record_group_permissions["0S:bob@example.com"][0].email == BOB


async def test_shared_drives_become_record_groups_with_their_members(ws: Workspace) -> None:
    ws.world.add_group("eng@example.com", [BOB])
    ws.world.add_drive("sd-1", "Engineering", {ALICE: "organizer", "eng@example.com": "reader", BOB: "writer"})
    ws.world.add_item("sd-f1", "spec.txt", parent="sd-1")
    ws.world.add_item("sd-f2", "notes.txt", parent="sd-1")
    ws.world.add_item("sd-f3", "more.txt", parent="sd-1")

    await ws.sync()

    assert ws.records.record_groups["sd-1"].name == "Engineering"
    drive_grants = {(p.email or p.external_id, p.entity_type, p.type) for p in ws.records.record_group_permissions["sd-1"]}
    assert (ALICE, EntityType.USER, PermissionType.OWNER) in drive_grants
    assert ("eng@example.com", EntityType.GROUP, PermissionType.READ) in drive_grants
    assert {"spec.txt", "notes.txt", "more.txt"} <= ws.names()
    assert ws.records.records["sd-f1"].external_record_group_id == "sd-1"


async def test_a_deleted_shared_drive_takes_its_record_group_and_records_with_it(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Engineering", {ALICE: "organizer"})
    ws.world.add_item("sd-f1", "spec.txt", parent="sd-1")
    ws.world.add_item("sd-f2", "notes.txt", parent="sd-1")
    await ws.sync()
    assert {"spec.txt", "notes.txt"} <= ws.names()

    # Deleting a shared drive emits no change for its items; it just stops being listed.
    ws.world.drives.pop("sd-1")
    for file_id in ("sd-f1", "sd-f2"):
        ws.world.files.pop(file_id)
    await ws.sync()

    assert "sd-1" not in ws.records.record_groups
    assert not {"spec.txt", "notes.txt"} & ws.names()


async def test_an_empty_drive_listing_does_not_remove_drives_that_still_exist(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Engineering", {ALICE: "organizer"})
    ws.world.add_item("sd-f1", "spec.txt", parent="sd-1")
    await ws.sync()

    ws.http.route("GET", "/drive/v3/drives", lambda _req: {"kind": "drive#driveList", "drives": []})
    await ws.sync()

    assert "sd-1" not in ws.records.deleted_groups
    assert "spec.txt" in ws.names()


async def test_a_shared_drive_filtered_out_is_not_treated_as_deleted(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Engineering", {ALICE: "organizer"})
    ws.world.add_item("sd-f1", "spec.txt", parent="sd-1")
    await ws.sync()

    ws.filters(drive_ids={"operator": "not_in", "type": "list", "value": ["sd-1"]})
    await ws.sync()

    assert "sd-1" not in ws.records.deleted_groups, "a drive that still exists belongs to the filter cleanup"


async def test_a_filtered_out_shared_drive_deleted_later_is_still_removed(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Engineering", {ALICE: "organizer"})
    ws.world.add_item("sd-f1", "spec.txt", parent="sd-1")
    await ws.sync()
    ws.filters(drive_ids={"operator": "not_in", "type": "list", "value": ["sd-1"]})
    await ws.sync()

    ws.world.drives.pop("sd-1")
    ws.world.files.pop("sd-f1")
    await ws.sync()

    assert "sd-1" not in ws.records.record_groups


async def test_a_shared_drive_page_quota_error_is_retried(ws: Workspace, backoff_sleeps: list[float]) -> None:
    ws.world.add_drive("sd-1", "Engineering", {ALICE: "organizer"})
    for n in range(3):
        ws.world.add_item(f"sd-f{n}", f"f{n}.txt", parent="sd-1")
    ws.http.fail("GET", "/drive/v3/files", 403, "userRateLimitExceeded", times=1, when=lambda r: r.query.get("driveId") == "sd-1")

    await ws.sync()

    assert {"f0.txt", "f1.txt", "f2.txt"} <= ws.names()
    assert backoff_sleeps


def _held_by(ws: Workspace, holders: set[str], external_id: str) -> bool:
    record = ws.records.records.get(external_id)
    while record is not None:
        if holders & {p.email or p.external_id for p in ws.records.permissions.get(record.external_record_id, [])}:
            return True
        if not record.inherit_permissions:
            return False
        parent = ws.records.records.get(record.parent_external_record_id or "")
        if parent is None:
            members = ws.records.record_group_permissions.get(record.external_record_group_id or "", [])
            return bool(holders & {p.email or p.external_id for p in members})
        record = parent
    return False


def reaches(ws: Workspace, email: str, external_id: str) -> bool:
    """Whether a user grant on the item, or on what it inherits from (its parents up to the top, then the top's
    record group, as a shared drive's members), names the person."""
    return _held_by(ws, {email}, external_id)


def opens(ws: Workspace, email: str, external_id: str) -> bool:
    """``reaches``, also where the grant names a stored group that holds the person. A share with a link or a whole
    company is not counted."""
    groups = {g for g, (_, members) in ws.records.user_groups.items() if email in {m.email for m in members}}
    return _held_by(ws, {email, *groups}, external_id)


async def test_a_file_shared_out_of_a_drive_the_user_is_not_a_member_of_is_synced_for_them(ws: Workspace) -> None:
    ws.world.add_user("carol@example.com")
    ws.world.add_drive("sd-x", "Carol's team", {"carol@example.com": "organizer"})
    ws.world.folder("sd-x-dir", "Handbook", parent="sd-x", perms=[reader(BOB)])
    ws.world.add_item("sd-x-page", "chapter-1.txt", parent="sd-x-dir")
    ws.world.add_item("sd-x-private", "budget.txt", parent="sd-x")

    await ws.sync()

    assert {"Handbook", "chapter-1.txt"} <= ws.names()
    assert "budget.txt" not in ws.names()
    assert "0S:bob@example.com" in ws.records.records["sd-x-page"].shared_with_me_record_group_ids
    # Through the folder's grant, as in Drive: the page's own list names him only as inherited.
    assert reaches(ws, BOB, "sd-x-page")


async def test_the_shared_drive_filter_skips_excluded_drives(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Engineering", {ALICE: "organizer"})
    ws.world.add_drive("sd-2", "Finance", {ALICE: "organizer"})
    ws.world.add_item("e1", "eng.txt", parent="sd-1")
    ws.world.add_item("f1", "fin.txt", parent="sd-2")
    ws.filters(drive_ids={"operator": "not_in", "type": "list", "value": ["sd-2"]})

    await ws.sync()

    assert "eng.txt" in ws.names()
    assert "fin.txt" not in ws.names()
    assert "sd-2" not in ws.records.record_groups


async def test_a_failed_shared_drive_page_does_not_save_the_drive_checkpoint(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Engineering", {ALICE: "organizer"})
    for n in range(4):
        ws.world.add_item(f"sd-f{n}", f"f{n}.txt", parent="sd-1")
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: r.query.get("driveId") == "sd-1" and bool(r.query.get("pageToken")))

    await ws.sync()
    ws.http.clear_faults()
    await ws.sync()

    assert {f"f{n}.txt" for n in range(4)} <= ws.names()


async def test_a_run_with_a_gap_is_not_logged_as_completed(ws: Workspace, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    done = "Google Drive enterprise connector sync completed successfully"
    ws.world.add_drive("sd-1", "Engineering", {ALICE: "organizer"})
    ws.world.incomplete_search_when = lambda r: r.query.get("driveId") == "sd-1"
    await ws.sync()
    assert done not in caplog.messages
    ws.world.incomplete_search_when = None
    await ws.sync()
    assert done in caplog.messages


async def test_an_incomplete_shared_drive_listing_saves_no_drive_checkpoint(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Engineering", {ALICE: "organizer"})
    for n in range(4):
        ws.world.add_item(f"sd-f{n}", f"f{n}.txt", parent="sd-1")
    ws.world.incomplete_search_when = lambda r: r.query.get("driveId") == "sd-1"

    await ws.sync()

    assert {f"f{n}.txt" for n in range(4)} <= ws.names()
    assert not any(key.endswith("_sd-1") for key in ws.sync_points.sync_points)
    ws.world.incomplete_search_when = None
    await ws.sync()
    assert any(key.endswith("_sd-1") for key in ws.sync_points.sync_points)


async def test_an_incomplete_user_listing_saves_no_user_checkpoint(ws: Workspace) -> None:
    ws.world.add_item("a0", "alice-0.txt", parent="root-alice", owner=ALICE)
    ws.world.incomplete_search_when = lambda r: (
        r.identity == ALICE and not r.query.get("driveId") and "sharedWithMe" not in r.query.get("q", "")
    )

    await ws.sync()

    assert "alice-0.txt" in ws.names()
    assert ws.user_checkpoint(ALICE) is None
    ws.world.incomplete_search_when = None
    await ws.sync()
    assert ws.user_checkpoint(ALICE) is not None


async def test_an_incomplete_shared_with_me_listing_saves_no_user_checkpoint(ws: Workspace) -> None:
    ws.world.add_item("a0", "alice-0.txt", parent="root-alice", owner=ALICE)
    ws.world.incomplete_search_when = lambda r: (
        r.identity == ALICE and "sharedWithMe" in r.query.get("q", "")
    )

    await ws.sync()

    assert "alice-0.txt" in ws.names()
    assert ws.user_checkpoint(ALICE) is None


async def test_a_shared_drive_that_fails_part_way_through_a_full_resync_keeps_its_records(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Engineering", {ALICE: "organizer"})
    for n in range(4):
        ws.world.add_item(f"sd-f{n}", f"f{n}.txt", parent="sd-1")
    for n in range(6):
        ws.world.add_item(f"a{n}", f"alice-{n}.txt", parent="root-alice", owner=ALICE)
    await ws.sync()
    before = ws.names()
    ws.sync_points.sync_points.clear()
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: r.query.get("driveId") == "sd-1" and bool(r.query.get("pageToken")))

    await ws.sync()

    assert ws.names() == before


async def test_a_user_whose_sync_fails_on_a_full_resync_keeps_their_records(ws: Workspace) -> None:
    for n in range(2):
        ws.world.add_item(f"a{n}", f"alice-{n}.txt", parent="root-alice", owner=ALICE)
    for n in range(4):
        ws.world.add_item(f"b{n}", f"bob-{n}.txt", parent="root-bob", owner=BOB)
    await ws.sync()
    before = ws.names()
    ws.sync_points.sync_points.clear()
    ws.http.refused_subjects.add(ALICE)

    await ws.sync()

    assert ws.names() == before


async def test_a_failed_permission_read_keeps_the_stored_access(ws: Workspace) -> None:
    ws.world.add_item("shared", "plan.txt", parent="root-alice", owner=ALICE, perms=[reader(BOB)])
    await ws.sync()
    assert (BOB, "USER", "READ") in ws.grants("shared")

    ws.world.rename("shared", "plan-v2.txt")
    ws.http.fail("GET", "/drive/v3/files/shared/permissions", 500, "backendError")
    await ws.sync()

    assert (BOB, "USER", "READ") in ws.grants("shared")
    assert ws.incomplete, "a change whose permissions could not be read is not reported as synced"

    ws.http.clear_faults()
    await ws.sync()
    assert ws.records.records["shared"].record_name == "plan-v2.txt", "the change is read again"
    assert (BOB, "USER", "READ") in ws.grants("shared")


async def test_a_permission_list_that_fails_on_a_later_page_is_not_saved_as_complete(ws: Workspace) -> None:
    ws.world.perm_page_size = 2
    ws.world.add_item("shared", "plan.txt", parent="root-alice", owner=ALICE,
                      perms=[reader(BOB), reader("carol@example.com"), reader("dan@example.com")])
    await ws.sync()
    assert {"carol@example.com", "dan@example.com"} <= ws.records.perm_emails("shared")

    ws.world.rename("shared", "plan-v2.txt")
    ws.http.fail("GET", "/drive/v3/files/shared/permissions", 500, "backendError", when=lambda r: bool(r.query.get("pageToken")))
    await ws.sync()

    assert {"carol@example.com", "dan@example.com"} <= ws.records.perm_emails("shared")


async def test_a_reader_who_cannot_list_sharing_still_gets_access_without_wiping_others(ws: Workspace) -> None:
    ws.world.add_drive("sd-x", "Other team", {"carol@example.com": "organizer"})
    ws.world.add_item("sd-x-f", "handbook.txt", parent="sd-x", perms=[reader(BOB)])
    ws.world.files["sd-x-f"].perm_access = "forbidden"

    await ws.sync()

    assert (BOB, "USER", "READ") in ws.grants("sd-x-f")


# --- change tracking ----------------------------------------------------------


async def test_incremental_sync_applies_renames_moves_and_new_files_per_user(ws: Workspace) -> None:
    ws.world.folder("a-dir", "Projects", parent="root-alice", owner=ALICE)
    ws.world.add_item("a1", "draft.txt", parent="root-alice", owner=ALICE)
    ws.world.add_item("b1", "bob.txt", parent="root-bob", owner=BOB)
    await ws.sync()
    alice_cp, bob_cp = ws.user_checkpoint(ALICE), ws.user_checkpoint(BOB)

    ws.world.rename("a1", "final.txt")
    ws.world.move("a1", "a-dir")
    ws.world.add_item("a2", "new.txt", parent="a-dir", owner=ALICE)
    await ws.sync()

    assert ws.names() == {"Projects", "final.txt", "new.txt", "bob.txt"}
    assert ws.records.records["a1"].parent_external_record_id == "a-dir"
    assert int(ws.user_checkpoint(ALICE)) > int(alice_cp)
    assert int(ws.user_checkpoint(BOB)) >= int(bob_cp)


async def test_losing_access_to_a_file_removes_only_that_users_access(ws: Workspace) -> None:
    ws.world.add_item("shared", "plan.txt", parent="root-alice", owner=ALICE, perms=[reader(BOB)])
    await ws.sync()

    ws.world.unshare("shared", BOB)
    await ws.sync()

    assert "shared" in ws.records.records
    assert BOB not in ws.records.perm_emails("shared")
    assert ALICE in ws.records.perm_emails("shared")


CAROL = "carol@example.com"
DANA = "dana@example.com"
ENG = "eng@example.com"
GONE_OWNER = "gone@example.com"


def _folder_of_a_suspended_owner(ws: Workspace, *, doc_perms: Optional[list[dict[str, Any]]] = None) -> None:
    """A suspended person's folder shared with Carol (writer) and Bob (reader), with a doc inside that only inherits.
    Only an owner or writer may read an item's sharing, so once Carol loses the folder nobody synced can read the
    doc's list again."""
    ws.world.add_user(GONE_OWNER, suspended=True)
    ws.world.add_user(CAROL)
    ws.records.active_users.append(User(id="u-carol", email=CAROL, is_active=True))
    ws.world.folder("dir", "Team", parent=ws.world.users[GONE_OWNER].root_id, owner=GONE_OWNER, perms=[
        {"type": "user", "role": "writer", "emailAddress": CAROL}, reader(BOB),
    ])
    ws.world.add_item("doc", "plan.txt", parent="dir", owner=GONE_OWNER, perms=doc_perms)
    for file_id in ("dir", "doc"):
        ws.world.files[file_id].perm_access = "sharers"


async def stopped_sync(harness: Any, when: Callable[[ApiRequest], bool]) -> None:  # noqa: ANN401
    """A sync stopped at the first request ``when`` names, as the product stops one: its task is cancelled."""
    loop, run = asyncio.get_running_loop(), asyncio.ensure_future(harness.sync())

    def stop(request: ApiRequest) -> bool:
        if when(request):
            loop.call_soon_threadsafe(run.cancel)
        return False

    harness.http.fail("GET", "/drive/v3/.*", 500, "backendError", when=stop)
    with pytest.raises(asyncio.CancelledError):
        await run
    harness.connector = None      # as after a restart: only what was saved counts
    harness.http.clear_faults()


@pytest.mark.parametrize("meanwhile", ["nothing", "the folder is renamed"])
@pytest.mark.parametrize("run", ["stopped", "finished"])
async def test_an_item_below_a_folder_shared_with_fewer_people_follows_it_though_it_could_not_be_read(
    ws: Workspace, run: str, meanwhile: str,
) -> None:
    """The folder's change is all Drive reports, so the item is owed a reading of its own."""
    guest = "guest@partner.example"
    ws.world.folder("dir", "Team", parent=ws.world.users[ALICE].root_id, owner=ALICE, perms=[reader(guest)])
    for name in ("doc", "last"):
        ws.world.add_item(name, f"{name}.txt", parent="dir", owner=ALICE)
    await ws.sync()
    assert guest in ws.records.perm_emails("doc")
    ws.world.unshare("dir", guest)
    ws.http.fail("GET", "/drive/v3/files/doc(/permissions)?", 503, "backendError")
    if run == "stopped":
        await stopped_sync(ws, lambda r: "/files/last" in r.path)
    else:
        await ws.sync()
        ws.http.clear_faults()
    assert guest not in ws.records.perm_emails("dir") and guest in ws.records.perm_emails("doc")
    if meanwhile != "nothing":
        ws.world.rename("dir", "Renamed")
    await ws.sync()
    assert guest not in ws.records.perm_emails("doc")


@pytest.mark.parametrize("failure", [(403, "insufficientFilePermissions"), (429, "rateLimitExceeded"), (500, "backendError")])
@pytest.mark.parametrize("failing_runs", [2, 7])
async def test_a_folder_whose_contents_cannot_be_listed_keeps_no_other_change_waiting(
    ws: Workspace, failing_runs: int, failure: tuple[int, str],
) -> None:
    """It is owed another listing on every run until one works, also once the feed has moved on. What we hold below it
    is read by id on the next run."""
    guest, new, root = "guest@partner.example", "new@partner.example", ws.world.users[ALICE].root_id
    ws.world.folder("dir", "Team", parent=root, owner=ALICE, perms=[reader(guest)])
    ws.world.add_item("doc", "plan.txt", parent="dir", owner=ALICE)
    ws.world.add_item("elsewhere", "notes.txt", parent=root, owner=ALICE, perms=[reader(guest)])
    await ws.sync()
    checkpoint = ws.user_checkpoint(ALICE)

    def of_the_folder(request: ApiRequest) -> bool:
        return "'dir' in parents" in str(request.query.get("q"))

    ws.http.fail("GET", "/drive/v3/files", *failure, when=of_the_folder)
    ws.world.unshare("dir", guest)
    ws.world.share("dir", reader(new))
    now = {ALICE, new}
    for run in range(failing_runs):
        if run == 1:
            ws.world.unshare("elsewhere", guest)
        before = len([r for r in ws.http.requests if of_the_folder(r)])
        await ws.sync()
        assert len([r for r in ws.http.requests if of_the_folder(r)]) > before, "asked on every run"
        assert ws.records.perm_emails("doc") == ({ALICE, guest} if run == 0 else now)
        assert (guest in ws.records.perm_emails("elsewhere")) == (run == 0)
        assert run < 4 or ws.user_checkpoint(ALICE) != checkpoint, "the feed is held for five runs at most"
    ws.http.clear_faults()
    await ws.sync()

    assert ws.records.perm_emails("doc") == now
    before = len([r for r in ws.http.requests if of_the_folder(r)])
    await ws.sync()
    assert len([r for r in ws.http.requests if of_the_folder(r)]) == before, "listed: no longer owed"


async def test_a_folder_that_changes_after_its_owed_listing_is_listed_again(ws: Workspace) -> None:
    guest = "guest@partner.example"
    ws.world.folder("dir", "Team", parent=ws.world.users[ALICE].root_id, owner=ALICE, perms=[reader(guest)])
    ws.world.add_item("doc", "plan.txt", parent="dir", owner=ALICE)
    await ws.sync()
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: "'dir' in parents" in str(r.query.get("q")))
    ws.world.share("dir", reader("new@partner.example"))
    await ws.sync()
    ws.http.clear_faults()
    unshared: list[bool] = []

    def once_the_owed_items_were_read(request: ApiRequest) -> bool:
        if request.identity == ALICE and not unshared:
            assert [r for r in ws.http.requests[start:] if "'dir' in parents" in str(r.query.get("q"))], "listed before"
            unshared.append(True)
            ws.world.unshare("dir", guest)
        return False

    start = len(ws.http.requests)
    ws.http.fail("GET", "/drive/v3/changes", 500, "backendError", when=once_the_owed_items_were_read)
    await ws.sync()
    await ws.sync()

    assert unshared
    assert guest not in ws.records.perm_emails("dir") | ws.records.perm_emails("doc")


async def test_a_folder_trashed_after_its_owed_listing_takes_its_items_along(ws: Workspace) -> None:
    ws.world.folder("dir", "Team", parent=ws.world.users[ALICE].root_id, owner=ALICE)
    ws.world.add_item("doc", "plan.txt", parent="dir", owner=ALICE)
    await ws.sync()
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: "'dir' in parents" in str(r.query.get("q")))
    ws.world.share("dir", reader("new@partner.example"))
    await ws.sync()
    ws.http.clear_faults()
    ws.world.add_item("late", "late.txt", parent="dir", owner=ALICE)
    trashed: list[bool] = []

    def once_the_owed_items_were_read(request: ApiRequest) -> bool:
        if request.identity == ALICE and not trashed:
            trashed.append(True)
            ws.world.trash("dir")
        return False

    ws.http.fail("GET", "/drive/v3/changes", 500, "backendError", when=once_the_owed_items_were_read)
    await ws.sync()

    assert trashed
    assert not {"dir", "doc", "late"} & set(ws.records.records)


async def test_a_folder_not_stored_yet_that_cannot_be_listed_is_read_again_with_the_change(ws: Workspace) -> None:
    """Neither its listing nor its own reading works, and nothing holds it yet; what is stored below it follows later."""
    guest = "guest@partner.example"
    ws.world.folder("dir", "Team", parent=ws.world.users[ALICE].root_id, owner=ALICE, perms=[reader(guest)])
    ws.world.folder("in", "Inside", parent="dir", owner=ALICE)
    ws.world.add_item("doc", "plan.txt", parent="in", owner=ALICE)
    await ws.sync()
    del ws.records.records["in"]
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: "'in' in parents" in str(r.query.get("q")))
    ws.http.fail("GET", "/drive/v3/files/in(/permissions)?", 500, "backendError")
    ws.world.unshare("dir", guest)
    with contextlib.suppress(Exception):
        await ws.sync()
    assert "in" not in ws.records.records and guest in ws.records.perm_emails("doc")

    ws.http.clear_faults()
    await ws.sync()
    assert "in" in ws.records.records
    assert guest not in ws.records.perm_emails("doc")


@pytest.mark.parametrize("failure", [(403, "insufficientFilePermissions"), (500, "backendError")])
async def test_below_a_subfolder_that_can_never_be_listed_what_we_hold_follows_the_sharing(
    ws: Workspace, failure: tuple[int, str],
) -> None:
    from app.connectors.core.base.sync_point.checkpoint_hold import MAX_HELD_RUNS

    guest = "guest@partner.example"
    ws.world.folder("dir", "Team", parent=ws.world.users[ALICE].root_id, owner=ALICE, perms=[reader(guest)])
    ws.world.add_item("beside", "beside.txt", parent="dir", owner=ALICE)
    ws.world.add_item("elsewhere", "notes.txt", parent=ws.world.users[ALICE].root_id, owner=ALICE, perms=[reader(guest)])
    for sub in ("shut", "open", "wide"):
        ws.world.folder(sub, sub, parent="dir", owner=ALICE)
        ws.world.add_item(f"{sub}-top", f"{sub}-top.txt", parent=sub, owner=ALICE)
        ws.world.folder(f"{sub}-in", f"{sub} inside", parent=sub, owner=ALICE)
        ws.world.add_item(f"{sub}-doc", f"{sub}.txt", parent=f"{sub}-in", owner=ALICE)
    await ws.sync()

    def held_by_the_guest() -> set[str]:
        return {i for i in ws.records.records if guest in ws.records.perm_emails(i)}

    ws.http.fail("GET", "/drive/v3/files", *failure, when=lambda r: "'shut' in parents" in str(r.query.get("q")))
    ws.world.unshare("dir", guest)
    ws.world.unshare("elsewhere", guest)
    await ws.sync()
    assert ws.incomplete
    assert not held_by_the_guest() & {"dir", "beside", "shut", "elsewhere"}, "read on the same run"
    await ws.sync()
    assert ws.incomplete and not held_by_the_guest(), "by id, and by the listing of a folder that can be listed"

    for _ in range(MAX_HELD_RUNS):      # a held feed tells of the folder again, which is then listed again
        await ws.sync()
    before = len(ws.http.requests)
    await ws.sync()
    asked = [str(r.query.get("q")) for r in ws.http.requests[before:] if "in parents" in str(r.query.get("q"))]
    assert ws.incomplete
    assert asked and all("'shut' in parents" in q and "open" not in q and "wide" not in q for q in asked)
    assert not [r for r in ws.http.requests[before:] if r.path.endswith(("/files/shut-top", "/files/shut-in"))], "once"

    ws.http.clear_faults()
    ws.world.share("dir", reader(BOB))
    await ws.sync()
    assert not ws.incomplete and {BOB} <= ws.records.perm_emails("shut-top") & ws.records.perm_emails("shut-doc")


@pytest.mark.parametrize("inner", ["not listed either", "not read by id either"])
async def test_below_two_folders_drive_does_not_answer_for_what_we_hold_follows_the_sharing(ws: Workspace, inner: str) -> None:
    guest = "guest@partner.example"
    ws.world.folder("dir", "Team", parent=ws.world.users[ALICE].root_id, owner=ALICE, perms=[reader(guest)])
    ws.world.folder("shut", "Shut", parent="dir", owner=ALICE)
    ws.world.folder("inner", "Inner", parent="shut", owner=ALICE)
    ws.world.add_item("doc", "plan.txt", parent="inner", owner=ALICE)
    await ws.sync()
    refused = (403, "insufficientFilePermissions")
    ws.http.fail("GET", "/drive/v3/files", *refused, when=lambda r: "'shut' in parents" in str(r.query.get("q")))
    if inner == "not listed either":
        ws.http.fail("GET", "/drive/v3/files", *refused, when=lambda r: "'inner' in parents" in str(r.query.get("q")))
    else:
        ws.http.fail("GET", "/drive/v3/files/inner", *refused)
    ws.world.unshare("dir", guest)

    def asked_by_id(since: int) -> set[str]:
        return {i for i in ("inner", "doc") for r in ws.http.requests[since:] if r.path.endswith(f"/files/{i}")}

    before = len(ws.http.requests)
    await ws.sync()
    assert guest not in ws.records.perm_emails("shut") and guest in ws.records.perm_emails("doc")
    assert {"shut", "inner", "doc"} <= set(await _waiting_in_the_feed(ws, ALICE)) and not asked_by_id(before)
    before = len(ws.http.requests)
    await ws.sync()
    assert asked_by_id(before) == {"inner", "doc"}, "what we hold there is read by id, at the start of the next run"

    assert ws.incomplete
    assert guest not in ws.records.perm_emails("doc") | ws.records.perm_emails("shut")


async def _waiting_in_the_feed(ws: Workspace, email: str) -> list[str]:
    connector, user_id = await ws.connector_(), ws.world.users[email].user_id
    points = [v for k, v in ws.sync_points.sync_points.items() if k.endswith(f"/users/{user_id}")]
    return [*(i for v in points for i in v.get("feed_failed_items") or []),
            *await connector._read_id_queue(connector._feed_queue_key(SimpleNamespace(source_user_id=user_id)))]


@pytest.mark.parametrize("failing_runs", [1, 7])
async def test_one_listing_brings_the_sharing_of_all_below_however_many_wait(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch, failing_runs: int,
) -> None:
    from app.connectors.sources.google.drive.team import connector

    monkeypatch.setattr(connector, "MAX_FAILED_ITEMS", 4)
    guest = "guest@partner.example"
    items = [f"i{n:02}" for n in range(60)]
    ws.world.folder("the-dir", "Team", parent=ws.world.users[ALICE].root_id, owner=ALICE, perms=[reader(guest)])
    for item in items:
        ws.world.add_item(item, f"{item}.txt", parent="the-dir", owner=ALICE)
    await ws.sync()
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: "'the-dir' in parents" in str(r.query.get("q")))
    ws.world.unshare("the-dir", guest)
    for _ in range(failing_runs):
        await ws.sync()
        assert (await _waiting_in_the_feed(ws, ALICE))[0] == "the-dir"
    assert guest in ws.records.perm_emails(items[-1])

    ws.http.clear_faults()
    await ws.sync()
    assert not ws.incomplete and not [i for i in items if guest in ws.records.perm_emails(i)]
    for _ in items[::4]:
        await ws.sync()
    assert not await _waiting_in_the_feed(ws, ALICE)


async def test_folders_owed_below_an_owed_folder_are_listed_once_with_it(ws: Workspace) -> None:
    guest, parent, chain = "guest@partner.example", ws.world.users[ALICE].root_id, ["a", "b", "c", "d"]
    for folder in chain:
        ws.world.folder(folder, folder, parent=parent, owner=ALICE, perms=[reader(guest)] if folder == "a" else [])
        ws.world.add_item(f"{folder}-doc", f"{folder}.txt", parent=folder, owner=ALICE)
        parent = folder
    await ws.sync()
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: "'a' in parents" in str(r.query.get("q")))
    ws.world.unshare("a", guest)
    for _ in range(6):      # the feed has moved on: only what is owed is listed
        await ws.sync()
    ws.http.clear_faults()
    before = len(ws.http.requests)
    await ws.sync()

    asked = [str(r.query.get("q")) for r in ws.http.requests[before:] if "in parents" in str(r.query.get("q"))]
    assert [sum(f"'{folder}' in parents" in q for q in asked) for folder in chain] == [1, 1, 1, 1]
    read = [r.path.rsplit("/", 1)[-1] for r in ws.http.requests[before:] if "/files/" in r.path and r.path[-1] != "s"]
    assert not {i for i in read if i.endswith("-doc") and read.count(i) > 1}
    assert not ws.incomplete and not [i for i in ws.records.records if guest in ws.records.perm_emails(i)]


async def test_once_the_feed_has_moved_on_what_is_below_still_follows_the_sharing(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The listing never works, and more items wait than one run reads by id: each gets its turn."""
    from app.connectors.sources.google.drive.team import connector

    monkeypatch.setattr(connector, "MAX_FAILED_ITEMS", 4)
    items = [f"i{n:02}" for n in range(18)]
    ws.world.folder("dir", "Team", parent=ws.world.users[ALICE].root_id, owner=ALICE, perms=[reader(BOB)])
    for item in items:
        ws.world.add_item(item, f"{item}.txt", parent="dir", owner=ALICE)
    await ws.sync()
    checkpoint = ws.user_checkpoint(ALICE)
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: "'dir' in parents" in str(r.query.get("q")))
    ws.world.share("dir", reader("new@partner.example"))
    for _ in range(12):
        await ws.sync()
        assert ws.incomplete
    assert ws.user_checkpoint(ALICE) != checkpoint
    assert all("new@partner.example" in ws.records.perm_emails(i) for i in items)

    ws.world.unshare("dir", BOB)
    for _ in range(12):
        await ws.sync()
        assert ws.incomplete and "dir" in await _waiting_in_the_feed(ws, ALICE)
    assert not [i for i in ("dir", *items) if BOB in ws.records.perm_emails(i)]


async def test_a_sync_that_stops_before_what_is_owed_is_saved_loses_none_of_it(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    guest = "guest@partner.example"
    ws.world.folder("dir", "Team", parent=ws.world.users[ALICE].root_id, owner=ALICE, perms=[reader(guest)])
    ws.world.add_item("doc", "plan.txt", parent="dir", owner=ALICE)
    await ws.sync()
    checkpoint = ws.user_checkpoint(ALICE)
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: "'dir' in parents" in str(r.query.get("q")))
    ws.world.unshare("dir", guest)
    saved = ws.sync_points.update_sync_point

    async def stopped(key: str, data: dict[str, Any]) -> None:
        if guest not in ws.records.perm_emails("dir"):
            raise ConnectionError("the process has ended")
        await saved(key, data)

    monkeypatch.setattr(ws.sync_points, "update_sync_point", stopped)
    with contextlib.suppress(Exception):
        await ws.sync()
    monkeypatch.setattr(ws.sync_points, "update_sync_point", saved)
    assert guest not in ws.records.perm_emails("dir") and guest in ws.records.perm_emails("doc")
    assert ws.user_checkpoint(ALICE) == checkpoint and not await _waiting_in_the_feed(ws, ALICE)

    await ws.sync()
    await ws.sync()
    assert guest not in ws.records.perm_emails("doc")


@pytest.mark.parametrize("then", ["trash", "delete"])
@pytest.mark.parametrize("answers", [True, False])
async def test_an_owed_folder_that_is_gone_by_the_next_run_goes_with_what_is_below_it(
    ws: Workspace, then: str, answers: bool,
) -> None:
    ws.world.folder("dir", "Team", parent=ws.world.users[ALICE].root_id, owner=ALICE)
    ws.world.folder("sub", "Sub", parent="dir", owner=ALICE)
    ws.world.add_item("doc", "plan.txt", parent="sub", owner=ALICE)
    await ws.sync()
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: "'dir' in parents" in str(r.query.get("q")))
    ws.world.share("dir", reader(BOB))
    await ws.sync()
    getattr(ws.world, then)("dir")
    for below in ("sub", "doc") if then == "delete" else ():      # files.delete takes the owner's items below along
        ws.world.files[below].deleted = True
    if answers:
        ws.http.clear_faults()
    await ws.sync()

    assert not {"dir", "sub", "doc"} & set(ws.records.records)
    await ws.sync()
    assert not ws.incomplete and not await _waiting_in_the_feed(ws, ALICE)


async def test_what_somebody_else_owns_below_a_deleted_owed_folder_stays_with_them_alone(ws: Workspace) -> None:
    """files.delete on a folder takes only what its owner owns; the rest is then in its own owner's My Drive."""
    guest = "guest@partner.example"
    ws.world.folder("dir", "Team", parent=ws.world.users[ALICE].root_id, owner=ALICE, perms=[reader(BOB), reader(guest)])
    ws.world.add_item("theirs", "bob.txt", parent="dir", owner=BOB)
    await ws.sync()
    assert {BOB, guest} <= ws.records.perm_emails("theirs")
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: "'dir' in parents" in str(r.query.get("q")))
    ws.world.share("dir", reader("new@partner.example"))
    await ws.sync()
    assert "theirs" in await _waiting_in_the_feed(ws, BOB)
    ws.world.delete("dir")
    ws.world.files["theirs"].meta["parents"] = [ws.world.users[BOB].root_id]
    await ws.sync()

    assert "dir" not in ws.records.records and ws.records.perm_emails("theirs") == {BOB}


@pytest.mark.parametrize("failure", [(403, "insufficientFilePermissions"), (500, "backendError")])
@pytest.mark.parametrize("moved", ["the folder itself", "the folder above it", "one above it, both changed"])
async def test_a_moved_folder_that_cannot_be_listed_is_not_stored_in_its_new_place_yet(
    ws: Workspace, moved: str, failure: tuple[int, str],
) -> None:
    root = ws.world.users[ALICE].root_id
    ws.world.folder("else", "Else", parent=root, owner=ALICE)
    ws.world.folder("dir", "Team", parent=root, owner=ALICE, perms=[reader(BOB)])
    ws.world.folder("outer", "Outer", parent="dir", owner=ALICE)
    ws.world.folder("shut", "Shut", parent="outer", owner=ALICE)
    ws.world.add_item("doc", "plan.txt", parent="shut", owner=ALICE)
    await ws.sync()
    assert BOB in ws.records.perm_emails("doc")
    ws.http.fail("GET", "/drive/v3/files", *failure, when=lambda r: "'shut' in parents" in str(r.query.get("q")))
    ws.world.unshare("dir", BOB)
    ws.world.move("shut" if moved == "the folder itself" else "outer", "else")
    if moved == "one above it, both changed":
        ws.world.share("shut", reader("new@partner.example"))
    with contextlib.suppress(Exception):
        await ws.sync()
    assert BOB not in ws.records.perm_emails("doc"), "his own changes name the folder alone, and find what is below it"

    ws.http.clear_faults()
    await ws.sync()
    place = ws.records.records["shut" if moved == "the folder itself" else "outer"].parent_external_record_id
    assert place == "else" and BOB not in ws.records.perm_emails("doc")


@pytest.mark.parametrize("by_id", ["answers", "is refused", "fails"])
@pytest.mark.parametrize("room", [500, 2])
@pytest.mark.parametrize("earlier_runs", [1, 7])
async def test_an_owed_folder_that_moves_before_it_is_listed_is_not_stored_in_its_new_place_yet(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch, by_id: str, room: int, earlier_runs: int,
) -> None:
    from app.connectors.sources.google.drive.team import connector

    monkeypatch.setattr(connector, "MAX_FAILED_ITEMS", room)
    root, items = ws.world.users[ALICE].root_id, [f"i{n}" for n in range(8)]
    ws.world.folder("else", "Else", parent=root, owner=ALICE)
    ws.world.folder("dir", "Team", parent=root, owner=ALICE, perms=[reader(BOB)])
    ws.world.folder("shut", "Shut", parent="dir", owner=ALICE)
    for item in items:
        ws.world.add_item(item, f"{item}.txt", parent="shut", owner=ALICE)
    await ws.sync()
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: "'shut' in parents" in str(r.query.get("q")))
    if by_id != "answers":
        refused = (403, "insufficientFilePermissions") if by_id == "is refused" else (500, "backendError")
        ws.http.fail("GET", "/drive/v3/files/i[0-9]", *refused, when=lambda r: r.identity == ALICE)
    ws.world.share("shut", reader("new@partner.example"))
    for _ in range(earlier_runs):
        await ws.sync()
    assert "shut" in await _waiting_in_the_feed(ws, ALICE)

    ws.world.unshare("dir", BOB)
    ws.world.move("shut", "else")
    with contextlib.suppress(Exception):
        await ws.sync()
    assert not [i for i in items if BOB in ws.records.perm_emails(i)]
    assert "shut" in await _waiting_in_the_feed(ws, ALICE), "nothing that waits is lost"

    ws.http.clear_faults()
    await ws.sync()
    assert ws.records.records["shut"].parent_external_record_id == "else"
    assert all(ws.records.perm_emails(i) == {ALICE, "new@partner.example"} for i in items)


@pytest.mark.parametrize("dir_owed", [True, False])
async def test_a_folder_found_in_a_listing_that_fails_is_not_stored_in_its_new_place_yet(
    ws: Workspace, dir_owed: bool,
) -> None:
    root = ws.world.users[ALICE].root_id
    ws.world.folder("dir", "Team", parent=root, owner=ALICE)
    ws.world.folder("from", "From", parent=root, owner=ALICE, perms=[reader(BOB)])
    ws.world.folder("shut", "Shut", parent="from", owner=ALICE)
    ws.world.add_item("doc", "plan.txt", parent="shut", owner=ALICE)
    await ws.sync()
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: "'dir' in parents" in str(r.query.get("q")))
    ws.world.share("dir", reader("new@partner.example"))
    if dir_owed:
        await ws.sync()
        assert "dir" in await _waiting_in_the_feed(ws, ALICE)
    ws.http.clear_faults()
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: "'shut' in parents" in str(r.query.get("q")))
    ws.world.change_page_size = 1      # its own change comes on a later page
    ws.world.unshare("from", BOB)
    ws.world.move("shut", "dir")
    with contextlib.suppress(Exception):
        await ws.sync()
    assert BOB not in ws.records.perm_emails("doc")

    ws.http.clear_faults()
    await ws.sync()
    assert ws.records.records["shut"].parent_external_record_id == "dir"
    assert ws.records.perm_emails("doc") == {ALICE, "new@partner.example"}


def _changes_of_his_own(ws: Workspace, email: str) -> None:
    """Pages of other changes, so that what he lost is read once the other feeds have been."""
    for n in range(12):
        ws.world.add_item(f"own-{email}-{n}", f"own {n}.txt", parent=ws.world.users[email].root_id, owner=email)


def _below(folder: str) -> Callable[[ApiRequest], bool]:
    return lambda r: f"'{folder}' in parents" in str(r.query.get("q"))


@pytest.mark.parametrize("gone", ["trash", "delete"])
@pytest.mark.parametrize("failing_runs", [1, 2, 6])
async def test_what_left_a_folder_before_it_was_deleted_is_kept_though_it_could_not_be_listed(
    ws: Workspace, gone: str, failing_runs: int,
) -> None:
    """The page names the folder that moved out first, then the one it left, which takes its stored items along."""
    root = ws.world.users[ALICE].root_id
    ws.world.folder("old", "Old", parent=root, owner=ALICE)
    ws.world.folder("new", "New", parent=root, owner=ALICE)
    ws.world.folder("moving", "Moving", parent="old", owner=ALICE)
    ws.world.folder("inner", "Inner", parent="moving", owner=ALICE)
    ws.world.add_item("doc", "plan.txt", parent="moving", owner=ALICE)
    ws.world.add_item("deep", "deep.txt", parent="inner", owner=ALICE)
    ws.world.change_page_size = 1000
    await ws.sync()
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=_below("moving"))
    ws.world.move("moving", "new")
    getattr(ws.world, gone)("old")
    for _ in range(failing_runs):
        with contextlib.suppress(Exception):
            await ws.sync()
    ws.http.clear_faults()
    await ws.sync()
    await ws.sync()

    assert {"moving", "inner", "doc", "deep"} <= set(ws.records.records)
    assert "old" not in ws.records.records


@pytest.mark.parametrize("by_id", ["answers", "refused"])
@pytest.mark.parametrize("told", ["the target is owed from an earlier run", "on a later page than the target"])
async def test_a_folder_a_listing_shows_in_a_new_place_is_not_stored_there_before_it_was_listed(
    ws: Workspace, told: str, by_id: str,
) -> None:
    """Until then the removed change of a person who lost the old place must find what is below it there."""
    root = ws.world.users[ALICE].root_id
    ws.world.folder("old", "Old", parent=root, owner=ALICE, perms=[reader(BOB)])
    ws.world.folder("new", "New", parent=root, owner=ALICE)
    ws.world.folder("moving", "Moving", parent="old", owner=ALICE)
    ws.world.add_item("doc", "plan.txt", parent="moving", owner=ALICE)
    for n in range(4):
        ws.world.add_item(f"z{n}", f"z{n}.txt", parent=root, owner=ALICE)
    await ws.sync()
    assert opens(ws, BOB, "doc")
    if told.startswith("the target"):
        ws.world.change_page_size = 1000
        ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=_below("new"))
        ws.world.share("new", reader("new@partner.example"))
        await ws.sync()
        ws.http.clear_faults()
    else:
        ws.world.change_page_size = 2
        ws.world.share("new", reader("new@partner.example"))
        for n in range(4):
            ws.world.edit(f"z{n}", b"new")
    ws.http.fail("GET", "/drive/v3/files", 403, "insufficientFilePermissions", when=_below("moving"))
    if by_id == "refused":
        ws.http.fail("GET", "/drive/v3/files/doc", 403, "insufficientFilePermissions")
    ws.world.unshare("old", BOB)      # first, so his changes name this folder alone
    ws.world.move("moving", "new")
    for _ in range(7):
        with contextlib.suppress(Exception):
            await ws.sync()
        assert not opens(ws, BOB, "doc")
    ws.http.clear_faults()
    await ws.sync()
    assert ws.records.records["moving"].parent_external_record_id == "new"
    assert not opens(ws, BOB, "doc")


async def test_a_moved_folder_listed_without_one_that_the_page_names_itself_is_not_stored_yet(ws: Workspace) -> None:
    """The listing that finds ``moved`` skips ``shut``, whose own change is on the page; that of ``moved`` comes later."""
    root, new = ws.world.users[ALICE].root_id, reader("new@partner.example")
    ws.world.folder("dir", "Team", parent=root, owner=ALICE)
    ws.world.folder("from", "From", parent=root, owner=ALICE, perms=[reader(BOB)])
    ws.world.folder("moved", "Moved", parent="from", owner=ALICE)
    ws.world.folder("shut", "Shut", parent="moved", owner=ALICE)
    ws.world.add_item("doc", "plan.txt", parent="shut", owner=ALICE)
    await ws.sync()
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: "'shut' in parents" in str(r.query.get("q")))
    ws.world.change_page_size = 2
    ws.world.share("shut", new)
    ws.world.share("dir", new)
    _changes_of_his_own(ws, BOB)
    ws.world.unshare("from", BOB)      # first, so his changes name this folder alone
    ws.world.move("moved", "dir")
    with contextlib.suppress(Exception):
        await ws.sync()
    assert BOB not in ws.records.perm_emails("doc")

    ws.http.clear_faults()
    await ws.sync()
    assert ws.records.records["moved"].parent_external_record_id == "dir"
    assert ws.records.perm_emails("doc") == {ALICE, "new@partner.example"}


@pytest.mark.parametrize("by_id", ["answers", "is refused"])
@pytest.mark.parametrize("told", ["on a later page", "a run later", "seven runs later"])
async def test_a_folder_renamed_and_moved_is_not_stored_in_its_new_place_before_all_below_it_was_listed(
    ws: Workspace, told: str, by_id: str,
) -> None:
    root = ws.world.users[ALICE].root_id
    ws.world.folder("new", "New", parent=root, owner=ALICE)
    ws.world.folder("old", "Old", parent=root, owner=ALICE, perms=[reader(BOB)])
    ws.world.folder("moved", "Moved", parent="old", owner=ALICE)
    ws.world.folder("shut", "Shut", parent="moved", owner=ALICE)
    ws.world.add_item("doc", "plan.txt", parent="shut", owner=ALICE)
    await ws.sync()
    assert opens(ws, BOB, "doc")
    ws.world.change_page_size = 1
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=_below("shut"))
    if by_id == "is refused":
        ws.http.fail("GET", "/drive/v3/files/(shut|doc)", 403, "insufficientFilePermissions", when=lambda r: r.identity == ALICE)
    ws.world.share("shut", reader("new@partner.example"))
    for _ in range({"on a later page": 0, "a run later": 1, "seven runs later": 7}[told]):
        await ws.sync()
    _changes_of_his_own(ws, BOB)
    ws.world.unshare("old", BOB)      # his changes name this folder alone, and find what is below it
    ws.world.rename("moved", "Another name")
    ws.world.move("moved", "new")
    for _ in range(2):
        with contextlib.suppress(Exception):
            await ws.sync()
        assert not opens(ws, BOB, "doc")

    ws.http.clear_faults()
    await ws.sync()
    await ws.sync()
    moved = ws.records.records["moved"]
    assert (moved.record_name, moved.parent_external_record_id) == ("Another name", "new")
    assert ws.records.perm_emails("doc") == {ALICE, "new@partner.example"} and not ws.incomplete


async def test_a_folder_that_moves_again_while_the_feed_is_read_is_listed_again(ws: Workspace) -> None:
    root = ws.world.users[ALICE].root_id
    for place in ("first", "second", "third"):
        ws.world.folder(place, place, parent=root, owner=ALICE, perms=[reader(BOB)] if place == "second" else [])
    ws.world.folder("moved", "Moved", parent="first", owner=ALICE)
    ws.world.folder("shut", "Shut", parent="moved", owner=ALICE)
    ws.world.add_item("doc", "plan.txt", parent="shut", owner=ALICE)
    ws.world.add_item("other", "other.txt", parent=root, owner=ALICE)
    await ws.sync()
    ws.world.change_page_size = 1
    _changes_of_his_own(ws, BOB)
    ws.world.move("moved", "second")
    ws.world.edit("other", b"new")
    pages: list[str] = []

    def moves_again(request: ApiRequest) -> bool:
        if request.identity == ALICE:
            pages.append(str(request.query.get("pageToken")))
            if len(pages) == 2:
                ws.world.unshare("second", BOB)
                ws.world.move("moved", "third")
                ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=_below("shut"))
        return False

    ws.http.fail("GET", "/drive/v3/changes", 500, "backendError", when=moves_again)
    with contextlib.suppress(Exception):
        await ws.sync()
    assert len(pages) >= 2 and not opens(ws, BOB, "doc")

    ws.http.clear_faults()
    await ws.sync()
    await ws.sync()
    assert ws.records.records["moved"].parent_external_record_id == "third"
    assert ws.records.perm_emails("doc") == {ALICE}


async def _moves_out_beside_a_folder_that_cannot_be_listed(ws: Workspace, told: str, moves: str, unread: tuple[int, str]) -> None:
    """``old`` is taken from Bob and ``moves`` leaves it, while the sharing of ``doc`` cannot be read."""
    root, new = ws.world.users[ALICE].root_id, reader("new@partner.example")
    ws.world.folder("new", "New", parent=root, owner=ALICE)
    for shut in ("shut", "shut2"):
        ws.world.folder(shut, shut, parent=root, owner=ALICE)
    ws.world.folder("old", "Old", parent=root, owner=ALICE, perms=[reader(BOB)])
    ws.world.folder("moved", "Moved", parent="old", owner=ALICE)
    ws.world.add_item("doc", "plan.txt", parent="moved", owner=ALICE)
    if told == "through a shortcut":
        ws.world.add_shortcut("link", "Link", target_id=moves, parent=root, owner=ALICE)
    ws.world.change_page_size = 1000
    await ws.sync()
    assert opens(ws, BOB, "doc")
    for shut in ("shut", "shut2"):
        ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=_below(shut))
        ws.world.share(shut, new)
    if told == "in the retry":
        ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=_below("moved"), times=1)
        ws.world.share("moved", new)
    if told in ("a run later", "in the retry"):
        await ws.sync()
        assert "shut" in await _waiting_in_the_feed(ws, ALICE)
    elif told != "on the same page":
        ws.world.change_page_size = 1
    ws.http.fail("GET", "/drive/v3/files/doc/permissions", *unread)
    _changes_of_his_own(ws, BOB)
    ws.world.unshare("old", BOB)
    if told == "through a shortcut":
        ws.world.rename("link", "Another name")
    elif told == "found in a listing":
        ws.world.share("new", new)
    ws.world.move(moves, "new")
    for _ in range(3):
        with contextlib.suppress(Exception):
            await ws.sync()
        assert not opens(ws, BOB, "doc")
        assert ws.records.records[moves].parent_external_record_id != "new"

    ws.http.clear_faults()
    await ws.sync()
    await ws.sync()
    assert ws.records.records[moves].parent_external_record_id == "new" and not opens(ws, BOB, "doc") and not ws.incomplete


@pytest.mark.parametrize("unread", [(500, "backendError"), (403, "insufficientFilePermissions")])
@pytest.mark.parametrize("told", [
    "on the same page", "on a later page", "a run later", "in the retry", "found in a listing", "through a shortcut",
])
async def test_no_folder_is_stored_in_a_new_place_while_another_waits_to_be_listed(
    ws: Workspace, told: str, unread: tuple[int, str],
) -> None:
    await _moves_out_beside_a_folder_that_cannot_be_listed(ws, told, "moved", unread)


@pytest.mark.parametrize("told", ["on the same page", "a run later", "found in a listing", "through a shortcut"])
async def test_a_moved_file_whose_sharing_is_refused_waits_while_a_folder_waits_to_be_listed(ws: Workspace, told: str) -> None:
    await _moves_out_beside_a_folder_that_cannot_be_listed(ws, told, "doc", (403, "insufficientFilePermissions"))


@pytest.mark.parametrize("waits", ["for a sharing list that comes back empty", "for the domains", "refused by id"])
async def test_a_folder_that_waits_for_something_else_than_its_listing_holds_no_moved_folder(ws: Workspace, waits: str) -> None:
    root = ws.world.users[ALICE].root_id
    for name in ("new", "moved", "waiting"):
        ws.world.folder(name, name, parent=root, owner=ALICE)
    ws.world.add_item("own", "own.txt", parent=root, owner=ALICE)
    await ws.sync()
    if waits == "for the domains":
        ws.http.fail("GET", "/admin/directory/v1/customer/[^/]+/domains", 500, "backendError")
        ws.world.share("waiting", {"type": "domain", "role": "reader", "domain": "example.com", "allowFileDiscovery": True})
    else:
        ws.world.files["waiting"].perm_access = "empty"
        ws.world.share("waiting", reader(BOB))
    for _ in range(7):
        await ws.sync()
    assert "waiting" in await _waiting_in_the_feed(ws, ALICE)
    if waits == "refused by id":
        ws.http.fail("GET", "/drive/v3/files/waiting", 403, "insufficientFilePermissions", when=lambda r: r.identity == ALICE)
        for _ in range(6):
            await ws.sync()
    ws.world.move("moved", "new")
    ws.world.rename("own", "renamed.txt")
    await ws.sync()
    assert ws.records.records["moved"].parent_external_record_id == "new"
    assert ws.records.records["own"].record_name == "renamed.txt"


@pytest.mark.parametrize("place", ["at the top, as its owner", "its reader sees no parent", "moved before, and stored there"])
async def test_a_folder_that_has_not_moved_keeps_no_later_change_waiting(ws: Workspace, place: str) -> None:
    ws.world.hide_unreadable_parents = True
    top, reporter = ws.world.users[ALICE].root_id, BOB if place == "its reader sees no parent" else ALICE
    ws.world.folder("above", "Above", parent=top, owner=ALICE)
    ws.world.folder("dir", "Team", parent=top, owner=ALICE, perms=[reader(BOB)])
    ws.world.add_item("doc", "plan.txt", parent="dir", owner=ALICE)
    ws.world.add_item("own", "own.txt", parent=ws.world.users[reporter].root_id, owner=reporter)
    await ws.sync()
    if place.startswith("moved before"):
        ws.world.move("dir", "above")
        await ws.sync()
        assert ws.records.records["dir"].parent_external_record_id == "above"
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: (
        "'dir' in parents" in str(r.query.get("q")) and r.identity == reporter))
    ws.world.share("dir", reader("new@partner.example"))
    for run in range(7):
        ws.world.rename("own", f"own {run}.txt")
        await ws.sync()
        assert ws.incomplete and "dir" in await _waiting_in_the_feed(ws, reporter)
        assert ws.records.records["own"].record_name == f"own {run}.txt"


async def test_with_selected_folders_a_folder_that_cannot_be_listed_ends_the_run(ws: Workspace) -> None:
    two_selected_folders(ws)
    ws.world.share("pick-sub", reader("guest@partner.example"))
    await ws.sync()
    checkpoint = ws.user_checkpoint(ALICE)
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: (
        "'pick-sub' in parents" in str(r.query.get("q")) and not str(r.query.get("q")).startswith("mimeType=")))
    ws.world.unshare("pick-sub", "guest@partner.example")
    with contextlib.suppress(Exception):
        await ws.sync()
    assert ws.user_checkpoint(ALICE) == checkpoint and not await _waiting_in_the_feed(ws, ALICE)
    assert "guest@partner.example" in ws.records.perm_emails("pick-sub"), "the page is read again"

    ws.http.clear_faults()
    await ws.sync()
    assert "guest@partner.example" not in ws.records.perm_emails("pick-sub") | ws.records.perm_emails("deep")


async def test_a_folder_owed_a_listing_brings_nothing_from_outside_folders_selected_since(ws: Workspace) -> None:
    root = ws.world.users[ALICE].root_id
    two_selected_folders(ws)
    narrow(ws)
    ws.world.folder("outside", "Outside", parent=root, owner=ALICE)
    ws.world.add_item("private", "private.txt", parent="outside", owner=ALICE)
    await ws.sync()
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: "'outside' in parents" in str(r.query.get("q")))
    ws.world.share("outside", reader(BOB))
    await ws.sync()
    assert "outside" in await _waiting_in_the_feed(ws, ALICE)

    narrow(ws, folder_ids={"operator": "in", "type": "list", "value": ["pick"]})
    ws.world.add_item("late", "late.txt", parent="outside", owner=ALICE)
    for run in range(3):
        with contextlib.suppress(Exception):
            await ws.sync()
        assert "late.txt" not in ws.names()
        if run == 1:
            ws.http.clear_faults()
    assert "deep.txt" in ws.names() and not {"Outside", "private.txt"} & ws.names()


async def test_a_waiting_item_a_listing_names_but_drive_refuses_by_id_goes_on_waiting(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.connectors.sources.google.drive.team import connector

    monkeypatch.setattr(connector, "MAX_FAILED_ITEMS", 1)  # the item waits behind those a run asks for
    guest = "guest@partner.example"
    ws.world.folder("the-dir", "Team", parent=ws.world.users[ALICE].root_id, owner=ALICE, perms=[reader(guest)])
    ws.world.folder("inner", "Inner", parent="the-dir", owner=ALICE)
    ws.world.add_item("z", "z.txt", parent="inner", owner=ALICE)
    await ws.sync()
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: "'the-dir' in parents" in str(r.query.get("q")))
    ws.world.unshare("the-dir", guest)
    await ws.sync()
    assert "z" in await _waiting_in_the_feed(ws, ALICE)
    ws.http.clear_faults()

    # Listed in another folder than the stored one, with no change of its own; its owner is refused it by id for now.
    ws.world.files["z"].meta["parents"] = ["the-dir"]
    ws.http.fail("GET", "/drive/v3/files/z", 403, "insufficientFilePermissions",
                 when=lambda r: r.query.get("fields") != "driveId,owners(emailAddress)")
    await ws.sync()
    assert "z" in await _waiting_in_the_feed(ws, ALICE) and guest in ws.records.perm_emails("z")

    ws.http.clear_faults()
    for _ in range(3):
        await ws.sync()
    assert guest not in ws.records.perm_emails("z") and not await _waiting_in_the_feed(ws, ALICE)


async def test_unsharing_a_folder_whose_items_nobody_can_reread_removes_the_access_on_the_next_sync(ws: Workspace) -> None:
    _folder_of_a_suspended_owner(ws)
    await ws.sync()
    assert {CAROL, BOB} <= ws.records.perm_emails("doc"), "Carol's read of the doc's list stored its folder's grants"

    ws.world.unshare("dir", CAROL)
    # Only Carol's feed is read, so it is her `removed` folder that must reach the doc.
    ws.http.fail("GET", "/drive/v3/changes", 500, "backendError", when=lambda r: r.identity != CAROL)
    await ws.sync()

    assert CAROL not in ws.records.perm_emails("dir")
    assert CAROL not in ws.records.perm_emails("doc"), "Drive reports only the folder in her feed; the doc goes too"
    assert BOB in ws.records.perm_emails("doc")


async def test_one_item_below_a_lost_folder_that_cannot_be_checked_holds_back_only_itself(ws: Workspace) -> None:
    _folder_of_a_suspended_owner(ws)
    ws.world.add_item("doc2", "notes.txt", parent="dir", owner=GONE_OWNER)
    ws.world.files["doc2"].perm_access = "sharers"
    await ws.sync()
    assert CAROL in ws.records.perm_emails("doc") and CAROL in ws.records.perm_emails("doc2")
    carol_checkpoint = ws.user_checkpoint(CAROL)

    ws.world.unshare("dir", CAROL)
    ws.http.fail("GET", "/drive/v3/changes", 500, "backendError", when=lambda r: r.identity != CAROL)
    # Asking whether Carol can still open the first doc keeps failing with a 403 no rule here knows.
    ws.http.fail("GET", "/drive/v3/files/doc", 403, "somethingNew",
                 when=lambda r: r.identity == CAROL and r.query.get("fields") == "id, trashed")
    await ws.sync()

    assert CAROL not in ws.records.perm_emails("doc2"), "the walk goes on past the item it cannot check"
    assert CAROL in ws.records.perm_emails("doc"), "unknown is not 'cannot open'"
    assert ws.user_checkpoint(CAROL) != carol_checkpoint, "the folder's change is not held for one item below it"

    ws.http.clear_faults()
    await ws.sync()
    assert CAROL not in ws.records.perm_emails("doc"), "the item is checked again on the next run"
    assert BOB in ws.records.perm_emails("doc")


def _folder_of_a_suspended_owner_shared_with_a_group(ws: Workspace) -> None:
    """As above, with the folder also shared with a group Dana alone is in, and Bob reading it directly."""
    _folder_of_a_suspended_owner(ws)
    ws.world.add_user(DANA)
    ws.records.active_users.append(User(id="u-dana", email=DANA, is_active=True))
    ws.world.add_group(ENG, [DANA])
    ws.world.files["dir"].perms.append({"type": "group", "role": "reader", "emailAddress": ENG})


async def test_unsharing_a_group_from_a_folder_nobody_can_reread_removes_its_grant_below_on_the_next_sync(
    ws: Workspace,
) -> None:
    _folder_of_a_suspended_owner_shared_with_a_group(ws)
    await ws.sync()
    assert (ENG, "GROUP", "READ") in ws.grants("doc"), "Carol's read of the doc's list stored the folder's group grant"

    ws.world.unshare("dir", ENG)
    # Only Dana's feed is read: she lost the folder through the group.
    ws.http.fail("GET", "/drive/v3/changes", 500, "backendError", when=lambda r: r.identity != DANA)
    await ws.sync()

    assert (ENG, "GROUP", "READ") not in ws.grants("dir")
    assert (ENG, "GROUP", "READ") not in ws.grants("doc"), "Dana cannot open the doc, so the group no longer grants it"
    assert {CAROL, BOB} <= ws.records.perm_emails("doc"), "people with their own grant keep it"


async def test_a_full_read_removes_a_group_grant_nobody_can_read_the_sharing_of_any_more(ws: Workspace) -> None:
    _folder_of_a_suspended_owner_shared_with_a_group(ws)
    await ws.sync()
    assert (ENG, "GROUP", "READ") in ws.grants("doc")

    for grantee in (CAROL, ENG):
        ws.world.unshare("dir", grantee)
    ws.sync_points.sync_points.clear()
    await ws.sync()

    assert (ENG, "GROUP", "READ") not in ws.grants("doc"), "Bob can only show he opens it; Dana is asked and cannot"
    assert CAROL not in ws.records.perm_emails("doc")
    assert BOB in ws.records.perm_emails("doc")


async def test_a_parked_item_is_asked_again_and_never_settled_as_removed(ws: Workspace) -> None:
    _folder_of_a_suspended_owner(ws)
    await ws.sync()
    ws.world.unshare("dir", CAROL)
    ws.http.fail("GET", "/drive/v3/changes", 500, "backendError", when=lambda r: r.identity != CAROL)
    ws.http.fail("GET", "/drive/v3/files/doc", 403, "somethingNew",
                 when=lambda r: r.identity == CAROL and r.query.get("fields") == "id, trashed")
    await ws.sync()
    assert CAROL in ws.records.perm_emails("doc"), "parked: her check failed"

    ws.http.clear_faults()
    # Now nobody's check opens the doc: the retry drops the grants of those who cannot open it, never the record.
    ws.http.fail("GET", "/drive/v3/files/doc", 404, "notFound", when=lambda r: r.query.get("fields") == "id, trashed")
    ws.http.fail("GET", "/drive/v3/changes", 500, "backendError", when=lambda r: r.identity != CAROL)
    await ws.sync()

    assert "doc" in ws.records.records, "nothing reported the doc removed: it is not deleted"
    assert CAROL not in ws.records.perm_emails("doc")


async def test_a_group_member_check_that_errors_leaves_the_item_undecided_not_checked(ws: Workspace) -> None:
    from app.connectors.sources.google.drive.team.connector import _RemovalUndecided

    _folder_of_a_suspended_owner_shared_with_a_group(ws)
    await ws.sync()
    ws.world.unshare("dir", ENG)
    ws.http.fail("GET", "/drive/v3/files/doc", 500, "backendError",
                 when=lambda r: r.identity == DANA and r.query.get("fields") == "id, trashed")
    record = await ws.records.get_record_by_external_id(CONNECTOR_ID, "doc")
    await ws.records.delete_permission_from_record(record.id, DANA)  # her own grant from listing it: the group's alone

    with pytest.raises(_RemovalUndecided):
        await ws.connector._drop_grants_of_people_who_cannot_open(record, {}, skip_email=BOB)

    assert (ENG, "GROUP", "READ") in ws.grants("doc"), "Dana's answer failed: not taken as either"
    ws.http.clear_faults()
    await ws.connector._drop_grants_of_people_who_cannot_open(record, {}, skip_email=BOB)
    assert (ENG, "GROUP", "READ") not in ws.grants("doc"), "asked again, Dana cannot open it"


async def test_one_group_member_who_opens_the_item_decides_for_the_group_though_another_errors(ws: Workspace) -> None:
    _folder_of_a_suspended_owner_shared_with_a_group(ws)
    ws.world.groups[ENG]["members"].append(BOB)
    await ws.sync()
    ws.http.fail("GET", "/drive/v3/files/doc", 500, "backendError",
                 when=lambda r: r.identity == DANA and r.query.get("fields") == "id, trashed")
    record = await ws.records.get_record_by_external_id(CONNECTOR_ID, "doc")
    await ws.records.delete_permission_from_record(record.id, DANA)

    await ws.connector._drop_grants_of_people_who_cannot_open(record, {}, skip_email=CAROL)

    assert (ENG, "GROUP", "READ") in ws.grants("doc"), "Bob, a member, opens it: the group still grants it"


async def test_a_reporter_who_still_opens_an_item_through_their_own_share_does_not_keep_the_group_for_others(
    ws: Workspace,
) -> None:
    _folder_of_a_suspended_owner_shared_with_a_group(ws)
    ws.world.groups[ENG]["members"].append(CAROL)
    ws.world.files["doc"].perms.append({"type": "user", "role": "writer", "emailAddress": CAROL})
    await ws.sync()
    assert (ENG, "GROUP", "READ") in ws.grants("doc")
    ws.world.unshare("dir", ENG)
    record = await ws.records.get_record_by_external_id(CONNECTOR_ID, "doc")
    carol = next(u for u in ws.connector.synced_users if u.email == CAROL)

    await ws.connector._drop_grants_of_people_who_cannot_open(record, {}, only=carol)

    assert (ENG, "GROUP", "READ") not in ws.grants("doc"), "Dana, another member, cannot open it"
    assert CAROL in ws.records.perm_emails("doc"), "Carol's own share stays"


async def test_a_failed_grant_removal_does_not_stop_the_other_holders_being_checked(ws: Workspace) -> None:
    _folder_of_a_suspended_owner(ws)
    ws.world.add_user(DANA)
    ws.records.active_users.append(User(id="u-dana", email=DANA, is_active=True))
    ws.world.files["dir"].perms.append(reader(DANA))
    await ws.sync()
    assert {CAROL, DANA} <= ws.records.perm_emails("doc")
    for grantee in (CAROL, DANA):
        ws.world.unshare("dir", grantee)
    record = await ws.records.get_record_by_external_id(CONNECTOR_ID, "doc")
    real_delete = ws.records.delete_permission_from_record

    async def delete(record_id: str, user_email: str, connector_id: str | None = None) -> None:
        if user_email == CAROL:
            raise RuntimeError("database unavailable")
        await real_delete(record_id, user_email, connector_id)

    ws.records.delete_permission_from_record = delete

    with pytest.raises(RuntimeError):
        await ws.connector._drop_grants_of_people_who_cannot_open(record, {})

    assert DANA not in ws.records.perm_emails("doc"), "Dana is still checked after Carol's removal failed"
    assert CAROL in ws.records.perm_emails("doc") and BOB in ws.records.perm_emails("doc")


async def test_a_holder_check_that_keeps_failing_does_not_hold_the_feed_and_is_asked_again(ws: Workspace) -> None:
    from app.connectors.core.base.sync_point.checkpoint_hold import MAX_HELD_RUNS

    _folder_of_a_suspended_owner_shared_with_a_group(ws)
    await ws.sync()
    ws.world.unshare("dir", ENG)
    # Only Bob's feed is read: he re-reads the folder's items, and nobody can read the doc's sharing again.
    ws.http.fail("GET", "/drive/v3/changes", 500, "backendError", when=lambda r: r.identity != BOB)
    ws.http.fail("GET", "/drive/v3/files/doc", 500, "backendError",
                 when=lambda r: r.identity == DANA and r.query.get("fields") == "id, trashed")
    for _ in range(MAX_HELD_RUNS + 1):
        await ws.sync()
    assert (ENG, "GROUP", "READ") in ws.grants("doc"), "Dana's answer keeps failing: not taken as either"

    ws.http.clear_faults()
    ws.http.fail("GET", "/drive/v3/changes", 500, "backendError", when=lambda r: r.identity != BOB)
    await ws.sync()

    assert (ENG, "GROUP", "READ") not in ws.grants("doc"), "asked again once the answer comes: Dana cannot open it"


async def test_a_lost_folders_walk_reaches_items_below_a_trashed_subfolder(ws: Workspace) -> None:
    _folder_of_a_suspended_owner(ws)
    ws.world.folder("sub", "Old", parent="dir", owner=GONE_OWNER)
    ws.world.add_item("doc2", "notes.txt", parent="sub", owner=GONE_OWNER)
    for file_id in ("sub", "doc2"):
        ws.world.files[file_id].perm_access = "sharers"
    await ws.sync()
    assert CAROL in ws.records.perm_emails("doc2")
    ws.records.records["sub"].is_deleted = True  # in PipesHub's trash: restored later, it must not bring her back

    ws.world.unshare("dir", CAROL)
    ws.http.fail("GET", "/drive/v3/changes", 500, "backendError", when=lambda r: r.identity != CAROL)
    await ws.sync()

    assert CAROL not in ws.records.perm_emails("doc2")


async def test_a_full_read_removes_an_audience_grant_nobody_can_read_the_sharing_of_any_more(ws: Workspace) -> None:
    _folder_of_a_suspended_owner(ws)
    domain_share = discoverable("domain", domain="example.com")
    ws.world.files["dir"].perms.append(domain_share)
    await ws.sync()
    assert ("domain-members:example.com", "GROUP", "READ") in ws.grants("doc")

    ws.world._mutate("dir", lambda: setattr(ws.world.files["dir"], "perms", [
        p for p in ws.world.files["dir"].perms if p is not domain_share and p.get("emailAddress") != CAROL
    ]))
    ws.sync_points.sync_points.clear()
    await ws.sync()

    assert ("domain-members:example.com", "GROUP", "READ") not in ws.grants("doc"), "Alice, of the domain, cannot open it"
    assert BOB in ws.records.perm_emails("doc")


async def test_a_parked_holder_check_is_asked_again_without_the_reader_it_left_out(ws: Workspace) -> None:
    from app.ee.permission_sync.google_drive_workspace import (
        HOLDER_RECHECK_SYNC_POINT_KEY,
    )

    _folder_of_a_suspended_owner_shared_with_a_group(ws)
    ws.world.groups[ENG]["members"].append(BOB)
    ws.world.files["doc"].perms.append(reader(BOB))
    await ws.sync()
    assert (ENG, "GROUP", "READ") in ws.grants("doc")
    record = await ws.records.get_record_by_external_id(CONNECTOR_ID, "doc")
    await ws.records.delete_permission_from_record(record.id, DANA)  # her own grant from listing it: the group's alone
    ws.world.unshare("dir", ENG)
    ws.http.fail("GET", "/drive/v3/changes", 500, "backendError", when=lambda r: r.identity != BOB)
    ws.http.fail("GET", "/drive/v3/files/doc", 500, "backendError",
                 when=lambda r: r.identity == DANA and r.query.get("fields") == "id, trashed")
    await ws.sync()
    assert (ENG, "GROUP", "READ") in ws.grants("doc"), "Bob, the reader left out, does not decide for the group"
    parked = next(v for k, v in ws.sync_points.sync_points.items() if k.endswith(HOLDER_RECHECK_SYNC_POINT_KEY))
    assert any(e.partition(":")[0] == "doc" for e in parked["items"]), "still to ask: Dana has not answered"

    ws.http.clear_faults()
    ws.http.fail("GET", "/drive/v3/changes", 500, "backendError", when=lambda r: r.identity != BOB)
    await ws.sync()

    assert (ENG, "GROUP", "READ") not in ws.grants("doc"), "Dana, asked again, cannot open it"


async def test_a_trashed_item_below_a_lost_folder_keeps_the_grants_its_people_can_still_open_it_by(ws: Workspace) -> None:
    # A writer's share, so Carol can read the doc's sharing through it.
    _folder_of_a_suspended_owner(ws, doc_perms=[{"type": "group", "role": "writer", "emailAddress": ENG}])
    ws.world.add_group(ENG, [CAROL])
    await ws.sync()
    assert (ENG, "GROUP", "WRITE") in ws.grants("doc")
    # In its owner's trash: "other users can still access the file in the owner's trash until it's permanently
    # deleted", and files.get answers them with `trashed` set.
    ws.world.files["doc"].meta["trashed"] = True
    ws.records.records["doc"].is_deleted = True

    ws.world.unshare("dir", CAROL)
    ws.http.fail("GET", "/drive/v3/changes", 500, "backendError", when=lambda r: r.identity != CAROL)
    await ws.sync()

    assert CAROL not in ws.records.perm_emails("dir")
    assert (ENG, "GROUP", "WRITE") in ws.grants("doc"), "the group's share is still on the doc"
    assert CAROL in ws.records.perm_emails("doc"), "she still opens it through the group, trash and all"


async def _park_a_folder_check_with_a_group(ws: Workspace) -> None:
    """Carol and Dana are in a group the folder is shared with; Carol loses the folder and the group's share goes,
    and asking whether anyone can still open the doc fails, so the doc is parked. Dana's own grant from listing the doc
    is removed, so the group's is the one left to check."""
    _folder_of_a_suspended_owner_shared_with_a_group(ws)
    ws.world.groups[ENG]["members"].append(CAROL)
    await ws.sync()
    assert (ENG, "GROUP", "READ") in ws.grants("doc")
    record = await ws.records.get_record_by_external_id(CONNECTOR_ID, "doc")
    await ws.records.delete_permission_from_record(record.id, DANA)
    for grantee in (CAROL, ENG):
        ws.world.unshare("dir", grantee)
    ws.http.fail("GET", "/drive/v3/changes", 500, "backendError", when=lambda r: r.identity != CAROL)
    ws.http.fail("GET", "/drive/v3/files/doc", 500, "backendError", when=lambda r: r.query.get("fields") == "id, trashed")
    await ws.sync()
    assert (ENG, "GROUP", "READ") in ws.grants("doc"), "parked: nobody's answer came"


async def test_a_parked_check_still_removes_a_group_grant_after_its_reporter_leaves_the_group(ws: Workspace) -> None:
    await _park_a_folder_check_with_a_group(ws)

    ws.world.groups[ENG]["members"].remove(CAROL)
    ws.http.clear_faults()
    ws.http.fail("GET", "/drive/v3/changes", 500, "backendError", when=lambda r: r.identity != CAROL)
    await ws.sync()

    assert (ENG, "GROUP", "READ") not in ws.grants("doc"), "Dana, still in the group, cannot open it"
    assert CAROL not in ws.records.perm_emails("doc")
    assert BOB in ws.records.perm_emails("doc")


async def test_a_parked_check_is_still_asked_after_its_reporter_is_suspended(ws: Workspace) -> None:
    await _park_a_folder_check_with_a_group(ws)

    ws.world.users[CAROL].suspended = True
    ws.http.clear_faults()
    ws.http.fail("GET", "/drive/v3/changes", 500, "backendError")
    await ws.sync()

    assert (ENG, "GROUP", "READ") not in ws.grants("doc"), "Dana, still in the group, cannot open it"
    assert BOB in ws.records.perm_emails("doc")


async def test_a_full_read_removes_a_grant_nobody_can_read_the_sharing_of_any_more(ws: Workspace) -> None:
    _folder_of_a_suspended_owner(ws)
    await ws.sync()
    assert CAROL in ws.records.perm_emails("doc")

    ws.world.unshare("dir", CAROL)
    ws.sync_points.sync_points.clear()
    await ws.sync()

    assert CAROL not in ws.records.perm_emails("doc"), "Bob can only show he opens it; Carol is asked and cannot"
    assert BOB in ws.records.perm_emails("doc")


async def test_a_full_read_keeps_the_grant_of_a_person_who_can_still_open_the_item(ws: Workspace) -> None:
    _folder_of_a_suspended_owner(ws, doc_perms=[reader(CAROL)])
    await ws.sync()

    ws.world.unshare("dir", CAROL)
    ws.sync_points.sync_points.clear()
    await ws.sync()

    assert {CAROL, BOB} <= ws.records.perm_emails("doc"), "Carol's own share on the doc still opens it"


async def test_an_item_its_synced_owner_rereads_asks_no_one_whether_they_can_open_it(ws: Workspace) -> None:
    ws.world.add_item("shared", "plan.txt", parent="root-alice", owner=ALICE, perms=[reader(BOB)])
    ws.world.files["shared"].perm_access = "sharers"
    await ws.sync()

    assert not [r for r in ws.http.calls("GET", "/drive/v3/files/shared") if r.query.get("fields") == "id, trashed"]
    assert BOB in ws.records.perm_emails("shared")


async def test_a_file_deleted_from_my_drive_is_deleted_for_everyone(ws: Workspace) -> None:
    ws.world.add_item("shared", "plan.txt", parent="root-alice", owner=ALICE, perms=[reader(BOB)])
    ws.world.add_item("kept", "notes.txt", parent="root-alice", owner=ALICE)
    await ws.sync()
    record_id = ws.records.records["shared"].id

    ws.world.delete("shared")
    await ws.sync()

    assert "shared" not in ws.records.records
    assert record_id in ws.records.deleted
    assert "kept" in ws.records.records


async def test_a_folder_moved_to_the_trash_takes_its_files_along(ws: Workspace) -> None:
    ws.world.folder("dir", "Projects", parent="root-alice", owner=ALICE)
    ws.world.add_item("inside", "draft.txt", parent="dir", owner=ALICE)
    await ws.sync()

    ws.world.trash("dir")
    await ws.sync()

    assert "dir" not in ws.records.records
    assert "inside" not in ws.records.records


async def test_a_folder_already_in_our_trash_is_removed_when_the_source_trashes_it(ws: Workspace) -> None:
    ws.world.folder("dir", "Projects", parent="root-alice", owner=ALICE)
    ws.world.add_item("inside", "draft.txt", parent="dir", owner=ALICE)
    await ws.sync()
    ws.records.records["dir"].is_deleted = True

    ws.world.trash("dir")
    await ws.sync()

    assert "dir" not in ws.records.records, "the delete must take a folder that is in the trash"
    assert "inside" not in ws.records.records


async def test_a_delete_the_owner_cannot_confirm_yet_is_retried_next_sync(ws: Workspace) -> None:
    ws.world.add_item("a1", "plan.txt", parent="root-alice", owner=ALICE)
    await ws.sync()
    checkpoint = ws.user_checkpoint(ALICE)

    ws.world.delete("a1")
    ws.http.fail("GET", "/drive/v3/files/a1", 500, "backendError", when=lambda r: r.identity == ALICE)
    await ws.sync()

    assert "a1" in ws.records.records
    assert ws.records.deleted == []
    assert ws.user_checkpoint(ALICE) == checkpoint

    ws.http.clear_faults()
    await ws.sync()

    assert "a1" not in ws.records.records


async def test_a_delete_that_fails_to_save_is_retried_next_sync(ws: Workspace) -> None:
    ws.world.add_item("a1", "plan.txt", parent="root-alice", owner=ALICE)
    await ws.sync()
    checkpoint = ws.user_checkpoint(ALICE)

    ws.world.delete("a1")
    ws.records.fail_writes_for.add("a1")
    await ws.sync()

    assert "a1" in ws.records.records
    assert ws.user_checkpoint(ALICE) == checkpoint

    ws.records.fail_writes_for.discard("a1")
    await ws.sync()

    assert "a1" not in ws.records.records


async def test_an_owner_lookup_that_fails_holds_the_change_for_next_sync(ws: Workspace) -> None:
    ws.world.add_item("a1", "plan.txt", parent="root-alice", owner=ALICE, perms=[reader(BOB)])
    await ws.sync()
    checkpoints = ws.user_checkpoint(ALICE), ws.user_checkpoint(BOB)

    ws.world.delete("a1")
    ws.records.fail_owner_lookup = True
    await ws.sync()

    assert "a1" in ws.records.records
    assert BOB in ws.records.perm_emails("a1")
    assert (ws.user_checkpoint(ALICE), ws.user_checkpoint(BOB)) == checkpoints

    ws.records.fail_owner_lookup = False
    await ws.sync()

    assert "a1" not in ws.records.records


@pytest.mark.parametrize("first", [ALICE, BOB])
@pytest.mark.parametrize("parent", ["sd-1", "dir"], ids=["at-the-root", "in-a-folder"])
async def test_a_shared_drive_file_deleted_for_good_is_deleted_whoever_reports_it_first(
    ws: Workspace, first: str, parent: str
) -> None:
    """Every member gets "not found" for it and still opens its folder, as for a file moved out of their reach."""
    ws.records.active_users.sort(key=lambda u: u.email != first)
    ws.world.add_drive("sd-1", "Engineering", {ALICE: "reader", BOB: "organizer"})
    ws.world.folder("dir", "dir", parent="sd-1")
    ws.world.add_item("sd-f1", "spec.txt", parent=parent)
    ws.world.add_item("sd-f2", "kept.txt", parent=parent)
    await ws.sync()
    assert "sd-f1" in ws.records.records

    ws.world.delete("sd-f1")
    await ws.sync()

    assert "sd-f1" not in ws.records.records
    kept = ws.records.records["sd-f2"]
    assert kept.inherit_permissions and kept.parent_external_record_id == (None if parent == "sd-1" else parent)


async def test_an_organizer_leaving_a_shared_drive_does_not_delete_its_files(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Engineering", {ALICE: "organizer", BOB: "organizer"})
    ws.world.add_item("sd-f1", "spec.txt", parent="sd-1", perms=[{"type": "user", "role": "organizer", "emailAddress": ALICE}])
    await ws.sync()
    assert "sd-f1" in ws.records.records

    def alice_leaves() -> None:
        del ws.world.drives["sd-1"]["members"][ALICE]
        ws.world.files["sd-f1"].perms = []

    ws.world._mutate("sd-f1", alice_leaves)
    await ws.sync()

    assert "sd-f1" in ws.records.records
    assert ws.records.deleted == []


async def test_a_file_from_a_filtered_out_drive_only_loses_the_removed_users_access(ws: Workspace) -> None:
    ws.world.add_drive("sd-2", "Finance", {ALICE: "organizer"})
    # A writer's view lists every permission, so the organizer is stored as an owner.
    ws.world.add_item("f1", "fin.txt", parent="sd-2", perms=[{"type": "user", "role": "writer", "emailAddress": BOB}])
    ws.filters(drive_ids={"operator": "not_in", "type": "list", "value": ["sd-2"]})
    await ws.sync()
    assert "f1" in ws.records.records
    assert ws.records.records["f1"].external_record_group_id is None
    assert ALICE in ws.records.perm_emails("f1"), "the organizer is stored as an owner"

    def alice_leaves() -> None:
        del ws.world.drives["sd-2"]["members"][ALICE]

    ws.world._mutate("f1", alice_leaves)
    await ws.sync()

    assert "f1" in ws.records.records, "an organizer leaving is not a delete for everyone"
    assert ws.records.deleted == []


def _file_in_filtered_out_drive(ws: Workspace) -> None:
    ws.world.add_drive("sd-2", "Finance", {ALICE: "organizer"})
    ws.world.add_item("f1", "fin.txt", parent="sd-2", perms=[{"type": "user", "role": "writer", "emailAddress": BOB}])
    ws.filters(drive_ids={"operator": "not_in", "type": "list", "value": ["sd-2"]})


async def test_a_file_deleted_from_a_filtered_out_drive_is_removed(ws: Workspace) -> None:
    _file_in_filtered_out_drive(ws)
    await ws.sync()
    assert "f1" in ws.records.records

    ws.world.delete("f1")
    await ws.sync()

    assert "f1" not in ws.records.records, "no drive sync walks this drive, so the removed change decides"


async def test_a_file_deleted_from_a_drive_no_synced_user_belongs_to_is_removed(ws: Workspace) -> None:
    ws.world.add_drive("sd-3", "Contractors", {"ghost@example.com": "organizer"})
    ws.world.add_item("g1", "brief.txt", parent="sd-3", perms=[{"type": "user", "role": "writer", "emailAddress": BOB}])
    await ws.sync()
    assert "g1" in ws.records.records

    ws.world.delete("g1")
    await ws.sync()

    assert "g1" not in ws.records.records, "no synced member walks this drive, so the removed change decides"


async def test_a_drive_whose_only_member_is_not_synced_by_this_deployment_is_not_walked(ws: Workspace) -> None:
    ws.records.active_users = [u for u in ws.records.active_users if u.email == ALICE]
    ws.world.add_drive("sd-5", "Legal", {BOB: "organizer"})
    ws.world.add_item("l1", "nda.txt", parent="sd-5", perms=[{"type": "user", "role": "writer", "emailAddress": ALICE}])
    await ws.sync()
    assert "l1" in ws.records.records

    ws.world.delete("l1")
    await ws.sync()

    assert "l1" not in ws.records.records, "Bob is in the Workspace but not synced here, so no sync walks the drive"


async def test_a_member_drive_file_one_user_loses_is_kept(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Engineering", {ALICE: "organizer"})
    ws.world.add_item("e1", "spec.txt", parent="sd-1", perms=[{"type": "user", "role": "writer", "emailAddress": BOB}])
    await ws.sync()

    ws.world._mutate("e1", lambda: setattr(ws.world.files["e1"], "perms", []))
    await ws.sync()

    assert "e1" in ws.records.records, "Alice still walks the drive, so Bob losing access removes only his"
    assert ws.records.deleted == []


async def test_a_drive_whose_synced_member_joins_through_a_group_still_walks_its_deletes(ws: Workspace) -> None:
    ws.world.add_group("eng@example.com", [ALICE])
    ws.world.add_drive("sd-4", "Platform", {"eng@example.com": "organizer"})
    ws.world.add_item("p1", "runbook.txt", parent="sd-4", perms=[{"type": "user", "role": "writer", "emailAddress": BOB}])
    await ws.sync()
    assert "p1" in ws.records.records

    ws.world._mutate("p1", lambda: setattr(ws.world.files["p1"], "perms", []))
    await ws.sync()

    assert "p1" in ws.records.records, "a group member walks the drive, so one lost share isn't a delete"


async def test_a_drive_whose_synced_member_is_in_a_nested_group_still_walks_its_deletes(ws: Workspace) -> None:
    ws.world.add_group("platform@example.com", [ALICE])
    ws.world.add_group("eng@example.com", ["platform@example.com"])
    ws.world.add_drive("sd-4", "Platform", {"eng@example.com": "organizer"})
    ws.world.add_item("p1", "runbook.txt", parent="sd-4", perms=[{"type": "user", "role": "writer", "emailAddress": BOB}])
    await ws.sync()
    assert "p1" in ws.records.records

    ws.world._mutate("p1", lambda: setattr(ws.world.files["p1"], "perms", []))
    await ws.sync()
    assert "p1" in ws.records.records, "Alice reaches the drive through a group inside a group"
    assert ws.records.deleted == []

    ws.world.delete("p1")
    await ws.sync()
    assert "p1" not in ws.records.records, "Alice's walk of the drive picks up the real delete"


def _file_shared_with_a_group_in_an_unwalked_drive(ws: Workspace, group_members: list[str]) -> None:
    ws.world.add_group("sales@example.com", group_members)
    ws.world.add_drive("sd-3", "Contractors", {"ghost@example.com": "organizer"})
    ws.world.add_item("g1", "brief.txt", parent="sd-3", perms=[
        {"type": "user", "role": "writer", "emailAddress": BOB},
        {"type": "group", "role": "reader", "emailAddress": "sales@example.com"},
    ])
    # Every reader sees the full sharing list, so nobody's sync stands in a direct edge for Alice.
    ws.world.files["g1"].perm_access = "all"


async def test_a_file_a_synced_user_still_opens_through_a_group_is_kept(ws: Workspace) -> None:
    _file_shared_with_a_group_in_an_unwalked_drive(ws, [ALICE])
    await ws.sync()
    assert ("sales@example.com", "GROUP", "READ") in ws.grants("g1")
    assert ALICE not in ws.records.perm_emails("g1"), "Alice's only access is the group"

    ws.world.unshare("g1", BOB)
    await ws.sync()

    assert "g1" in ws.records.records, "Alice can still open it through sales@, so it is not gone"
    assert ws.records.deleted == []


async def test_a_file_a_synced_user_still_opens_through_a_nested_group_is_kept(ws: Workspace) -> None:
    ws.world.add_group("emea@example.com", [ALICE])
    _file_shared_with_a_group_in_an_unwalked_drive(ws, ["emea@example.com"])
    await ws.sync()
    assert [m.email for m in ws.records.user_groups["sales@example.com"][1]] == [ALICE], \
        "sales@ holds Alice through emea@: Drive gives a nested group's members the outer group's access"
    assert ("sales@example.com", "GROUP", "READ") in ws.grants("g1")
    assert ALICE not in ws.records.perm_emails("g1"), "Alice's only access is sales@ through emea@"

    ws.world.unshare("g1", BOB)
    await ws.sync()

    assert "g1" in ws.records.records, "Alice is in sales@ through emea@, and can still open it"
    assert ws.records.deleted == []


def _audience_file_in_an_unwalked_drive(ws: Workspace, share: dict) -> None:
    """A file in a shared drive no synced user is a member of, shared with Bob and an audience."""
    ws.world.add_user("cara@example.com")
    ws.records.active_users = [*ws.records.active_users, User(id="u-cara", email="cara@example.com", is_active=True)]
    ws.world.add_drive("sd-3", "Contractors", {"ghost@example.com": "organizer"})
    ws.world.add_item("g1", "brief.txt", parent="sd-3", perms=[{"type": "user", "role": "writer", "emailAddress": BOB}, share])
    ws.world.files["g1"].perm_access = "all"


async def test_a_file_whose_audience_share_is_gone_is_removed_however_large_the_audience(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.connectors.sources.google.drive.team.connector as drive_connector

    # Fewer people may be asked than the audience holds: each has the same access, so their "no" is the answer.
    monkeypatch.setattr(drive_connector, "MAX_IMPERSONATION_CANDIDATES", 1)
    _audience_file_in_an_unwalked_drive(ws, discoverable("anyone"))
    await ws.sync()
    assert ("workspace-members", "GROUP", "READ") in ws.grants("g1")

    # The share goes without a change anyone's feed reports, and Bob loses access.
    ws.world.files["g1"].perms = [p for p in ws.world.files["g1"].perms if p.get("type") != "anyone"]
    ws.world.unshare("g1", BOB)
    ws.http.fail("GET", "/drive/v3/files/g1", 403, "driveServiceDisabled", when=lambda r: r.identity == ALICE)
    await ws.sync()

    assert "g1" not in ws.records.records, "nobody can open it: its audience grant must not outlive the share"


async def test_a_file_an_audience_still_opens_is_kept(ws: Workspace) -> None:
    _audience_file_in_an_unwalked_drive(ws, discoverable("anyone"))
    await ws.sync()
    ws.world.unshare("g1", BOB)
    await ws.sync()
    assert ("workspace-members", "GROUP", "READ") in ws.grants("g1")


async def test_a_file_a_domain_audience_still_opens_is_kept_though_more_people_elsewhere_cannot(ws: Workspace) -> None:
    ws.world.other_domains = {"labs.example.org": []}
    for email in ("a1@example.com", "a2@example.com", "a3@example.com", LABS):
        ws.world.add_user(email)
        ws.records.active_users = [*ws.records.active_users, User(id=f"u-{email}", email=email, is_active=True)]
    _audience_file_in_an_unwalked_drive(ws, discoverable("domain", domain="labs.example.org"))
    await ws.sync()
    assert ("domain-members:labs.example.org", "GROUP", "READ") in ws.grants("g1")

    ws.world.unshare("g1", BOB)
    await ws.sync()
    assert "g1" in ws.records.records, "Zed is on labs.example.org and is asked first"


async def test_a_file_none_of_whose_audience_answers_is_kept_and_asked_again(ws: Workspace) -> None:
    _audience_file_in_an_unwalked_drive(ws, discoverable("anyone"))
    await ws.sync()
    ws.world.files["g1"].perms = [p for p in ws.world.files["g1"].perms if p.get("type") != "anyone"]
    ws.world.unshare("g1", BOB)
    ws.http.fail("GET", "/drive/v3/files/g1", 500, "backendError", when=lambda r: r.identity != BOB)
    await ws.sync()
    assert "g1" in ws.records.records and ws.incomplete is True

    ws.http.clear_faults()
    await ws.sync()
    assert "g1" not in ws.records.records


async def test_a_file_shared_with_a_group_the_directory_wont_list_is_kept(ws: Workspace) -> None:
    _file_shared_with_a_group_in_an_unwalked_drive(ws, [ALICE])
    await ws.sync()
    checkpoint = ws.user_checkpoint(BOB)

    ws.world.unshare("g1", BOB)
    ws.http.fail("GET", "/admin/directory/v1/groups/sales@example.com/members", 403, "forbidden")
    await ws.sync()

    assert "g1" in ws.records.records, "members that can't be read are not taken for nobody"
    assert ws.records.deleted == []
    assert ws.user_checkpoint(BOB) != checkpoint, "a refusal that won't go away doesn't hold Bob's changes"


@pytest.mark.parametrize(
    ("status", "reason"),
    [(500, "backendError"), (403, "rateLimitExceeded"), (403, None), (403, "aReasonGoogleAddsLater")],
)
async def test_a_group_member_read_that_fails_holds_the_removed_change(
    ws: Workspace, backoff_sleeps: list[float], status: int, reason: str
) -> None:
    _file_shared_with_a_group_in_an_unwalked_drive(ws, [ALICE])
    await ws.sync()
    checkpoint = ws.user_checkpoint(BOB)

    ws.world.unshare("g1", BOB)
    ws.http.fail("GET", "/admin/directory/v1/groups/sales@example.com/members", status, reason)
    await ws.sync()
    assert "g1" in ws.records.records
    assert ws.user_checkpoint(BOB) == checkpoint

    ws.http.clear_faults()
    await ws.sync()
    assert "g1" in ws.records.records, "Alice can still open it through sales@"
    assert ws.user_checkpoint(BOB) != checkpoint
    assert ws.records.deleted == []


@pytest.mark.parametrize("reason", [None, "aReasonGoogleAddsLater"])
async def test_a_drive_member_group_read_refused_without_a_known_reason_holds_the_removed_change(
    ws: Workspace, backoff_sleeps: list[float], reason: str | None
) -> None:
    ws.world.add_group("eng@example.com", ["ghost@example.com"])
    ws.world.add_drive("sd-4", "Platform", {"eng@example.com": "organizer"})
    ws.world.add_item("p1", "runbook.txt", parent="sd-4", perms=[{"type": "user", "role": "writer", "emailAddress": BOB}])
    await ws.sync()
    assert "p1" in ws.records.records
    checkpoint = ws.user_checkpoint(BOB)

    ws.world.delete("p1")
    ws.http.fail("GET", "/admin/directory/v1/groups/eng@example.com/members", 403, reason)
    await ws.sync()
    assert "p1" in ws.records.records
    assert ws.user_checkpoint(BOB) == checkpoint, "a refusal that may clear is not taken for a drive member"

    ws.http.clear_faults()
    await ws.sync()
    assert "p1" not in ws.records.records, "nobody synced is in eng@, so the replayed change deletes it"


async def test_a_group_grant_lookup_that_fails_holds_the_removed_change(ws: Workspace) -> None:
    _file_shared_with_a_group_in_an_unwalked_drive(ws, [ALICE])
    await ws.sync()
    checkpoint = ws.user_checkpoint(BOB)

    ws.world.unshare("g1", BOB)
    ws.records.fail_group_permission_lookup = True
    await ws.sync()
    assert "g1" in ws.records.records
    assert ws.user_checkpoint(BOB) == checkpoint

    ws.records.fail_group_permission_lookup = False
    await ws.sync()
    assert "g1" in ws.records.records
    assert ws.records.deleted == []


async def test_a_permission_lookup_that_fails_holds_the_removed_change(ws: Workspace) -> None:
    _file_in_filtered_out_drive(ws)
    await ws.sync()
    checkpoints = ws.user_checkpoint(ALICE), ws.user_checkpoint(BOB)

    ws.world.delete("f1")
    ws.records.fail_permission_lookup = True
    await ws.sync()
    assert "f1" in ws.records.records
    assert (ws.user_checkpoint(ALICE), ws.user_checkpoint(BOB)) == checkpoints

    ws.records.fail_permission_lookup = False
    await ws.sync()
    assert "f1" not in ws.records.records


def alice_checking(r: ApiRequest) -> bool:
    return r.identity == ALICE and r.query.get("fields") == "id, trashed"


@pytest.mark.parametrize("reason", [None, "aReasonGoogleAddsLater"])
async def test_a_removed_change_refused_without_a_known_reason_drops_only_that_users_access_on_the_fifth_run(
    ws: Workspace, reason: str | None
) -> None:
    _file_in_filtered_out_drive(ws)
    await ws.sync()
    checkpoint = ws.user_checkpoint(BOB)

    ws.world.unshare("f1", BOB)
    ws.http.fail("GET", "/drive/v3/files/f1", 403, reason, when=alice_checking)
    for run in range(1, 5):
        await ws.sync()
        assert ws.user_checkpoint(BOB) == checkpoint
        assert BOB in ws.records.perm_emails("f1")
        assert user_sync_point(ws, BOB)["heldRemovedChanges"] == [f"f1:{run}"]

    await ws.sync()

    assert ws.user_checkpoint(BOB) != checkpoint, "Bob's changes move on after the fifth refusal"
    assert BOB not in ws.records.perm_emails("f1")
    assert ALICE in ws.records.perm_emails("f1")
    assert "f1" in ws.records.records, "giving up never deletes the file for everyone"
    assert ws.records.deleted == []
    assert user_sync_point(ws, BOB)["heldRemovedChanges"] == []


async def test_a_removed_change_whose_refusal_clears_before_the_limit_is_decided_normally(ws: Workspace) -> None:
    ws.world.add_item("a1", "plan.txt", parent="root-alice", owner=ALICE, perms=[reader(BOB)])
    await ws.sync()
    checkpoint = ws.user_checkpoint(BOB)

    ws.world.delete("a1")
    ws.http.fail("GET", "/drive/v3/files/a1", 403, "aReasonGoogleAddsLater", when=alice_checking)
    for _ in range(2):
        await ws.sync()
    assert "a1" in ws.records.records
    assert ws.user_checkpoint(BOB) == checkpoint
    assert user_sync_point(ws, BOB)["heldRemovedChanges"] == ["a1:2"]

    ws.http.clear_faults()
    await ws.sync()

    assert "a1" not in ws.records.records, "the owner now says it is gone, so it is deleted for everyone"
    assert ws.user_checkpoint(BOB) != checkpoint
    assert user_sync_point(ws, BOB)["heldRemovedChanges"] == []
    assert user_sync_point(ws, ALICE)["heldRemovedChanges"] == []


async def test_a_file_owned_outside_the_workspace_goes_once_no_synced_user_can_open_it(ws: Workspace) -> None:
    ws.world.files["ext-root"] = FileState(
        {"id": "ext-root", "name": "My Drive", "mimeType": FOLDER, "owners": [{"emailAddress": PARTNER}], "parents": []}
    )
    ws.world.add_item("c1", "partner.txt", parent="ext-root", owner=PARTNER, perms=[reader(BOB)])
    await ws.sync()
    assert "c1" in ws.records.records

    ws.world.delete("c1")
    await ws.sync()

    assert "c1" not in ws.records.records, "the owner can't be asked, and no synced user can open it"


async def test_a_file_owned_outside_the_workspace_stays_while_another_synced_user_can_open_it(ws: Workspace) -> None:
    ws.world.files["ext-root"] = FileState(
        {"id": "ext-root", "name": "My Drive", "mimeType": FOLDER, "owners": [{"emailAddress": PARTNER}], "parents": []}
    )
    ws.world.add_item("c1", "partner.txt", parent="ext-root", owner=PARTNER, perms=[reader(BOB), reader(ALICE)])
    await ws.sync()

    ws.world.unshare("c1", BOB)
    await ws.sync()

    assert "c1" in ws.records.records
    assert BOB not in ws.records.perm_emails("c1")
    assert ALICE in ws.records.perm_emails("c1")


async def test_a_file_whose_owner_is_not_synced_goes_when_its_last_synced_reader_loses_access(ws: Workspace) -> None:
    ws.records.active_users = [u for u in ws.records.active_users if u.email == ALICE]
    ws.world.folder("bob-dir", "Shared by Bob", parent="root-bob", owner=BOB, perms=[reader(ALICE)])
    ws.world.add_item("bob-f1", "brief.txt", parent="bob-dir", owner=BOB)
    await ws.sync()
    assert {"bob-dir", "bob-f1"} <= set(ws.records.records)

    ws.world.unshare("bob-dir", ALICE)
    await ws.sync()

    assert "bob-dir" not in ws.records.records, "Bob still has it, but nobody PipesHub syncs can open it"
    assert "bob-f1" not in ws.records.records


async def test_a_file_deleted_from_a_shared_drive_is_deleted(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Engineering", {ALICE: "organizer"})
    ws.world.add_item("sd-f1", "spec.txt", parent="sd-1")
    ws.world.add_item("sd-f2", "keep.txt", parent="sd-1")
    await ws.sync()

    ws.world.delete("sd-f1")
    ws.world.rename("sd-f2", "kept.txt")
    await ws.sync()

    assert "sd-f1" not in ws.records.records
    assert ws.records.records["sd-f2"].record_name == "kept.txt"


async def test_shared_drive_changes_are_applied_incrementally(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Engineering", {ALICE: "organizer"})
    ws.world.folder("sd-dir", "Specs", parent="sd-1")
    ws.world.add_item("sd-f1", "draft.txt", parent="sd-1")
    await ws.sync()

    ws.world.move("sd-f1", "sd-dir")
    ws.world.add_item("sd-f2", "new-spec.txt", parent="sd-dir")
    await ws.sync()

    assert ws.records.records["sd-f1"].parent_external_record_id == "sd-dir"
    assert ws.records.records["sd-f2"].external_record_group_id == "sd-1"


async def test_leaving_a_shared_drive_removes_access_through_it(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Engineering", {ALICE: "organizer", BOB: "reader"})
    ws.world.add_item("sd-f1", "spec.txt", parent="sd-1")
    await ws.sync()
    assert BOB in {p.email for p in ws.records.record_group_permissions["sd-1"]}

    del ws.world.drives["sd-1"]["members"][BOB]
    await ws.sync()

    assert BOB not in {p.email for p in ws.records.record_group_permissions["sd-1"]}
    assert ALICE in {p.email for p in ws.records.record_group_permissions["sd-1"]}


async def test_a_member_list_that_fails_on_a_later_page_keeps_the_stored_members(ws: Workspace) -> None:
    ws.world.perm_page_size = 1
    ws.world.add_drive("sd-1", "Engineering", {ALICE: "organizer", BOB: "reader"})
    await ws.sync()
    assert {ALICE, BOB} <= {p.email for p in ws.records.record_group_permissions["sd-1"]}

    ws.http.fail("GET", "/drive/v3/files/sd-1/permissions", 500, "backendError", when=lambda r: bool(r.query.get("pageToken")))
    await ws.sync()

    assert {ALICE, BOB} <= {p.email for p in ws.records.record_group_permissions["sd-1"]}


async def test_files_already_in_the_trash_are_not_synced(ws: Workspace) -> None:
    ws.world.add_item("a1", "keep.txt", parent="root-alice", owner=ALICE)
    ws.world.add_item("a2", "binned.txt", parent="root-alice", owner=ALICE)
    ws.world.trash("a2")

    await ws.sync()

    assert ws.names() == {"keep.txt"}


async def test_a_file_moved_to_the_trash_is_removed(ws: Workspace) -> None:
    ws.world.add_item("a1", "binned.txt", parent="root-alice", owner=ALICE)
    await ws.sync()

    ws.world.trash("a1")
    await ws.sync()

    assert "a1" not in ws.records.records


async def test_a_failed_change_page_does_not_advance_the_users_checkpoint(ws: Workspace) -> None:
    await ws.sync()
    checkpoint = ws.user_checkpoint(ALICE)
    for n in range(4):
        ws.world.add_item(f"a{n}", f"a{n}.txt", parent="root-alice", owner=ALICE)
    ws.http.fail("GET", "/drive/v3/changes", 500, "backendError",
                 when=lambda r: r.identity == ALICE and ":" in r.query["pageToken"] and not r.query.get("driveId"))

    await ws.sync()
    assert ws.user_checkpoint(ALICE) == checkpoint

    ws.http.clear_faults()
    await ws.sync()
    assert {f"a{n}.txt" for n in range(4)} <= ws.names()


async def test_a_database_failure_on_a_change_keeps_the_users_checkpoint(ws: Workspace) -> None:
    ws.world.add_item("a1", "draft.txt", parent="root-alice", owner=ALICE)
    await ws.sync()
    checkpoint = ws.user_checkpoint(ALICE)
    ws.world.rename("a1", "final.txt")
    ws.records.fail_writes_for.add("a1")

    await ws.sync()

    assert ws.user_checkpoint(ALICE) == checkpoint


async def test_an_empty_page_with_a_next_token_does_not_end_a_users_full_sync(ws: Workspace) -> None:
    for n in range(4):
        ws.world.add_item(f"a{n}", f"a{n}.txt", parent="root-alice", owner=ALICE)
    ws.world.empty_page_at = 1

    await ws.sync()

    assert {f"a{n}.txt" for n in range(4)} <= ws.names()


async def test_one_bad_item_does_not_abort_the_users_sync_but_holds_their_checkpoint(ws: Workspace) -> None:
    ws.world.add_item("a1", "good.txt", parent="root-alice", owner=ALICE)
    ws.world.add_item("a2", "bad.txt", parent="root-alice", owner=ALICE)
    ws.world.add_item("a3", "also-good.txt", parent="root-alice", owner=ALICE)
    ws.world.files["a2"].meta["modifiedTime"] = "garbage"

    await ws.sync()

    assert {"good.txt", "also-good.txt"} <= ws.names()
    assert "bad.txt" not in ws.names()
    assert ws.incomplete, "a run that skipped an item is not reported as complete"
    assert ws.user_checkpoint(ALICE) is None, "nothing else would bring the skipped item back"


async def test_an_item_that_keeps_failing_holds_the_checkpoint_only_for_a_few_runs(ws: Workspace) -> None:
    from app.connectors.core.base.sync_point.checkpoint_hold import MAX_HELD_RUNS

    ws.world.add_item("a1", "good.txt", parent="root-alice", owner=ALICE)
    ws.world.add_item("a2", "bad.txt", parent="root-alice", owner=ALICE)
    ws.world.files["a2"].meta["modifiedTime"] = "garbage"

    for _ in range(MAX_HELD_RUNS):
        await ws.sync()

    assert ws.user_checkpoint(ALICE) is not None, "a feed must not stop for good on one item"


# --- folder filter ------------------------------------------------------------


async def test_a_folder_only_one_user_can_list_is_expanded_for_everyone(ws: Workspace) -> None:
    ws.world.folder("pick", "Picked", parent="root-bob", owner=BOB)
    ws.world.folder("pick-sub", "Sub", parent="pick", owner=BOB)
    ws.world.add_item("deep", "deep.txt", parent="pick-sub", owner=BOB)
    ws.world.add_item("elsewhere", "elsewhere.txt", parent="root-bob", owner=BOB)
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["pick"]})

    await ws.sync()

    assert {"Picked", "Sub", "deep.txt"} <= ws.names()
    assert "elsewhere.txt" not in ws.names()


async def test_a_selected_folders_parent_shared_later_is_linked_on_the_next_sync(ws: Workspace) -> None:
    ws.world.hide_unreadable_parents = True
    ws.records.active_users = [u for u in ws.records.active_users if u.email == ALICE]
    ws.world.folder("bob-parent", "Bob's projects", parent="root-bob", owner=BOB)
    ws.world.folder("pick", "Picked", parent="bob-parent", owner=BOB, perms=[reader(ALICE)])
    ws.world.add_item("deep", "deep.txt", parent="pick", owner=BOB)
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["pick"]})
    await ws.sync()
    assert ws.records.records["pick"].parent_external_record_id is None, "Drive hides a parent Alice cannot open"

    ws.world.share("bob-parent", reader(ALICE))
    await ws.sync()

    parent = ws.records.records.get("bob-parent")
    assert parent is not None and not parent.is_placeholder and parent.record_name == "Bob's projects"
    assert ws.records.records["pick"].parent_external_record_id == "bob-parent"


async def test_a_full_sync_that_cannot_read_a_selected_folders_parent_keeps_it_and_the_path(ws: Workspace) -> None:
    ws.world.folder("bob-parent", "Bob's projects", parent="root-bob", owner=BOB)
    ws.world.folder("pick", "Picked", parent="bob-parent", owner=BOB)
    ws.world.add_item("deep", "deep.txt", parent="pick", owner=BOB)
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["pick"]})
    await ws.sync()
    assert not ws.records.records["bob-parent"].is_placeholder, "the sweep made the parent a real record"

    # A full sync from no sync points: the listing leaves the parent out (it is outside the filter), and the
    # sweep cannot read it again.
    ws.sync_points.sync_points.clear()
    ws.http.fail("GET", "/drive/v3/files/bob-parent", 500, "backendError")
    await ws.sync()

    assert "bob-parent" in ws.records.records, "kept as stored, not removed as gone"
    assert ws.records.records["pick"].parent_external_record_id == "bob-parent"
    assert {"Picked", "deep.txt"} <= ws.names()


async def test_a_selected_folders_parent_one_member_cannot_read_is_written_again_by_one_who_can(ws: Workspace) -> None:
    carol = "carol@example.com"
    ws.world.add_user(carol)
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "organizer"})
    ws.world.folder("team-parent", "Projects", parent="sd-1")
    ws.world.folder("pick", "Picked", parent="team-parent")
    ws.world.add_item("deep", "deep.txt", parent="pick")
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["pick"]})
    await ws.sync()
    assert not ws.records.records["team-parent"].is_placeholder

    ws.world.files["team-parent"].perms.append(reader(carol))
    # A full sync from no sync points; Alice's sweep (the first) cannot read the parent, Bob's can.
    ws.sync_points.sync_points.clear()
    ws.http.fail("GET", "/drive/v3/files/team-parent", 404, "notFound", when=lambda r: r.identity == ALICE)
    await ws.sync()

    assert (carol, "USER", "READ") in ws.grants("team-parent"), "written again by the member who can read it"
    assert ws.records.records["pick"].parent_external_record_id == "team-parent"


async def test_an_ancestor_above_one_already_written_is_still_read_by_a_member_who_can(ws: Workspace) -> None:
    carol = "carol@example.com"
    ws.world.add_user(carol)
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "organizer"})
    ws.world.folder("top", "Top", parent="sd-1")
    ws.world.folder("middle", "Middle", parent="top")
    ws.world.folder("pick", "Picked", parent="middle")
    ws.world.add_item("deep", "deep.txt", parent="pick")
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["pick"]})
    await ws.sync()
    assert not ws.records.records["top"].is_placeholder

    ws.world.files["top"].perms.append(reader(carol))
    # Alice's sweep writes Middle but cannot read Top; Bob's starts below Middle, which is already seen.
    ws.sync_points.sync_points.clear()
    ws.http.fail("GET", "/drive/v3/files/top", 404, "notFound", when=lambda r: r.identity == ALICE)
    await ws.sync()

    assert (carol, "USER", "READ") in ws.grants("top"), "Bob's sweep reads Top again"


async def test_a_domain_policy_refusal_of_a_permission_read_grants_nobody_and_is_read_again(ws: Workspace) -> None:
    ws.world.add_item("f", "x.txt", parent="root-alice", owner=ALICE, perms=[reader(BOB)])
    # The administrators disabled Drive apps: the app is refused everywhere, so nothing about this item is known.
    ws.http.fail("GET", "/drive/v3/files/f/permissions", 403, "domainPolicy")
    await ws.sync()
    assert "f" not in ws.records.records or not ws.records.perm_emails("f"), "no grant read from a refusal"
    assert ws.incomplete

    ws.http.clear_faults()
    await ws.sync()
    assert {ALICE, BOB} <= ws.records.perm_emails("f")


async def test_a_selected_shortcut_syncs_the_folder_it_points_to(ws: Workspace) -> None:
    ws.world.folder("pick", "Picked", parent="root-bob", owner=BOB)
    ws.world.add_item("deep", "deep.txt", parent="pick", owner=BOB)
    ws.world.add_item("elsewhere", "elsewhere.txt", parent="root-bob", owner=BOB)
    ws.world.add_shortcut("sc", "Link to Picked", parent="root-bob", owner=BOB, target_id="pick")
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["sc"]})

    await ws.sync()

    assert {"Picked", "deep.txt"} <= ws.names()
    assert "elsewhere.txt" not in ws.names()


async def test_a_shortcut_target_one_user_can_read_is_not_reused_for_another(ws: Workspace) -> None:
    # The filler pushes Alice's shortcut onto a second page, so her sync fetches the target.
    ws.world.add_item("target", "Target.txt", parent="root-alice", owner=ALICE)
    ws.world.add_item("filler", "filler.txt", parent="root-alice", owner=ALICE)
    ws.world.add_shortcut("sc-a", "Alice link", parent="root-alice", owner=ALICE, target_id="target")
    ws.world.add_shortcut("sc-b", "Bob link", parent="root-bob", owner=BOB, target_id="target")

    await ws.sync()

    assert "Target.txt" in ws.names()
    assert ws.records.perm_emails("target") == {ALICE}


async def test_a_folder_shortcut_into_a_shared_drive_the_user_is_not_in_lists_its_contents(ws: Workspace) -> None:
    ws.world.add_user("carol@example.com")
    ws.world.add_drive("sd-x", "Carol's team", {"carol@example.com": "organizer"})
    ws.world.folder("sd-x-dir", "Handbook", parent="sd-x", perms=[reader(BOB)])
    ws.world.add_item("sd-x-page", "chapter-1.txt", parent="sd-x-dir")
    ws.world.add_shortcut("sc", "Link", parent="root-bob", owner=BOB, target_id="sd-x-dir")

    await ws.sync()

    assert {"Handbook", "chapter-1.txt"} <= ws.names()
    assert reaches(ws, BOB, "sd-x-page")
    assert ws.user_checkpoint(BOB) is not None


async def test_an_incomplete_listing_of_a_folder_entering_scope_keeps_the_users_checkpoint(ws: Workspace) -> None:
    ws.world.folder("pick", "Picked", parent="root-alice", owner=ALICE)
    ws.world.folder("outside", "Outside", parent="root-alice", owner=ALICE)
    ws.world.add_item("inner", "inner.txt", parent="outside", owner=ALICE)
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["pick"]})
    await ws.sync()
    before = ws.user_checkpoint(ALICE)

    ws.world.move("outside", "pick")
    ws.world.incomplete_search_when = lambda r: (
        r.query.get("q", "").startswith("trashed=false") and "'outside' in parents" in r.query.get("q", "")
    )
    await ws.sync()
    assert ws.user_checkpoint(ALICE) == before

    ws.world.incomplete_search_when = None
    await ws.sync()
    assert "inner.txt" in ws.names()


async def test_an_incomplete_subfolder_expansion_fails_the_run_without_a_checkpoint(ws: Workspace) -> None:
    ws.world.folder("pick", "Picked", parent="root-alice", owner=ALICE)
    ws.world.folder("pick-sub", "Sub", parent="pick", owner=ALICE)
    ws.world.add_item("deep", "deep.txt", parent="pick-sub", owner=ALICE)
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["pick"]})
    ws.world.incomplete_search_when = lambda r: (
        r.query.get("q", "").startswith("mimeType=") and "'pick' in parents" in r.query.get("q", "")
    )

    with pytest.raises(GoogleDriveError):
        await ws.sync()
    assert ws.user_checkpoint(ALICE) is None

    ws.world.incomplete_search_when = None
    await ws.sync()
    assert "deep.txt" in ws.names()


async def test_a_transient_error_resolving_a_selected_folder_fails_the_run(ws: Workspace) -> None:
    ws.world.folder("pick", "Picked", parent="root-alice", owner=ALICE)
    ws.world.folder("pick-sub", "Sub", parent="pick", owner=ALICE)
    ws.world.add_item("deep", "deep.txt", parent="pick-sub", owner=ALICE)
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["pick"]})
    ws.http.fail("GET", "/drive/v3/files/pick", 503, "backendError", times=4)

    with pytest.raises(HttpError):
        await ws.sync()
    assert ws.user_checkpoint(ALICE) is None

    await ws.sync()
    assert "deep.txt" in ws.names()


@pytest.mark.parametrize("reason", ["dailyLimitExceeded", pytest.param(["insufficientFilePermissions", "dailyLimitExceeded"], id="refusal+dailyLimit")])
async def test_a_daily_quota_403_on_a_selected_folder_fails_the_run_instead_of_narrowing_it(ws: Workspace, reason: str | list[str]) -> None:
    ws.world.folder("pick", "Picked", parent="root-alice", owner=ALICE)
    ws.world.folder("pick-sub", "Sub", parent="pick", owner=ALICE)
    ws.world.add_item("deep", "deep.txt", parent="pick-sub", owner=ALICE)
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["pick"]})
    ws.http.fail("GET", "/drive/v3/files/pick", 403, reason, times=1)

    with pytest.raises(HttpError):
        await ws.sync()
    assert ws.user_checkpoint(ALICE) is None

    await ws.sync()
    assert "deep.txt" in ws.names()


async def test_a_daily_quota_error_walking_a_shared_folder_keeps_the_users_checkpoint(ws: Workspace) -> None:
    ws.world.add_user("carol@example.com")
    ws.world.add_drive("sd-x", "Carol's team", {"carol@example.com": "organizer"})
    ws.world.folder("sd-x-dir", "Handbook", parent="sd-x", perms=[reader(BOB)])
    ws.world.add_item("sd-x-page", "chapter-1.txt", parent="sd-x-dir")
    ws.http.fail("GET", "/drive/v3/files", 403, "dailyLimitExceeded", times=1,
                 when=lambda r: r.identity == BOB and "in parents" in r.query.get("q", ""))

    await ws.sync()
    assert ws.user_checkpoint(BOB) is None

    await ws.sync()
    assert "chapter-1.txt" in ws.names()


@pytest.mark.parametrize("reason", ["sharingRateLimitExceeded", "someReasonDriveAddsLater", None, pytest.param(["insufficientFilePermissions", "dailyLimitExceeded"], id="refusal+dailyLimit")])
async def test_a_403_walking_a_shared_folder_that_is_not_a_known_refusal_keeps_the_users_checkpoint(ws: Workspace, reason: Optional[str | list[str]]) -> None:
    ws.world.add_user("carol@example.com")
    ws.world.add_drive("sd-x", "Carol's team", {"carol@example.com": "organizer"})
    ws.world.folder("sd-x-dir", "Handbook", parent="sd-x", perms=[reader(BOB)])
    ws.world.add_item("sd-x-page", "chapter-1.txt", parent="sd-x-dir")
    ws.http.fail("GET", "/drive/v3/files", 403, reason, times=1,
                 when=lambda r: r.identity == BOB and "in parents" in r.query.get("q", ""))

    await ws.sync()
    assert ws.user_checkpoint(BOB) is None

    await ws.sync()
    assert "chapter-1.txt" in ws.names()


async def test_a_shared_folder_whose_access_was_refused_mid_walk_is_skipped_for_that_user(ws: Workspace) -> None:
    ws.world.add_user("carol@example.com")
    ws.world.add_drive("sd-x", "Carol's team", {"carol@example.com": "organizer"})
    ws.world.folder("sd-x-dir", "Handbook", parent="sd-x", perms=[reader(BOB)])
    ws.world.add_item("sd-x-page", "chapter-1.txt", parent="sd-x-dir")
    ws.http.fail("GET", "/drive/v3/files", 403, "insufficientFilePermissions",
                 when=lambda r: r.identity == BOB and "in parents" in r.query.get("q", ""))

    await ws.sync()

    assert "Handbook" in ws.names()
    assert "chapter-1.txt" not in ws.names()
    assert ws.user_checkpoint(BOB) is not None


def bob_shared_folder(ws: Workspace) -> None:
    ws.world.add_user("carol@example.com")
    ws.world.add_drive("sd-x", "Carol's team", {"carol@example.com": "organizer"})
    ws.world.folder("sd-x-dir", "Handbook", parent="sd-x", perms=[reader(BOB)])
    ws.world.add_item("sd-x-page", "chapter-1.txt", parent="sd-x-dir")
    ws.world.add_item("b1", "bob.txt", parent="root-bob", owner=BOB)
    ws.world.add_item("a1", "alice.txt", parent="root-alice", owner=ALICE)


def bob_walking(folder_id: str) -> Callable[[ApiRequest], bool]:
    return lambda r: r.identity == BOB and f"'{folder_id}' in parents" in r.query.get("q", "")


def user_sync_point(ws: Workspace, email: str) -> dict[str, Any]:
    return ws.sync_points.value(f"/users/{ws.world.users[email].user_id}") or {}


@pytest.mark.parametrize("reason", ["someReasonDriveAddsLater", None])
async def test_a_shared_folder_refused_without_a_known_reason_is_skipped_for_that_user_on_the_fifth_run(
    ws: Workspace, caplog: pytest.LogCaptureFixture, reason: str | None
) -> None:
    bob_shared_folder(ws)
    ws.http.fail("GET", "/drive/v3/files", 403, reason, when=bob_walking("sd-x-dir"))

    for _ in range(4):
        await ws.sync()
        assert ws.user_checkpoint(BOB) is None
    assert ws.user_checkpoint(ALICE) is not None

    await ws.sync()

    assert ws.user_checkpoint(BOB) is not None
    assert {"alice.txt", "bob.txt", "Handbook"} <= ws.names()
    assert "chapter-1.txt" not in ws.names()
    stored = user_sync_point(ws, BOB)
    assert stored["skippedSharedFolders"] == ["sd-x-dir"]
    assert stored["heldSharedFolders"] == []
    assert "Skipping the contents of shared folder sd-x-dir" in caplog.text

    ws.world.rename("b1", "bob-renamed.txt")
    await ws.sync()
    assert "bob-renamed.txt" in ws.names(), "bob's change feed runs once his checkpoint is saved"


async def test_two_shared_folders_refused_without_a_known_reason_use_their_five_runs_together(ws: Workspace) -> None:
    bob_shared_folder(ws)
    ws.world.folder("sd-x-dir-2", "Policies", parent="sd-x", perms=[reader(BOB)])
    ws.world.add_item("sd-x-page-2", "policy-1.txt", parent="sd-x-dir-2")
    for folder_id in ("sd-x-dir", "sd-x-dir-2"):
        ws.http.fail("GET", "/drive/v3/files", 403, "someReasonDriveAddsLater", when=bob_walking(folder_id))

    runs = 0
    while ws.user_checkpoint(BOB) is None and runs < 30:
        await ws.sync()
        runs += 1

    assert runs == 5
    stored = user_sync_point(ws, BOB)
    assert stored["skippedSharedFolders"] == ["sd-x-dir", "sd-x-dir-2"]
    assert stored["heldSharedFolders"] == []
    assert {"Handbook", "Policies", "bob.txt"} <= ws.names()


async def test_a_shared_folder_that_recovers_on_the_third_run_is_synced_for_that_user_and_its_count_cleared(ws: Workspace) -> None:
    bob_shared_folder(ws)
    ws.http.fail("GET", "/drive/v3/files", 403, "someReasonDriveAddsLater", times=2, when=bob_walking("sd-x-dir"))

    for _ in range(2):
        await ws.sync()
    assert user_sync_point(ws, BOB)["heldSharedFolders"] == ["sd-x-dir:2"]

    await ws.sync()

    assert "chapter-1.txt" in ws.names()
    assert ws.user_checkpoint(BOB) is not None
    assert user_sync_point(ws, BOB)["heldSharedFolders"] == []


def two_selected_folders(ws: Workspace) -> None:
    ws.world.folder("pick", "Picked", parent="root-alice", owner=ALICE)
    ws.world.folder("pick-sub", "Sub", parent="pick", owner=ALICE)
    ws.world.add_item("deep", "deep.txt", parent="pick-sub", owner=ALICE)
    ws.world.folder("other", "Other", parent="root-bob", owner=BOB)
    ws.world.folder("other-sub", "Other sub", parent="other", owner=BOB)
    ws.world.add_item("other-deep", "other-deep.txt", parent="other-sub", owner=BOB)
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["pick", "other"]})


def folder_filter_runs(ws: Workspace) -> list[str] | None:
    return (ws.sync_points.value("/folder_filter") or {}).get("heldFilterFolders")


@pytest.mark.parametrize("reason", ["someReasonDriveAddsLater", None])
async def test_a_selected_folder_refused_without_a_known_reason_is_left_out_for_everyone_on_the_fifth_run(
    ws: Workspace, caplog: pytest.LogCaptureFixture, reason: str | None
) -> None:
    two_selected_folders(ws)
    ws.http.fail("GET", "/drive/v3/files/pick", 403, reason)

    for _ in range(4):
        with pytest.raises(HttpError):
            await ws.sync()
        assert ws.user_checkpoint(ALICE) is None
        assert ws.user_checkpoint(BOB) is None

    await ws.sync()

    assert ws.user_checkpoint(ALICE) is not None
    assert ws.user_checkpoint(BOB) is not None
    assert {"Other", "Other sub", "other-deep.txt"} <= ws.names()
    assert "deep.txt" not in ws.names()
    assert folder_filter_runs(ws) == ["pick:5"]
    assert "Leaving folder pick out of the folder filter" in caplog.text

    await ws.sync()
    assert folder_filter_runs(ws) == ["pick:5"], "a folder already given up on does not fail later runs"


async def test_a_selected_folder_that_recovers_on_the_third_run_is_synced_and_its_count_cleared(ws: Workspace) -> None:
    two_selected_folders(ws)
    refusing = {"on": True}
    ws.http.fail("GET", "/drive/v3/files/pick", 403, "someReasonDriveAddsLater", when=lambda r: refusing["on"])

    for _ in range(2):
        with pytest.raises(HttpError):
            await ws.sync()
    assert folder_filter_runs(ws) == ["pick:2"]

    refusing["on"] = False
    await ws.sync()

    assert {"deep.txt", "other-deep.txt"} <= ws.names()
    assert folder_filter_runs(ws) == []


async def test_a_selected_folder_one_user_is_refused_without_a_reason_is_expanded_through_another(ws: Workspace) -> None:
    ws.world.folder("pick", "Picked", parent="root-bob", owner=BOB)
    ws.world.folder("pick-sub", "Sub", parent="pick", owner=BOB)
    ws.world.add_item("deep", "deep.txt", parent="pick-sub", owner=BOB)
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["pick"]})
    ws.http.fail("GET", "/drive/v3/files/pick", 403, "someReasonDriveAddsLater", when=lambda r: r.identity == ALICE)

    await ws.sync()

    assert "deep.txt" in ws.names()
    assert folder_filter_runs(ws) is None


async def test_a_selected_folder_every_user_is_refused_is_left_out_without_failing_the_run(ws: Workspace) -> None:
    two_selected_folders(ws)
    ws.http.fail("GET", "/drive/v3/files/pick", 403, "insufficientFilePermissions")

    await ws.sync()

    assert "other-deep.txt" in ws.names()
    assert "deep.txt" not in ws.names()
    assert ws.user_checkpoint(ALICE) is not None
    assert folder_filter_runs(ws) is None


# --- narrowing the sync filters -----------------------------------------------


def narrow(ws: Workspace, **sync_values: object) -> None:
    """Save new sync filters the way the app does: saving clears every sync point."""
    ws.filters(**sync_values)
    ws.sync_points.sync_points.clear()


def selected_tree(ws: Workspace) -> None:
    ws.world.folder("top", "Top", parent="root-alice", owner=ALICE)
    ws.world.folder("main", "Main", parent="top", owner=ALICE)
    ws.world.add_item("keep", "keep.txt", parent="main", owner=ALICE)
    ws.world.folder("other", "Other", parent="top", owner=ALICE)
    ws.world.folder("other-sub", "Other sub", parent="other", owner=ALICE)
    ws.world.add_item("drop", "drop.txt", parent="other-sub", owner=ALICE)
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["top"]})



async def test_a_selected_folder_id_no_user_can_find_is_reported_to_the_admins(ws: Workspace) -> None:
    ws.world.folder("pick", "Picked", parent="root-bob", owner=BOB)
    ws.world.add_item("deep", "deep.txt", parent="pick", owner=BOB)
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["pick", "no-such-folder"]})
    notices: list[dict[str, Any]] = []

    async def notify(**kwargs: object) -> None:
        notices.append(kwargs)

    (await ws.connector_()).notify = notify
    await ws.sync()

    assert "deep.txt" in ws.names()
    assert [n["title"].split(": ", 1)[1] for n in notices] == ["some selected folders cannot be opened"]
    assert notices[0]["message"].startswith("1 folder in this connector's folder filter cannot be found")


async def test_selected_folders_no_user_could_be_asked_about_are_not_reported_missing(ws: Workspace) -> None:
    ws.world.folder("pick", "Picked", parent="root-bob", owner=BOB)
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["pick", "no-such-folder"]})
    notices: list[dict[str, Any]] = []

    async def notify(**kwargs: object) -> None:
        notices.append(kwargs)

    async def cannot_impersonate(user: object) -> None:
        raise RuntimeError("impersonation failed")

    connector = await ws.connector_()
    connector.notify = notify
    connector._build_user_drive_data_source = cannot_impersonate
    with contextlib.suppress(Exception):
        await ws.sync()

    assert not [n for n in notices if "selected folders" in n["title"]]


async def test_a_selected_folder_left_out_after_unrecognised_403s_is_reported(ws: Workspace) -> None:
    two_selected_folders(ws)
    ws.http.fail("GET", "/drive/v3/files/pick", 403, "someReasonDriveAddsLater")
    for _ in range(4):
        with pytest.raises(HttpError):
            await ws.sync()
    notices: list[dict[str, Any]] = []

    async def notify(**kwargs: object) -> None:
        notices.append(kwargs)

    (await ws.connector_()).notify = notify
    await ws.sync()

    assert [n["title"].split(": ", 1)[1] for n in notices] == ["some selected folders cannot be opened"]
    assert notices[0]["message"].startswith("1 folder in")

async def test_narrowing_the_folder_filter_removes_what_it_leaves_out(ws: Workspace) -> None:
    selected_tree(ws)
    await ws.sync()
    assert {"Top", "Main", "keep.txt", "Other", "Other sub", "drop.txt"} <= ws.names()
    drop_id = ws.records.records["drop"].id

    narrow(ws, folder_ids={"operator": "in", "type": "list", "value": ["main"]})
    await ws.sync()

    assert {"Main", "keep.txt"} <= ws.names()
    assert "Top" in ws.names(), "the folder above a selected one is kept, so the tree still leads to it"
    assert not {"Other", "Other sub", "drop.txt"} & ws.names()
    assert drop_id in ws.records.deleted


async def test_narrowing_the_extension_filter_removes_the_excluded_files(ws: Workspace) -> None:
    ws.world.add_item("t1", "notes.txt", parent="root-alice", owner=ALICE)
    ws.world.add_item("p1", "report.pdf", parent="root-alice", owner=ALICE)
    await ws.sync()

    narrow(ws, file_extensions={"operator": "in", "type": "multiselect", "value": ["txt"]})
    await ws.sync()

    assert ws.names() == {"notes.txt"}


async def test_narrowing_the_filters_removes_a_trashed_file_they_now_leave_out(ws: Workspace) -> None:
    ws.world.add_item("t1", "notes.txt", parent="root-alice", owner=ALICE)
    ws.world.add_item("p1", "report.pdf", parent="root-alice", owner=ALICE)
    await ws.sync()
    ws.records.records["p1"].is_deleted = True
    trashed_id = ws.records.records["p1"].id

    narrow(ws, file_extensions={"operator": "in", "type": "multiselect", "value": ["txt"]})
    await ws.sync()

    assert trashed_id in ws.records.deleted, "the filter cleanup must see trashed records, or this one stays forever"
    assert ws.names() == {"notes.txt"}


async def test_a_file_whose_name_has_no_extension_is_checked_by_its_stored_one(ws: Workspace) -> None:
    ws.world.add_item("q1", "Quarterly Report", parent="root-alice", owner=ALICE)
    ws.world.files["q1"].meta["fileExtension"] = "pdf"
    ws.world.add_item("t1", "notes.txt", parent="root-alice", owner=ALICE)
    await ws.sync()

    narrow(ws, file_extensions={"operator": "in", "type": "multiselect", "value": ["pdf"]})
    await ws.sync()

    assert ws.names() == {"Quarterly Report"}


def deep_selected_folder(ws: Workspace, top_parent: str, **owner: str) -> None:
    ws.world.folder("new", "New folder", parent=top_parent, **owner)
    ws.world.folder("nested", "nested folder 2", parent="new", **owner)
    ws.world.folder("pick", "test", parent="nested", **owner)
    ws.world.folder("sub-1", "subfolder 1", parent="pick", **owner)
    ws.world.add_item("deep", "deep.txt", parent="sub-1", **owner)
    ws.world.add_item("mine", "mine.txt", parent="root-alice", owner=ALICE)
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["pick"]})


async def assert_full_resync_keeps_the_path_to_the_selected_folder(ws: Workspace, group_id: str) -> None:
    await ws.sync()
    assert {"New folder", "nested folder 2", "test"} <= ws.names()

    ws.sync_points.sync_points.clear()
    await ws.sync()

    assert {"New folder", "nested folder 2", "test", "subfolder 1", "deep.txt"} <= ws.names()
    assert ws.records.deleted == []
    assert ws.records.records["pick"].parent_external_record_id == "nested"
    assert ws.records.records["nested"].parent_external_record_id == "new"
    assert {ws.records.records[i].external_record_group_id for i in ("new", "nested")} == {group_id}


async def test_a_full_resync_keeps_the_folders_above_a_selected_my_drive_folder(ws: Workspace) -> None:
    deep_selected_folder(ws, "root-alice", owner=ALICE)

    await assert_full_resync_keeps_the_path_to_the_selected_folder(ws, "root-alice")


async def test_a_full_resync_keeps_the_folders_above_a_selected_shared_drive_folder(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Engineering", {ALICE: "organizer"})
    deep_selected_folder(ws, "sd-1")

    await assert_full_resync_keeps_the_path_to_the_selected_folder(ws, "sd-1")


async def test_filters_that_did_not_change_remove_nothing_on_later_syncs(ws: Workspace) -> None:
    selected_tree(ws)
    await ws.sync()
    await ws.sync()

    assert {"keep.txt", "drop.txt"} <= ws.names()
    assert ws.records.deleted == []


async def test_a_selected_folder_nobody_can_list_holds_back_the_removal(ws: Workspace) -> None:
    selected_tree(ws)
    await ws.sync()

    ws.world.files["main"].meta["capabilities"]["canListChildren"] = False
    narrow(ws, folder_ids={"operator": "in", "type": "list", "value": ["main"]})
    await ws.sync()

    assert {"keep.txt", "drop.txt"} <= ws.names()
    assert ws.records.deleted == []

    ws.world.files["main"].meta["capabilities"]["canListChildren"] = True
    await ws.sync()

    assert "keep.txt" in ws.names()
    assert "drop.txt" not in ws.names()


async def test_a_selected_folder_nobody_can_list_keeps_its_subtree_out_of_stale_cleanup(ws: Workspace) -> None:
    # Enough files are seen that the unlisted subtree stays under the half-corpus limit.
    ws.world.folder("main", "Main", parent="root-alice", owner=ALICE)
    for n in range(4):
        ws.world.add_item(f"keep-{n}", f"keep-{n}.txt", parent="main", owner=ALICE)
    ws.world.folder("main-sub", "Main sub", parent="main", owner=ALICE)
    ws.world.add_item("deep", "deep.txt", parent="main-sub", owner=ALICE)
    ws.filters(folder_ids={"operator": "in", "type": "list", "value": ["main"]})
    await ws.sync()
    assert "deep.txt" in ws.names()

    ws.world.files["main"].meta["capabilities"]["canListChildren"] = False
    narrow(ws, folder_ids={"operator": "in", "type": "list", "value": ["main"]})
    await ws.sync()

    assert "deep.txt" in ws.names()
    assert ws.records.deleted == []


async def test_a_failed_record_listing_removes_nothing_and_is_retried(ws: Workspace) -> None:
    selected_tree(ws)
    await ws.sync()

    narrow(ws, folder_ids={"operator": "in", "type": "list", "value": ["main"]})
    ws.records.fail_record_listing = True
    await ws.sync()

    assert "drop.txt" in ws.names()
    assert ws.records.deleted == []

    ws.records.fail_record_listing = False
    await ws.sync()

    assert "drop.txt" not in ws.names()
    assert "keep.txt" in ws.names()


async def test_a_file_trashed_before_the_filters_were_saved_is_removed_by_the_full_sync(ws: Workspace) -> None:
    ws.world.add_item("a1", "binned.txt", parent="root-alice", owner=ALICE)
    ws.world.add_item("a2", "keep.txt", parent="root-alice", owner=ALICE)
    await ws.sync()

    ws.world.trash("a1")
    narrow(ws, file_extensions={"operator": "in", "type": "multiselect", "value": ["txt"]})
    await ws.sync()

    assert ws.names() == {"keep.txt"}


async def test_a_removal_that_fails_to_save_is_retried_next_sync(ws: Workspace) -> None:
    selected_tree(ws)
    await ws.sync()

    narrow(ws, folder_ids={"operator": "in", "type": "list", "value": ["main"]})
    ws.records.fail_writes_for.add("drop")
    await ws.sync()

    assert "drop.txt" in ws.names()

    ws.records.fail_writes_for.discard("drop")
    await ws.sync()

    assert "drop.txt" not in ws.names()
    assert {"Main", "keep.txt"} <= ws.names()


# --- streaming and reindex ----------------------------------------------------


async def _body(response: StreamingResponse) -> bytes:
    return b"".join([chunk async for chunk in response.body_iterator])


async def test_streaming_uses_the_requesting_user_and_falls_back_past_refused_delegation(ws: Workspace) -> None:
    ws.world.add_item("shared", "plan.txt", parent="root-alice", owner=ALICE, perms=[reader(BOB)], content=b"secret plan")
    await ws.sync()
    connector = await ws.connector_()
    record = ws.records.records["shared"]

    response = await connector.stream_record(record, user_id="u-bob")
    assert await _body(response) == b"secret plan"
    assert ws.http.requests[-1].identity == BOB

    ws.http.refused_subjects.add(ALICE)
    response = await connector.stream_record(record)
    assert await _body(response) == b"secret plan"
    assert ws.http.requests[-1].identity == BOB


async def test_streaming_as_a_user_without_access_does_not_fall_back_to_someone_else(ws: Workspace) -> None:
    ws.world.add_item("private", "diary.txt", parent="root-alice", owner=ALICE)
    await ws.sync()
    connector = await ws.connector_()

    with pytest.raises(Exception) as raised:
        await connector.stream_record(ws.records.records["private"], user_id="u-bob")

    assert getattr(raised.value, "status_code", None) == 404
    assert {r.identity for r in ws.http.calls("GET", "/drive/v3/files/private")} == {BOB}


async def test_reindex_reads_the_file_as_a_user_who_can_see_it(ws: Workspace) -> None:
    ws.world.folder("dir", "Docs", parent="root-alice", owner=ALICE)
    ws.world.add_item("a2", "old.txt", parent="dir", owner=ALICE)
    await ws.sync()
    ws.world.rename("a2", "renamed.txt")
    connector = await ws.connector_()
    before = len(ws.http.requests)

    await connector.reindex_records([ws.records.records["a2"]])

    assert ws.records.records["a2"].record_name == "renamed.txt"
    assert {r.identity for r in ws.http.requests[before:] if r.path.startswith("/drive/")} == {ALICE}


async def test_reindex_of_an_unchanged_indexed_file_asks_for_a_reindex(ws: Workspace) -> None:
    ws.world.folder("dir", "Docs", parent="root-alice", owner=ALICE)
    ws.world.add_item("a1", "same.txt", parent="dir", owner=ALICE)
    await ws.sync()
    connector = await ws.connector_()

    await connector.reindex_records([ws.records.records["a1"]])

    assert [r.external_record_id for r in ws.records.reindexed] == ["a1"]


# --- shared drive restrictions ------------------------------------------------

CAROL = "carol@example.com"
MEMBERS_ONLY = {"driveMembersOnly": True}
DOMAIN_ONLY = {"domainUsersOnly": True}


def restricted_drive(ws: Workspace, restrictions: Optional[dict[str, bool]] = None) -> None:
    """A drive whose members are Alice and the eng group (Bob); one item is shared with Bob (a member through the
    group), a person of the domain outside the drive, an outsider, the member group and a group that is not."""
    ws.world.add_user(CAROL)
    ws.world.add_group("eng@example.com", [BOB])
    ws.world.add_group("other@example.com", [CAROL])
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", "eng@example.com": "reader"}, restrictions)
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[
        {"type": "user", "role": "writer", "emailAddress": BOB}, reader(CAROL), reader(PARTNER),
        {"type": "group", "role": "reader", "emailAddress": "eng@example.com"},
        {"type": "group", "role": "reader", "emailAddress": "other@example.com"},
    ])


def f1_people(ws: Workspace) -> set[str]:
    return {who for who, _, _ in ws.grants("f1")}


EVERYONE = {BOB, CAROL, PARTNER, "eng@example.com", "other@example.com"}
MEMBERS = {BOB, "eng@example.com"}


async def test_a_drive_without_restrictions_keeps_every_share(ws: Workspace) -> None:
    restricted_drive(ws)
    await ws.sync()
    assert f1_people(ws) == EVERYONE


async def test_members_only_keeps_the_members_and_drops_every_other_share(ws: Workspace) -> None:
    restricted_drive(ws, MEMBERS_ONLY)
    await ws.sync()
    assert f1_people(ws) == MEMBERS
    assert ws.incomplete is False


async def test_members_only_drops_a_non_member_who_is_shared_with_on_a_shared_with_me_link(ws: Workspace) -> None:
    restricted_drive(ws, MEMBERS_ONLY)
    await ws.sync()
    assert "0S:carol@example.com" not in ws.records.records["f1"].shared_with_me_record_group_ids
    assert "0S:bob@example.com" in ws.records.records["f1"].shared_with_me_record_group_ids


async def test_domain_only_keeps_people_of_the_domain_and_drops_the_outsider(ws: Workspace) -> None:
    restricted_drive(ws, DOMAIN_ONLY)
    await ws.sync()
    assert f1_people(ws) == EVERYONE - {PARTNER}


async def test_domain_only_drops_an_outside_member_of_the_drive_itself(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", PARTNER: "reader"}, DOMAIN_ONLY)
    await ws.sync()
    assert {p.email for p in ws.records.record_group_permissions["sd-1"]} == {ALICE}


async def test_both_restrictions_together_leave_the_members_of_the_domain(ws: Workspace) -> None:
    restricted_drive(ws, {**MEMBERS_ONLY, **DOMAIN_ONLY})
    await ws.sync()
    assert f1_people(ws) == MEMBERS


async def test_a_restriction_turned_on_between_syncs_cuts_shares_nobody_changed_and_turning_it_off_restores_them(
    ws: Workspace,
) -> None:
    restricted_drive(ws)
    await ws.sync()
    assert f1_people(ws) == EVERYONE

    ws.world.drives["sd-1"]["restrictions"] = {**MEMBERS_ONLY, **DOMAIN_ONLY}
    await ws.sync()
    assert f1_people(ws) == MEMBERS

    ws.world.drives["sd-1"]["restrictions"] = {}
    await ws.sync()
    assert f1_people(ws) == EVERYONE


async def test_a_restriction_that_does_not_change_does_not_relist_the_drive(ws: Workspace) -> None:
    restricted_drive(ws, MEMBERS_ONLY)
    await ws.sync()
    await ws.sync()
    assert f1_people(ws) == MEMBERS
    assert len([k for k, w in ws.sync_points.writes if "shared_drive_restrictions_sd-1" in k and "driveMembersOnly" in w]) == 1


@pytest.mark.parametrize(("truth", "people"), [(MEMBERS_ONLY, MEMBERS), (None, EVERYONE)])
async def test_restrictions_left_out_of_the_listing_are_asked_for_directly(
    ws: Workspace, truth: Optional[dict[str, bool]], people: set[str]
) -> None:
    restricted_drive(ws, truth)
    ws.world.restrictions_unlisted = True
    await ws.sync()
    assert f1_people(ws) == people
    assert ws.incomplete is False


async def test_restrictions_that_cannot_be_read_fail_closed_and_keep_the_stored_grants(ws: Workspace) -> None:
    restricted_drive(ws)
    await ws.sync()
    assert f1_people(ws) == EVERYONE

    ws.world.drives["sd-1"]["restrictions"] = MEMBERS_ONLY
    ws.world.restrictions_unlisted = True
    ws.world.restrictions_unreadable = True
    ws.world.share("f1", reader("late@example.com"))
    await ws.sync()

    assert ws.incomplete is True
    assert f1_people(ws) == EVERYONE  # not widened (no late share), not cut: the item is read again next run

    ws.world.restrictions_unlisted = False
    ws.world.restrictions_unreadable = False
    await ws.sync()
    assert ws.incomplete is False
    assert f1_people(ws) == MEMBERS


def all_grants(ws: Workspace) -> dict[str, set[tuple[Optional[str], str, str]]]:
    groups = {
        f"group:{k}": {(p.email or p.external_id, p.entity_type.name, p.type.name) for p in v}
        for k, v in ws.records.record_group_permissions.items()
    }
    return {**{k: ws.grants(k) for k in ws.records.permissions}, **groups}


def restrictions_left_out(ws: Workspace, left_out: bool) -> None:
    ws.world.restrictions_unlisted = ws.world.restrictions_omitted = left_out


@pytest.mark.parametrize(("truth", "healed"), [(None, EVERYONE), (MEMBERS_ONLY, MEMBERS)])
async def test_a_new_drive_answering_without_restrictions_is_read_as_restricted_until_an_answer_has_them(
    ws: Workspace, truth: Optional[dict[str, bool]], healed: set[str]
) -> None:
    restricted_drive(ws, truth)
    restrictions_left_out(ws, True)
    await ws.sync()

    assert ws.incomplete is True
    assert f1_people(ws) == MEMBERS  # no share beyond what members-only and domain-only both allow
    restriction_writes = [w for k, w in ws.sync_points.writes if "shared_drive_restrictions_sd-1" in k]
    assert restriction_writes and not [w for w in restriction_writes if "driveMembersOnly" in w or "domainUsersOnly" in w]

    restrictions_left_out(ws, False)
    await ws.sync()
    assert ws.incomplete is False
    assert f1_people(ws) == healed


async def test_an_unrestricted_drive_read_as_restricted_for_one_run_gets_every_grant_back(ws: Workspace) -> None:
    restricted_drive(ws)
    await ws.sync()
    before = all_grants(ws)

    restrictions_left_out(ws, True)
    ws.world.share("f1", reader("late@example.com"))
    await ws.sync()
    assert ws.incomplete is True
    assert f1_people(ws) == MEMBERS  # read again under the assumed restrictions

    restrictions_left_out(ws, False)
    await ws.sync()
    assert ws.incomplete is False
    assert all_grants(ws) == {**before, "f1": before["f1"] | {("late@example.com", "USER", "READ")}}


async def test_a_file_shared_out_of_a_drive_with_no_synced_member_gets_its_grant_back(ws: Workspace) -> None:
    # Only Bob's own listing (files shared with him) reaches this file, and his checkpoint moves on after the run.
    ws.world.add_drive("sd-2", "Outside", {PARTNER: "organizer"})
    ws.world.add_item("g1", "memo.txt", parent="sd-2", perms=[BOB_WRITES])
    restrictions_left_out(ws, True)
    await ws.sync()
    assert BOB not in {who for who, _, _ in ws.grants("g1")}

    restrictions_left_out(ws, False)
    await ws.sync()
    assert BOB in {who for who, _, _ in ws.grants("g1")}


async def stored_as_unrestricted(ws: Workspace) -> None:
    """sd-1 (members Alice and eng) and sd-2 (no synced member; g1 shared with Bob), both with unrestricted flags
    stored: each was members-only, then lifted."""
    restricted_drive(ws, MEMBERS_ONLY)
    ws.world.add_drive("sd-2", "Outside", {PARTNER: "organizer"}, MEMBERS_ONLY)
    ws.world.add_item("g1", "memo.txt", parent="sd-2", perms=[BOB_WRITES])
    await ws.sync()
    for drive in ("sd-1", "sd-2"):
        ws.world.drives[drive]["restrictions"] = {}
    await ws.sync()
    assert f1_people(ws) == EVERYONE and BOB in g1_people(ws)
    assert ws.sync_points.value("shared_drive_restrictions_sd-1")["driveMembersOnly"] is False


async def test_stored_unrestricted_flags_are_not_trusted_when_a_tightened_drive_answers_without_them(
    ws: Workspace,
) -> None:
    await stored_as_unrestricted(ws)
    for drive in ("sd-1", "sd-2"):
        ws.world.drives[drive]["restrictions"] = MEMBERS_ONLY
    restrictions_left_out(ws, True)
    await ws.sync()

    # Neither file changed, so no feed reports them: the stored, looser flags must not keep their outsiders.
    assert ws.incomplete is True
    assert f1_people(ws) == MEMBERS and BOB not in g1_people(ws)
    restrictions_left_out(ws, False)
    await ws.sync()
    assert f1_people(ws) == MEMBERS and BOB not in g1_people(ws)


async def test_a_drive_stored_as_unrestricted_answering_without_restrictions_heals_fully(ws: Workspace) -> None:
    await stored_as_unrestricted(ws)
    before = all_grants(ws)

    restrictions_left_out(ws, True)
    ws.world.share("f1", reader("late@example.com"))
    ws.world.share("g1", reader("erin@partner.org"))  # g1 is read again, through Bob's feed only
    await ws.sync()
    assert ws.incomplete is True
    assert f1_people(ws) == MEMBERS and BOB not in g1_people(ws)  # one run under the assumed limits
    assert ws.sync_points.value("shared_drive_restrictions_sd-1")["driveMembersOnly"] is False  # left as stored

    await ws.sync()  # still left out: the mark is kept and the drive is not read again
    assert ws.sync_points.value("shared_drive_restrictions_sd-1")["assumed"] is True

    restrictions_left_out(ws, False)
    await ws.sync()
    assert ws.incomplete is False
    assert ws.sync_points.value("shared_drive_restrictions_sd-1")["assumed"] is False
    assert all_grants(ws) == {
        **before,
        "f1": before["f1"] | {("late@example.com", "USER", "READ")},
        "g1": before["g1"] | {("erin@partner.org", "USER", "READ")},
    }


# A writer reads the item's sharing; a reader is answered an empty list and synced with their own grant only.
BOB_WRITES = {"type": "user", "role": "writer", "emailAddress": BOB}


def g1_people(ws: Workspace) -> set[str]:
    return {who for who, _, _ in ws.grants("g1")}


@pytest.mark.parametrize(("limit", "outsider"), [(MEMBERS_ONLY, BOB), (DOMAIN_ONLY, "erin@partner.org")])
async def test_a_file_shared_out_of_a_drive_with_no_synced_member_comes_back_when_its_limit_is_lifted(
    ws: Workspace, limit: dict[str, bool], outsider: str
) -> None:
    # Only Bob's own listing (files shared with him) reaches this file; lifting the limit changes nothing in his feed.
    ws.world.add_drive("sd-2", "Outside", {PARTNER: "organizer"}, limit)
    ws.world.add_item("g1", "memo.txt", parent="sd-2", perms=[BOB_WRITES, reader("erin@partner.org")])
    await ws.sync()
    assert outsider not in g1_people(ws)

    ws.world.drives["sd-2"]["restrictions"] = {}
    await ws.sync()
    assert ws.incomplete is False
    assert {BOB, "erin@partner.org"} <= g1_people(ws)


async def test_a_file_shared_out_of_a_drive_with_no_synced_member_is_cut_when_a_limit_is_set(ws: Workspace) -> None:
    ws.world.add_drive("sd-2", "Outside", {PARTNER: "organizer"})
    ws.world.add_item("g1", "memo.txt", parent="sd-2", perms=[BOB_WRITES])
    await ws.sync()
    assert BOB in g1_people(ws)

    ws.world.drives["sd-2"]["restrictions"] = MEMBERS_ONLY
    await ws.sync()
    assert BOB not in g1_people(ws)


class Crash(BaseException):
    """The process stops here: no handler in the connector catches it."""


async def restart(ws: Workspace) -> None:
    """A new connector object over the same graph and sync points: nothing in memory survives."""
    old, ws.connector = ws.connector, None
    with contextlib.suppress(Exception):
        await old.cleanup()


def crash_on_write(ws: Workspace, key_suffix: str, data: dict[str, Any]) -> None:
    """The next write of `data` to the sync point ending in `key_suffix` never happens: the process stops first."""
    real = ws.sync_points.update_sync_point

    async def update(key: str, written: dict[str, Any]) -> None:
        if key.endswith(key_suffix) and data.items() <= written.items():
            ws.sync_points.update_sync_point = real
            raise Crash
        await real(key, written)

    ws.sync_points.update_sync_point = update


def crash_on_reset(ws: Workspace, key_suffix: str) -> None:
    """The next reset of the token ending in `key_suffix` never happens: the process stops first."""
    real = ws.sync_points.delete_sync_point

    async def delete(key: str) -> None:
        if key.endswith(key_suffix):
            ws.sync_points.delete_sync_point = real
            raise Crash
        await real(key)

    ws.sync_points.delete_sync_point = delete


async def crash_in_bobs_shared_read(ws: Workspace) -> None:
    """Bob's shared-with-me read stops after it has written its items, before it finishes."""
    connector = await ws.connector_()
    real = connector._process_shared_with_me_items

    async def process(**kwargs: object) -> tuple[list, int, int]:
        out = await real(**kwargs)
        if getattr(kwargs["user"], "email", None) == BOB:
            raise Crash
        return out

    connector._process_shared_with_me_items = process


def bob_checkpoint(ws: Workspace) -> dict[str, Any]:
    return ws.sync_points.value(f"/users/{ws.world.users[BOB].user_id}") or {}


async def tightened_and_left_out(ws: Workspace) -> dict[str, set[tuple[Optional[str], str, str]]]:
    """Both drives stored as unrestricted, then made members-only at the source, which answers without restrictions.
    Returns the grants before, which the drives get back once they are unrestricted again."""
    await stored_as_unrestricted(ws)
    before = all_grants(ws)
    for drive in ("sd-1", "sd-2"):
        ws.world.drives[drive]["restrictions"] = MEMBERS_ONLY
    restrictions_left_out(ws, True)
    return before


async def lifted_with_the_object(ws: Workspace, before: dict[str, set[tuple[Optional[str], str, str]]]) -> None:
    for drive in ("sd-1", "sd-2"):
        ws.world.drives[drive]["restrictions"] = {}
    restrictions_left_out(ws, False)
    await ws.sync()
    assert ws.incomplete is False
    assert ws.sync_points.value("shared_drive_restrictions_sd-1")["assumed"] is False
    assert bob_checkpoint(ws).get("reseed_shared_with_me") is not True
    assert all_grants(ws) == before


@pytest.mark.parametrize("stop", ["at the first token reset", "after the resets, before the mark"])
async def test_a_restart_between_the_token_reset_and_the_mark_reads_the_drive_again_under_the_assumed_limits(
    ws: Workspace, stop: str
) -> None:
    before = await tightened_and_left_out(ws)
    if stop == "at the first token reset":
        crash_on_reset(ws, "_sd-1")
    else:
        crash_on_write(ws, "shared_drive_restrictions_sd-1", {"assumed": True})
    with pytest.raises(Crash):
        await ws.sync()
    assert not ws.sync_points.value("shared_drive_restrictions_sd-1").get("assumed")

    await restart(ws)
    await ws.sync()  # still left out: no mark was stored, so this run resets and reads again
    assert ws.incomplete is True
    assert f1_people(ws) == MEMBERS and BOB not in g1_people(ws)
    assert ws.sync_points.value("shared_drive_restrictions_sd-1")["assumed"] is True

    await restart(ws)
    await lifted_with_the_object(ws, before)


async def test_a_restart_after_the_mark_finishes_the_interrupted_shared_read_under_the_assumed_limits(
    ws: Workspace,
) -> None:
    before = await tightened_and_left_out(ws)
    await crash_in_bobs_shared_read(ws)
    await ws.sync()  # Bob's sync stops partway; the run ends incomplete
    assert ws.sync_points.value("shared_drive_restrictions_sd-1")["assumed"] is True
    assert bob_checkpoint(ws)["reseed_shared_with_me"] is True  # kept: the read did not finish

    await restart(ws)
    await ws.sync()  # still left out: the mark is stored, so tokens stay, and Bob's read is done again
    assert ws.incomplete is True
    assert f1_people(ws) == MEMBERS and BOB not in g1_people(ws)
    assert bob_checkpoint(ws)["reseed_shared_with_me"] is False

    await restart(ws)
    await lifted_with_the_object(ws, before)


async def test_a_shared_read_interrupted_after_a_limit_is_lifted_is_finished_by_a_new_process(ws: Workspace) -> None:
    ws.world.add_drive("sd-2", "Outside", {PARTNER: "organizer"}, MEMBERS_ONLY)
    ws.world.add_item("g1", "memo.txt", parent="sd-2", perms=[BOB_WRITES])
    await ws.sync()
    assert BOB not in g1_people(ws)

    ws.world.drives["sd-2"]["restrictions"] = {}
    await crash_in_bobs_shared_read(ws)
    await ws.sync()
    assert bob_checkpoint(ws)["reseed_shared_with_me"] is True  # cleared only after a complete read

    await restart(ws)
    await ws.sync()
    assert ws.incomplete is False
    assert BOB in g1_people(ws)
    assert bob_checkpoint(ws)["reseed_shared_with_me"] is False


async def test_a_new_process_heals_a_drive_marked_assumed_on_the_first_answer_with_restrictions(ws: Workspace) -> None:
    before = await tightened_and_left_out(ws)
    await ws.sync()
    assert ws.sync_points.value("shared_drive_restrictions_sd-1")["assumed"] is True
    assert f1_people(ws) == MEMBERS and BOB not in g1_people(ws)

    await restart(ws)
    await lifted_with_the_object(ws, before)


def bob_as(role: str) -> dict[str, str]:
    return {"type": "user", "role": role, "emailAddress": BOB}


# A reader or commenter of a shared drive item is answered an empty permission list: their grant is their own.
@pytest.mark.parametrize("role", ["reader", "commenter"])
async def test_a_reader_of_a_file_shared_out_of_a_drive_is_cut_on_the_run_a_limit_is_set(ws: Workspace, role: str) -> None:
    ws.world.add_drive("sd-2", "Outside", {PARTNER: "organizer"})
    ws.world.add_item("g1", "memo.txt", parent="sd-2", perms=[bob_as(role)])
    await ws.sync()
    assert BOB in g1_people(ws)

    ws.world.drives["sd-2"]["restrictions"] = MEMBERS_ONLY
    await ws.sync()
    assert BOB not in g1_people(ws)

    ws.world.drives["sd-2"]["restrictions"] = {}
    await ws.sync()
    assert BOB in g1_people(ws)


@pytest.mark.parametrize("role", ["reader", "commenter"])
async def test_a_reader_of_a_file_shared_out_of_a_drive_is_cut_while_its_restrictions_are_left_out(
    ws: Workspace, role: str
) -> None:
    ws.world.add_drive("sd-2", "Outside", {PARTNER: "organizer"})
    ws.world.add_item("g1", "memo.txt", parent="sd-2", perms=[bob_as(role)])
    await ws.sync()
    assert BOB in g1_people(ws)

    restrictions_left_out(ws, True)
    await ws.sync()
    assert ws.incomplete is True
    assert BOB not in g1_people(ws)

    restrictions_left_out(ws, False)
    await ws.sync()
    assert BOB in g1_people(ws)


@pytest.mark.parametrize("role", ["reader", "commenter"])
async def test_a_reader_of_a_file_shared_out_of_a_drive_gets_it_back_when_its_limit_is_lifted(
    ws: Workspace, role: str
) -> None:
    ws.world.add_drive("sd-2", "Outside", {PARTNER: "organizer"}, MEMBERS_ONLY)
    ws.world.add_item("g1", "memo.txt", parent="sd-2", perms=[bob_as(role)])
    await ws.sync()
    assert BOB not in g1_people(ws)

    ws.world.drives["sd-2"]["restrictions"] = {}
    await ws.sync()
    assert BOB in g1_people(ws)


def shared_listings(ws: Workspace) -> int:
    return len([r for r in ws.http.calls("GET", "/drive/v3/files") if "sharedWithMe" in r.query.get("q", "")])


async def test_a_file_that_fails_during_a_shared_read_is_read_again_by_id_until_it_succeeds(ws: Workspace) -> None:
    from app.connectors.core.base.sync_point.checkpoint_hold import MAX_HELD_RUNS

    ws.world.add_drive("sd-2", "Outside", {PARTNER: "organizer"}, MEMBERS_ONLY)
    ws.world.add_item("g1", "memo.txt", parent="sd-2", perms=[BOB_WRITES])
    ws.world.add_item("g2", "notes.txt", parent="sd-2", perms=[BOB_WRITES])
    await ws.sync()
    assert BOB not in g1_people(ws)

    # Lifting the limit changes Bob's grant on g1, but not g1: no feed reports it, and its read keeps failing.
    ws.world.drives["sd-2"]["restrictions"] = {}
    ws.http.fail("GET", "/drive/v3/files/g1/permissions", 500, "backendError")
    for _ in range(MAX_HELD_RUNS + 1):  # past the runs a failure holds the checkpoint for
        await ws.sync()
        assert bob_checkpoint(ws)["reseed_shared_with_me"] is True
    assert bob_checkpoint(ws)["failed_items"] == ["g1"]
    assert BOB in {who for who, _, _ in ws.grants("g2")} and BOB not in g1_people(ws)

    await restart(ws)
    ws.http.clear_faults()
    listings = shared_listings(ws)
    await ws.sync()
    assert BOB in g1_people(ws)
    assert bob_checkpoint(ws)["reseed_shared_with_me"] is False and bob_checkpoint(ws)["failed_items"] == []
    assert shared_listings(ws) == listings  # read again by id, not by listing everything shared with Bob


async def test_an_item_that_fails_while_a_drive_is_read_under_assumed_limits_is_read_again_until_it_succeeds(
    ws: Workspace,
) -> None:
    from app.connectors.core.base.sync_point.checkpoint_hold import MAX_HELD_RUNS

    await stored_as_unrestricted(ws)
    ws.world.drives["sd-1"]["restrictions"] = MEMBERS_ONLY
    restrictions_left_out(ws, True)
    ws.http.fail("GET", "/drive/v3/files/f1/permissions", 500, "backendError")
    for _ in range(MAX_HELD_RUNS + 1):
        await ws.sync()
    assert ws.incomplete is True

    await restart(ws)
    ws.http.clear_faults()
    await ws.sync()  # still left out: the drive is not listed again, f1 alone is read again by id
    assert f1_people(ws) == MEMBERS


async def g1_left_to_retry(ws: Workspace) -> None:
    """sd-2 (no synced member) holds g1, which Bob writes and whose read keeps failing, and g2, which Bob reads.
    After the runs a failure holds Bob's checkpoint for, g1 is left on it to read again by id."""
    from app.connectors.core.base.sync_point.checkpoint_hold import MAX_HELD_RUNS

    ws.world.add_drive("sd-2", "Outside", {PARTNER: "organizer"})
    ws.world.add_item("g1", "memo.txt", parent="sd-2", perms=[BOB_WRITES])
    ws.world.add_item("g2", "notes.txt", parent="sd-2", perms=[bob_as("reader")])
    ws.http.fail("GET", "/drive/v3/files/g1/permissions", 500, "backendError")
    for _ in range(MAX_HELD_RUNS):
        await ws.sync()
    assert bob_checkpoint(ws)["failed_items"] == ["g1"]


def g2_people(ws: Workspace) -> set[str]:
    return {who for who, _, _ in ws.grants("g2")}


async def test_a_retry_list_left_from_an_earlier_read_never_stands_in_for_a_full_shared_read(ws: Workspace) -> None:
    await g1_left_to_retry(ws)
    assert BOB in g2_people(ws)

    # g2 does not change; only the drive's limit does. Reading g1 alone again would leave Bob on g2.
    ws.world.drives["sd-2"]["restrictions"] = MEMBERS_ONLY
    await restart(ws)
    await ws.sync()
    assert BOB not in g2_people(ws)
    assert bob_checkpoint(ws)["reseed_shared_with_me"] is True  # g1 still fails

    ws.http.clear_faults()
    await restart(ws)
    await ws.sync()
    assert BOB not in g2_people(ws) and BOB not in g1_people(ws)
    assert bob_checkpoint(ws)["reseed_shared_with_me"] is False


async def test_a_drive_retry_list_never_stands_in_for_the_full_read_a_limit_change_asks_for(ws: Workspace) -> None:
    from app.connectors.core.base.sync_point.checkpoint_hold import MAX_HELD_RUNS

    restricted_drive(ws)
    ws.world.add_item("f2", "notes.txt", parent="sd-1", perms=[reader(PARTNER)])
    ws.http.fail("GET", "/drive/v3/files/f1/permissions", 500, "backendError")
    for _ in range(MAX_HELD_RUNS):
        await ws.sync()
    assert ws.sync_points.value(f"/drives/{ws.world.users[ALICE].user_id}_sd-1")["failed_items"] == ["f1"]
    assert PARTNER in {who for who, _, _ in ws.grants("f2")}

    ws.world.drives["sd-1"]["restrictions"] = MEMBERS_ONLY  # f2 does not change
    await restart(ws)
    await ws.sync()
    assert PARTNER not in {who for who, _, _ in ws.grants("f2")}


async def test_an_item_retried_by_id_that_fails_again_does_not_hold_the_users_feed(ws: Workspace) -> None:
    await g1_left_to_retry(ws)  # past the hold: the token moved on, g1 left to retry
    token = bob_checkpoint(ws)["pageToken"]

    ws.world.add_item("g3", "later.txt", parent="sd-2", perms=[BOB_WRITES])  # a change in Bob's feed
    await ws.sync()  # g1 fails once more, now as a retry
    assert bob_checkpoint(ws)["pageToken"] != token
    assert not bob_checkpoint(ws).get("heldFailedItemRuns")
    assert bob_checkpoint(ws)["failed_items"] == ["g1"]
    assert BOB in {who for who, _, _ in ws.grants("g3")}


async def test_an_item_retried_by_id_that_fails_again_does_not_hold_the_drives_feed(ws: Workspace) -> None:
    from app.connectors.core.base.sync_point.checkpoint_hold import MAX_HELD_RUNS

    restricted_drive(ws)
    ws.http.fail("GET", "/drive/v3/files/f1/permissions", 500, "backendError")
    for _ in range(MAX_HELD_RUNS):
        await ws.sync()
    key = f"/drives/{ws.world.users[ALICE].user_id}_sd-1"
    token = ws.sync_points.value(key)["pageToken"]

    ws.world.add_item("f3", "later.txt", parent="sd-1", perms=[reader(CAROL)])  # a change in the drive's feed
    await ws.sync()  # f1 fails once more, now as a retry
    assert ws.sync_points.value(key)["pageToken"] != token
    assert not ws.sync_points.value(key).get("heldFailedItemRuns")
    assert ws.sync_points.value(key)["failed_items"] == ["f1"]
    assert CAROL in {who for who, _, _ in ws.grants("f3")}


async def test_a_failed_item_trashed_before_it_could_be_read_again_is_not_written(ws: Workspace) -> None:
    await g1_left_to_retry(ws)
    assert "memo.txt" not in ws.names()  # never written: its read failed every time

    ws.world.trash("g1")
    ws.http.clear_faults()
    await ws.sync()
    assert "memo.txt" not in ws.names()
    assert bob_checkpoint(ws)["failed_items"] == []


async def test_a_failed_retry_is_logged_with_its_status_and_reason_but_no_id(
    ws: Workspace, caplog: pytest.LogCaptureFixture
) -> None:
    await g1_left_to_retry(ws)
    ws.http.fail("GET", "/drive/v3/files/g1", 403, "insufficientFilePermissions")
    caplog.clear()
    await ws.sync()
    retried = [r.getMessage() for r in caplog.records if "read again" in r.getMessage() and "403" in r.getMessage()]
    assert retried and "insufficientFilePermissions" in retried[0]
    assert "g1" not in retried[0] and BOB not in retried[0]


async def test_an_unreadable_answer_for_a_new_drive_shares_nothing(ws: Workspace) -> None:
    restricted_drive(ws)
    ws.world.restrictions_unlisted = ws.world.restrictions_unreadable = True
    await ws.sync()
    assert ws.incomplete is True
    assert f1_people(ws) <= MEMBERS

    ws.world.restrictions_unlisted = ws.world.restrictions_unreadable = False
    await ws.sync()
    assert f1_people(ws) == EVERYONE


async def test_the_organization_drive_listing_asks_for_the_restrictions(ws: Workspace) -> None:
    restricted_drive(ws, MEMBERS_ONLY)
    await ws.sync()
    admin_listings = [r for r in ws.http.calls("GET", "/drive/v3/drives") if r.query.get("useDomainAdminAccess") == "true"]
    assert admin_listings
    assert all("restrictions" in r.query["fields"] for r in admin_listings)


@pytest.mark.parametrize("status", [404, 403])
async def test_members_only_hides_what_an_unreadable_member_group_would_have_vouched_for(
    ws: Workspace, status: int, caplog: pytest.LogCaptureFixture
) -> None:
    restricted_drive(ws, MEMBERS_ONLY)
    ws.world.unlistable_groups["eng@example.com"] = status

    await ws.sync()

    # Bob is a member only through the group the directory will not list: his direct share waits until it can be read.
    # The member group itself keeps its grant, and nobody who is not known to be a member is let in.
    assert f1_people(ws) == {"eng@example.com"}
    assert any("sd-1" in r.getMessage() and "eng@example.com" in r.getMessage() for r in caplog.records if r.levelname == "WARNING")


async def test_a_member_group_that_could_not_be_listed_vouches_again_once_it_can(ws: Workspace) -> None:
    restricted_drive(ws, MEMBERS_ONLY)
    ws.world.unlistable_groups["eng@example.com"] = 404
    await ws.sync()
    assert BOB not in f1_people(ws)

    del ws.world.unlistable_groups["eng@example.com"]
    await ws.sync()
    assert f1_people(ws) == MEMBERS


async def test_members_only_replaces_a_group_that_is_not_a_member_with_its_members_who_are(ws: Workspace) -> None:
    ws.world.add_user(CAROL)
    ws.world.add_group("partial@example.com", [BOB, CAROL])
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", BOB: "writer"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[
        {"type": "group", "role": "writer", "emailAddress": "partial@example.com"},
    ])

    await ws.sync()

    assert ws.grants("f1") == {(BOB, "USER", "WRITE")}


async def test_members_only_counts_the_people_of_a_member_group_who_are_not_synced_users(ws: Workspace) -> None:
    ws.world.add_group("eng@example.com", [BOB, PARTNER])
    ws.world.add_group("mixed@example.com", [BOB, PARTNER])
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", "eng@example.com": "reader"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[
        reader(PARTNER), {"type": "group", "role": "reader", "emailAddress": "mixed@example.com"},
    ])

    await ws.sync()

    # The list is read as Alice, the drive's Manager: Bob reads it as a member and through mixed@, and has no grant
    # of his own on it. Dana is a member only through the group and is not a synced user.
    assert f1_people(ws) == {PARTNER, "mixed@example.com"}


async def test_members_only_keeps_a_group_nested_in_a_member_group_whole(ws: Workspace) -> None:
    ws.world.add_user(CAROL)
    ws.world.add_group("inner@example.com", [BOB])
    ws.world.add_group("outer@example.com", ["inner@example.com"])
    ws.world.add_group("stranger@example.com", [CAROL])
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", "outer@example.com": "writer"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[
        {"type": "group", "role": "writer", "emailAddress": "inner@example.com"},
        {"type": "group", "role": "writer", "emailAddress": "stranger@example.com"},
    ])

    await ws.sync()

    # Everyone in the nested group is a member, so it stays whole; the stranger group has no member and goes.
    assert ws.grants("f1") == {("inner@example.com", "GROUP", "WRITE")}


async def test_a_group_that_is_not_a_member_and_cannot_be_listed_is_hidden_with_a_warning(
    ws: Workspace, caplog: pytest.LogCaptureFixture
) -> None:
    ws.world.add_group("partial@example.com", [BOB])
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", BOB: "writer"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[
        {"type": "group", "role": "writer", "emailAddress": "partial@example.com"},
    ])
    ws.world.unlistable_groups["partial@example.com"] = 404

    await ws.sync()

    assert ws.grants("f1") == set()
    assert any("sd-1" in r.getMessage() and "partial@example.com" in r.getMessage() for r in caplog.records if r.levelname == "WARNING")


def domain_drive(ws: Workspace, groups: dict[str, list[str]]) -> None:
    ws.world.add_user(CAROL)
    for email, members in groups.items():
        ws.world.add_group(email, members)
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", BOB: "writer"}, DOMAIN_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[
        {"type": "group", "role": "writer", "emailAddress": email} for email in groups
    ])


async def test_domain_only_replaces_a_group_holding_an_outsider_with_the_people_of_the_domain(ws: Workspace) -> None:
    domain_drive(ws, {"mixed@example.com": [BOB, CAROL, PARTNER]})
    await ws.sync()
    assert ws.grants("f1") == {(BOB, "USER", "WRITE"), (CAROL, "USER", "WRITE")}


async def test_domain_only_keeps_a_group_whole_when_everyone_in_it_is_of_the_domain(ws: Workspace) -> None:
    domain_drive(ws, {"team@example.com": [BOB, CAROL]})
    await ws.sync()
    assert ws.grants("f1") == {("team@example.com", "GROUP", "WRITE")}


async def test_domain_only_hides_a_group_that_cannot_be_listed(ws: Workspace, caplog: pytest.LogCaptureFixture) -> None:
    domain_drive(ws, {"team@example.com": [BOB, CAROL]})
    ws.world.unlistable_groups["team@example.com"] = 403
    await ws.sync()
    assert ws.grants("f1") == set()
    assert any("team@example.com" in r.getMessage() for r in caplog.records if r.levelname == "WARNING")


async def test_a_restriction_does_not_leave_an_earlier_grant_when_only_a_viewer_reads_back_an_empty_list(
    ws: Workspace,
) -> None:
    ws.world.add_user(CAROL)
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", BOB: "reader"})
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[reader(CAROL)])
    await ws.sync()
    assert CAROL in f1_people(ws)

    ws.world.drives["sd-1"]["restrictions"] = MEMBERS_ONLY
    await ws.sync()

    # Bob, a viewer, only ever gets the empty-list fallback; the organizer's read rewrites the grants.
    assert CAROL not in f1_people(ws)


async def test_domain_only_keeps_the_secondary_and_alias_domains_of_the_account(ws: Workspace) -> None:
    ws.world.other_domains = {"example.org": ["alias.example.net"]}
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer"}, DOMAIN_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[
        reader("zed@example.org"), reader("yan@alias.example.net"), reader(PARTNER),
    ])

    await ws.sync()

    assert f1_people(ws) == {"zed@example.org", "yan@alias.example.net"}


async def test_domains_that_cannot_be_read_fail_closed_and_keep_the_stored_grants(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer"})
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[reader("zed@example.org"), reader(PARTNER)])
    await ws.sync()
    assert f1_people(ws) == {"zed@example.org", PARTNER}

    ws.world.drives["sd-1"]["restrictions"] = DOMAIN_ONLY
    ws.world.domains_unreadable = True
    await ws.sync()
    assert ws.incomplete is True
    assert f1_people(ws) == {"zed@example.org", PARTNER}

    ws.world.domains_unreadable = False
    ws.world.other_domains = {"example.org": []}
    await ws.sync()
    assert f1_people(ws) == {"zed@example.org"}


async def test_a_group_hidden_because_it_could_not_be_listed_comes_back_once_it_can(ws: Workspace) -> None:
    domain_drive(ws, {"team@example.com": [BOB, CAROL]})
    ws.world.unlistable_groups["team@example.com"] = 404
    await ws.sync()
    assert ws.grants("f1") == set()

    del ws.world.unlistable_groups["team@example.com"]
    await ws.sync()
    assert ws.grants("f1") == {("team@example.com", "GROUP", "WRITE")}


def drive_listings(ws: Workspace, since: int) -> int:
    return len([
        r for r in ws.http.requests[since:]
        if r.path == "/drive/v3/files" and r.query.get("corpora") == "drive" and r.query.get("driveId") == "sd-1"
    ])


async def test_a_group_that_stays_unreadable_does_not_relist_the_drive_every_run(ws: Workspace) -> None:
    domain_drive(ws, {"team@example.com": [BOB, CAROL]})
    ws.world.unlistable_groups["team@example.com"] = 404
    await ws.sync()
    assert drive_listings(ws, 0) > 0

    for _ in range(2):
        before = len(ws.http.requests)
        await ws.sync()
        assert drive_listings(ws, before) == 0
    assert ws.grants("f1") == set()


async def test_a_group_that_becomes_unreadable_relists_once_and_its_grant_is_hidden(ws: Workspace) -> None:
    domain_drive(ws, {"team@example.com": [BOB, CAROL]})
    await ws.sync()
    assert ws.grants("f1") == {("team@example.com", "GROUP", "WRITE")}

    ws.world.unlistable_groups["team@example.com"] = 403
    before = len(ws.http.requests)
    await ws.sync()
    assert drive_listings(ws, before) > 0
    assert ws.grants("f1") == set()

    before = len(ws.http.requests)
    await ws.sync()
    assert drive_listings(ws, before) == 0


async def test_a_hidden_group_that_becomes_readable_relists_once_and_access_returns(ws: Workspace) -> None:
    domain_drive(ws, {"team@example.com": [BOB, CAROL]})
    ws.world.unlistable_groups["team@example.com"] = 404
    await ws.sync()

    del ws.world.unlistable_groups["team@example.com"]
    before = len(ws.http.requests)
    await ws.sync()
    assert drive_listings(ws, before) > 0
    assert ws.grants("f1") == {("team@example.com", "GROUP", "WRITE")}

    before = len(ws.http.requests)
    await ws.sync()
    assert drive_listings(ws, before) == 0


async def test_two_hidden_groups_one_recovers_then_the_other(ws: Workspace) -> None:
    domain_drive(ws, {"a@example.com": [BOB], "b@example.com": [CAROL]})
    ws.world.unlistable_groups.update({"a@example.com": 404, "b@example.com": 403})
    await ws.sync()
    assert ws.grants("f1") == set()

    del ws.world.unlistable_groups["a@example.com"]
    before = len(ws.http.requests)
    await ws.sync()
    assert drive_listings(ws, before) > 0
    assert ws.grants("f1") == {("a@example.com", "GROUP", "WRITE")}

    before = len(ws.http.requests)
    await ws.sync()
    assert drive_listings(ws, before) == 0  # b is still unreadable and still remembered
    assert ws.grants("f1") == {("a@example.com", "GROUP", "WRITE")}

    del ws.world.unlistable_groups["b@example.com"]
    before = len(ws.http.requests)
    await ws.sync()
    assert drive_listings(ws, before) > 0
    assert ws.grants("f1") == {("a@example.com", "GROUP", "WRITE"), ("b@example.com", "GROUP", "WRITE")}


def join_group(ws: Workspace, group: str, email: str) -> None:
    ws.world.groups[group]["members"].append(email)


def leave_group(ws: Workspace, group: str, email: str) -> None:
    ws.world.groups[group]["members"].remove(email)


BOSS = "boss@example.com"


async def _another_instance(ws: Workspace) -> object:
    """The connector as after a restart, or in another process: the store is the same, what it had read is not."""
    old, ws.connector = ws.connector, None
    await ws.connector_()
    return old


def _team_files(ws: Workspace, restrictions: dict[str, bool] | None = DOMAIN_ONLY) -> None:
    """f1 and f2 shared with a group of Bob and an outsider, so a domain-only drive gives Bob a grant of his own."""
    for person in (CAROL, BOSS):
        ws.world.add_user(person, suspended=person == BOSS)
    ws.world.add_group("team@example.com", [BOB, PARTNER])
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", BOSS: "organizer"}, restrictions)
    for item in ("f1", "f2"):
        ws.world.add_item(item, f"{item}.txt", parent="sd-1", perms=[
            {"type": "group", "role": "reader", "emailAddress": "team@example.com"}])


def _carol_for_bob(ws: Workspace) -> None:
    ws.world.groups["team@example.com"]["members"][:] = [CAROL, PARTNER]


@pytest.mark.parametrize("fresh", [False, True], ids=["same instance", "another instance"])
async def test_a_reindex_of_one_file_leaves_a_changed_group_to_the_next_run(ws: Workspace, fresh: bool) -> None:
    _team_files(ws)
    await ws.sync()
    assert BOB in ws.records.perm_emails("f1") and BOB in ws.records.perm_emails("f2")

    _carol_for_bob(ws)
    old = await _another_instance(ws) if fresh else None
    await ws.connector.reindex_records([ws.records.records["f1"]])
    await ws.sync()

    for item in ("f1", "f2"):
        assert BOB not in ws.records.perm_emails(item) and CAROL in ws.records.perm_emails(item), item
    before = len(ws.http.requests)
    await ws.sync()
    assert drive_listings(ws, before) == 0, "the drive is listed again once"
    if old:
        await old.cleanup()


async def test_a_reindex_notes_a_group_that_is_new_to_the_drive(ws: Workspace) -> None:
    _team_files(ws)
    for item in ("f1", "f2"):
        ws.world.files[item].perms.clear()
    await ws.sync()
    old = await _another_instance(ws)
    ws.world.share("f1", {"type": "group", "role": "reader", "emailAddress": "team@example.com"})
    await ws.connector.reindex_records([ws.records.records["f1"]])
    assert BOB in ws.records.perm_emails("f1")

    _carol_for_bob(ws)
    await ws.sync()

    assert BOB not in ws.records.perm_emails("f1") and CAROL in ws.records.perm_emails("f1")
    await old.cleanup()


async def test_an_older_instance_that_reindexes_after_a_newer_ones_run_does_not_pass_for_it(ws: Workspace) -> None:
    _team_files(ws)
    await ws.sync()
    _carol_for_bob(ws)
    older = await _another_instance(ws)
    await ws.sync()
    assert BOB not in ws.records.perm_emails("f1")

    ws.world.share("f1", reader(ALICE))  # a change, so the older one, which knows the group as it was, stores the list
    await older.reindex_records([ws.records.records["f1"]])
    await ws.sync()

    assert BOB not in ws.records.perm_emails("f1") and CAROL in ws.records.perm_emails("f1")
    await older.cleanup()


@pytest.mark.parametrize("synced_member", [True, False])
async def test_a_group_that_changes_after_a_drive_was_restricted_is_seen_whoever_belongs_to_the_drive(
    ws: Workspace, synced_member: bool,
) -> None:
    _team_files(ws, None)
    await ws.sync()
    ws.world.drives["sd-1"]["restrictions"] = DOMAIN_ONLY
    if not synced_member:  # nobody synced lists the drive again: its limits are applied to what is stored
        del ws.world.drives["sd-1"]["members"][ALICE]
    await ws.sync()
    assert BOB in ws.records.perm_emails("f1") and PARTNER not in ws.records.perm_emails("f1")

    _carol_for_bob(ws)
    await ws.sync()

    assert BOB not in ws.records.perm_emails("f1")


def _questions(ws: Workspace, since: int) -> list[tuple[str, str]]:
    """Who was asked whether they can still open which item."""
    return [(r.identity, r.path.rpartition("/")[2]) for r in ws.http.requests[since:]
            if r.path.startswith("/drive/v3/files/") and r.query.get("fields") == "id, trashed"]


async def _nobody_synced_in_a_restricted_drive(ws: Workspace) -> None:
    """The group is stored as grants of its people, and nobody synced lists the drive any more."""
    _team_files(ws)
    ws.records.active_users.append(User(id="u-carol", email=CAROL, is_active=True))
    ws.world.groups["team@example.com"]["members"][:] = [BOB, CAROL, PARTNER]
    await ws.sync()
    del ws.world.drives["sd-1"]["members"][ALICE]
    await ws.sync()
    for item in ("f1", "f2"):
        assert {BOB, CAROL} <= ws.records.perm_emails(item) and PARTNER not in ws.records.perm_emails(item)


async def test_each_change_of_a_group_stored_as_its_people_is_seen(ws: Workspace) -> None:
    await _nobody_synced_in_a_restricted_drive(ws)

    for gone, stays in ((BOB, CAROL), (CAROL, None)):
        leave_group(ws, "team@example.com", gone)
        before = len(ws.http.requests)
        await ws.sync()
        assert {who for who, _ in _questions(ws, before)} == {gone}, "who is still in the group is not asked"
        for item in ("f1", "f2"):
            assert gone not in ws.records.perm_emails(item)
            assert stays is None or stays in ws.records.perm_emails(item)
        before = len(ws.http.requests)
        await ws.sync()
        assert not _questions(ws, before), "asked once"


async def test_a_person_who_leaves_a_group_within_the_group_is_asked(ws: Workspace) -> None:
    _team_files(ws)
    ws.records.active_users.append(User(id="u-carol", email=CAROL, is_active=True))
    ws.world.add_group("inner@example.com", [BOB, CAROL])
    ws.world.groups["team@example.com"]["members"][:] = ["inner@example.com", PARTNER]
    await ws.sync()
    del ws.world.drives["sd-1"]["members"][ALICE]
    await ws.sync()
    assert {BOB, CAROL} <= ws.records.perm_emails("f1")

    leave_group(ws, "inner@example.com", BOB)
    await ws.sync()

    assert BOB not in ws.records.perm_emails("f1") and CAROL in ws.records.perm_emails("f1")


async def test_a_person_with_a_share_of_their_own_keeps_it_when_they_leave_the_group(ws: Workspace) -> None:
    await _nobody_synced_in_a_restricted_drive(ws)
    ws.world.files["f1"].perms.append(reader(BOB))
    leave_group(ws, "team@example.com", BOB)
    await ws.sync()
    assert BOB in ws.records.perm_emails("f1") and BOB not in ws.records.perm_emails("f2")


async def test_a_person_who_gives_no_answer_is_asked_again(ws: Workspace) -> None:
    await _nobody_synced_in_a_restricted_drive(ws)
    leave_group(ws, "team@example.com", BOB)
    ws.http.fail("GET", "/drive/v3/files/f1", 500, "backendError")
    await ws.sync()
    assert BOB in ws.records.perm_emails("f1") and BOB not in ws.records.perm_emails("f2")

    ws.http.clear_faults()
    await ws.sync()
    assert BOB not in ws.records.perm_emails("f1") and CAROL in ws.records.perm_emails("f1")


async def test_who_leaves_a_group_while_it_cannot_be_listed_is_asked_once_it_can(ws: Workspace) -> None:
    await _nobody_synced_in_a_restricted_drive(ws)
    ws.http.fail("GET", "/admin/directory/v1/groups/team(@|%40)example.com/members", 403, "forbidden")
    await ws.sync()
    leave_group(ws, "team@example.com", BOB)
    await ws.sync()
    ws.http.clear_faults()
    await ws.sync()
    for item in ("f1", "f2"):
        assert BOB not in ws.records.perm_emails(item) and CAROL in ws.records.perm_emails(item)


@pytest.mark.parametrize("what", ["emptied", "deleted"])
async def test_nobody_keeps_what_a_group_that_is_emptied_or_deleted_gave_them(ws: Workspace, what: str) -> None:
    await _nobody_synced_in_a_restricted_drive(ws)
    if what == "emptied":
        ws.world.groups["team@example.com"]["members"].clear()
    else:
        del ws.world.groups["team@example.com"]
    for _ in range(2):
        await ws.sync()
    for item in ("f1", "f2"):
        assert not {BOB, CAROL} & ws.records.perm_emails(item)


async def test_who_leaves_a_group_whose_list_has_no_answer_for_one_run_is_asked_by_the_next(ws: Workspace) -> None:
    await _nobody_synced_in_a_restricted_drive(ws)
    leave_group(ws, "team@example.com", BOB)
    ws.http.fail("GET", "/admin/directory/v1/groups/team(@|%40)example.com/members", 500, "backendError")
    await ws.sync()
    ws.http.clear_faults()
    await ws.sync()
    for item in ("f1", "f2"):
        assert BOB not in ws.records.perm_emails(item) and CAROL in ws.records.perm_emails(item)


async def test_a_change_of_a_group_is_followed_in_a_drive_whose_synced_members_cannot_read_sharing(ws: Workspace) -> None:
    await _nobody_synced_in_a_restricted_drive(ws)
    ws.world.drives["sd-1"]["members"][ALICE] = "reader"
    await ws.sync()
    leave_group(ws, "team@example.com", BOB)
    await ws.sync()
    for item in ("f1", "f2"):
        assert BOB not in ws.records.perm_emails(item) and CAROL in ws.records.perm_emails(item)


async def test_the_questions_of_a_drive_stop_at_a_rate_limit_and_go_on_there(ws: Workspace) -> None:
    await _nobody_synced_in_a_restricted_drive(ws)
    leave_group(ws, "team@example.com", BOB)
    ws.http.fail("GET", "/drive/v3/files/f[12]", 429, "rateLimitExceeded")
    before = len(ws.http.requests)
    await ws.sync()
    assert len({item for _, item in _questions(ws, before)}) == 1, "the first refusal ends the questions of this run"
    ws.http.clear_faults()
    await ws.sync()
    for item in ("f1", "f2"):
        assert BOB not in ws.records.perm_emails(item) and CAROL in ws.records.perm_emails(item)


@pytest.mark.parametrize("answer", ["not found", "none"])
@pytest.mark.parametrize("sharing", ["nobody reads it", "a Manager reads it"])
async def test_a_full_sync_asks_who_still_opens_the_items_of_a_drive_whose_sharing_nobody_reads(
    ws: Workspace, sharing: str, answer: str,
) -> None:
    """Bob and Carol hold grants of their own; Bob had the items another way, which is gone."""
    _team_files(ws, None)
    ws.records.active_users.append(User(id="u-carol", email=CAROL, is_active=True))
    for item in ("f1", "f2"):
        ws.world.files[item].perms[:] = [reader(BOB), reader(CAROL)]
    await ws.sync()
    assert {BOB, CAROL} <= ws.records.perm_emails("f1") & ws.records.perm_emails("f2")
    if sharing == "nobody reads it":
        ws.world.drives["sd-1"]["members"][ALICE] = "reader"
    for item in ("f1", "f2"):
        ws.world.files[item].perms[:] = [reader(CAROL)]
    if answer == "none":
        ws.http.fail("GET", "/drive/v3/files/f[12]", 500, "backendError", when=lambda r: r.identity == BOB)

    before = len(ws.http.requests)
    await ws.sync()
    assert not _questions(ws, before), "an ordinary run asks nobody"
    ws.sync_points.prepare_full_sync()
    ws.records.begin_full_sync_run(CONNECTOR_ID)
    await ws.sync()
    ws.records.full_sync_seen = None

    asked = _questions(ws, before)
    assert {(who, item) for who, item in asked} >= {(BOB, "f1"), (BOB, "f2")} if sharing == "nobody reads it" else not asked
    for item in ("f1", "f2"):
        assert CAROL in ws.records.perm_emails(item)
        assert (BOB in ws.records.perm_emails(item)) == (sharing == "nobody reads it" and answer == "none")
    ws.http.clear_faults()
    await ws.sync()
    assert not any(BOB in ws.records.perm_emails(item) for item in ("f1", "f2")), "without an answer, asked again"


@pytest.mark.parametrize("change", ["a full sync", "the group changes"])
@pytest.mark.parametrize("carol", ["is refused", "opens it"])
async def test_a_refusal_takes_a_grant_only_once_somebody_opens_the_item(ws: Workspace, carol: str, change: str) -> None:
    """Google refuses Bob. An item everybody asked is refused stays, with their grants, and is settled once they answer."""
    for name in ("a", "b", "c", "d", "e"):
        ws.world.add_item(name, f"{name}.txt", parent="root-alice", owner=ALICE)
    await _nobody_synced_in_a_restricted_drive(ws)
    shares = [reader(CAROL)] if carol == "opens it" else []
    for item in ("f1", "f2"):
        ws.world.files[item].perms[:] = shares
    ws.http.fail("GET", "/drive/v3/files/f[12]", 403, "insufficientFilePermissions",
                 when=lambda r: r.identity == BOB or carol == "is refused")
    if change == "the group changes":
        leave_group(ws, "team@example.com", BOB)
        await ws.sync()
    else:
        await _runner_full_sync(ws, delete_sync_points=True)
    for item in ("f1", "f2"):
        assert CAROL in ws.records.perm_emails(item)
        assert (BOB in ws.records.perm_emails(item)) == (carol == "is refused")

    unlinked = await _runner_full_sync(ws, delete_sync_points=True)
    assert {"f1", "f2"} <= set(ws.records.records), "a refusal does not say an item is gone"
    assert not unlinked & {ws.records.records[item].id for item in ("f1", "f2")}

    ws.http.clear_faults()
    for item in ("f1", "f2"):
        ws.world.files[item].perms[:] = [reader(CAROL)]
    await _runner_full_sync(ws, delete_sync_points=True)
    for item in ("f1", "f2"):
        assert CAROL in ws.records.perm_emails(item) and BOB not in ws.records.perm_emails(item)


@pytest.mark.parametrize("then", ["opens it", "is refused", "cannot find it"])
async def test_a_refusal_waits_for_the_answer_of_who_could_not_be_asked(ws: Workspace, then: str) -> None:
    """Google refuses Bob and does not answer for Carol, who is asked again by later runs."""
    await _nobody_synced_in_a_restricted_drive(ws)
    items, carol = ("f1", "f2"), {"now": "no answer"}
    for item in items:
        ws.world.files[item].perms[:] = [] if then == "cannot find it" else [reader(CAROL)]
    refused = (403, "insufficientFilePermissions")
    ws.http.fail("GET", "/drive/v3/files/f[12]", *refused, when=lambda r: r.identity == BOB)
    ws.http.fail("GET", "/drive/v3/files/f[12]", 500, "backendError",
                 when=lambda r: r.identity == CAROL and carol["now"] == "no answer")
    ws.http.fail("GET", "/drive/v3/files/f[12]", *refused,
                 when=lambda r: r.identity == CAROL and carol["now"] == "is refused")
    leave_group(ws, "team@example.com", BOB)
    leave_group(ws, "team@example.com", CAROL)
    for _ in range(3):
        await ws.sync()
        assert all({BOB, CAROL} <= ws.records.perm_emails(item) for item in items)

    carol["now"] = then
    await ws.sync()
    for item in items:
        assert (BOB in ws.records.perm_emails(item)) == (then != "opens it")
        assert (CAROL in ws.records.perm_emails(item)) == (then != "cannot find it")
    before = len(ws.http.requests)
    await ws.sync()
    assert not _questions(ws, before), "everybody answered"


@pytest.mark.parametrize("fails", ["in the first questions", "when asked again"])
async def test_a_removal_that_fails_does_not_keep_the_next_refused_person(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch, fails: str,
) -> None:
    """Google refuses Bob and Dan, and Carol opens the files. Bob's grant can't be removed at first."""
    dan, items = "dan@example.com", ("f1", "f2")
    ws.world.add_user(dan)
    _team_files(ws, None)
    ws.records.active_users += [User(id=f"u-{who}", email=who, is_active=True) for who in (CAROL, dan)]
    for item in items:
        ws.world.files[item].perms[:] = [reader(BOB), reader(dan), reader(CAROL)]
    await ws.sync()
    ws.world.drives["sd-1"]["members"][ALICE] = "reader"
    for item in items:
        ws.world.files[item].perms[:] = [reader(CAROL)]
    ws.http.fail("GET", "/drive/v3/files/f[12]", 403, "insufficientFilePermissions", when=lambda r: r.identity in (BOB, dan))
    remove, now = ws.records.delete_permission_from_record, {"carol": "opens", "removals": "fail"}
    tried: list[str] = []

    async def failing(record_id: str, user_email: str, connector_id: str) -> object:
        tried.append(user_email)
        if user_email == BOB and now["removals"] == "fail":
            raise RuntimeError("the store went away")
        return await remove(record_id, user_email, connector_id)

    monkeypatch.setattr(ws.records, "delete_permission_from_record", failing)
    ws.http.fail("GET", "/drive/v3/files/f[12]", 500, "backendError", when=lambda r: r.identity == CAROL and now["carol"] == "silent")
    if fails == "when asked again":
        now["carol"] = "silent"
    ws.sync_points.prepare_full_sync()
    ws.records.begin_full_sync_run(CONNECTOR_ID)
    await ws.sync()
    ws.records.full_sync_seen = None
    if fails == "when asked again":
        assert not {BOB, dan} & {*tried} and all({BOB, dan} <= ws.records.perm_emails(item) for item in items)
        now["carol"] = "opens"
        await ws.sync()
    assert BOB in tried
    for item in items:
        assert {BOB, dan, CAROL} & ws.records.perm_emails(item) == {BOB, CAROL}
    assert ws.sync_points.value("drive_holder_recheck")["items"] == ["f1::round", "f2::round"]

    now["removals"] = "work"
    await ws.sync()
    for item in items:
        assert {BOB, dan, CAROL} & ws.records.perm_emails(item) == {CAROL}
    assert not ws.sync_points.value("drive_holder_recheck")["items"]


@pytest.mark.parametrize("again", ["fails again", "works"])
async def test_a_list_read_in_the_run_settles_only_what_was_owed_before_it(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch, again: str,
) -> None:
    """Bob's grant can't be removed. In the next full sync Carol reads the files' sharing, which still names Bob, while
    Google refuses him the files."""
    items = ("f1", "f2")
    _team_files(ws, None)
    ws.records.active_users.append(User(id="u-carol", email=CAROL, is_active=True))
    for item in items:
        ws.world.files[item].perms[:] = [reader(BOB), reader(CAROL)]
    await ws.sync()
    ws.world.drives["sd-1"]["members"][ALICE] = "reader"
    ws.http.fail("GET", "/drive/v3/files/f[12]", 403, "insufficientFilePermissions", when=lambda r: r.identity == BOB)
    remove, ask, removals, asked = ws.records.delete_permission_from_record, ws.connector._ask_holders_again, ["fail"], []

    async def removing(record_id: str, user_email: str, connector_id: str) -> object:
        if user_email == BOB and removals == ["fail"]:
            raise RuntimeError("the store went away")
        return await remove(record_id, user_email, connector_id)

    async def asking(record: FileRecord) -> None:
        asked.append(record.external_record_id)
        await ask(record)

    async def full_sync() -> None:
        ws.sync_points.prepare_full_sync()
        ws.records.begin_full_sync_run(CONNECTOR_ID)
        await ws.sync()
        ws.records.full_sync_seen = None

    def owed() -> list[str]:
        return ws.sync_points.value("drive_holder_recheck")["items"]

    monkeypatch.setattr(ws.records, "delete_permission_from_record", removing)
    monkeypatch.setattr(ws.connector, "_ask_holders_again", asking)
    await full_sync()
    assert owed() == ["f1::round", "f2::round"]

    for item in items:
        ws.world.files[item].perms[:] = [reader(BOB), {**reader(CAROL), "role": "writer"}]
    asked.clear()
    if again == "works":
        removals.clear()
    await full_sync()
    assert {*items} <= ws.connector._sync_notes.sharing_read, "their sharing was read"
    if again == "works":
        assert not owed() and not asked, "nothing is owed that the list does not answer"
        return
    assert owed() == ["f1::round", "f2::round"] and all(BOB in ws.records.perm_emails(item) for item in items)

    removals.clear()
    await ws.sync()
    assert not owed()
    for item in items:
        assert {BOB, CAROL} & ws.records.perm_emails(item) == {CAROL}


async def test_a_later_check_of_an_item_replaces_the_one_the_questions_left(ws: Workspace) -> None:
    """The check a re-index beside a sync leaves asks by itself: there a refusal is enough. The other item keeps its own."""
    await _nobody_synced_in_a_restricted_drive(ws)
    for item in ("f1", "f2"):
        ws.world.files[item].perms[:] = [reader(CAROL)]
    ws.http.fail("GET", "/drive/v3/files/f[12]", 403, "insufficientFilePermissions", when=lambda r: r.identity == BOB)
    ws.http.fail("GET", "/drive/v3/files/f[12]", 500, "backendError", when=lambda r: r.identity == CAROL)
    leave_group(ws, "team@example.com", BOB)
    leave_group(ws, "team@example.com", CAROL)
    await ws.sync()
    assert ws.sync_points.value("drive_holder_recheck")["items"] == ["f1::round", "f2::round"]
    later = ws.connector._checks_to_list["f1"] = "f1::0a1b2c3d"
    await ws.connector._change_owed_checks(owed={later})
    assert ws.sync_points.value("drive_holder_recheck")["items"] == [later, "f2::round"]
    await ws.sync()
    assert BOB not in ws.records.perm_emails("f1") and {BOB, CAROL} <= ws.records.perm_emails("f2")
    ws.http.clear_faults()
    await ws.sync()
    assert not ws.sync_points.value("drive_holder_recheck")["items"]
    assert all(CAROL in ws.records.perm_emails(item) for item in ("f1", "f2"))


async def test_a_drive_whose_marks_an_earlier_version_lost_is_asked_about_once(ws: Workspace) -> None:
    await _nobody_synced_in_a_restricted_drive(ws)
    stored = next(v for k, v in ws.sync_points.sync_points.items() if k.endswith("shared_drive_restrictions_sd-1"))
    for field in [k for k in stored if k not in ("driveMembersOnly", "domainUsersOnly")]:
        del stored[field]
    for key in [k for k in ws.sync_points.sync_points if k.endswith("shared_drive_holder_round_sd-1")]:
        del ws.sync_points.sync_points[key]
    leave_group(ws, "team@example.com", BOB)

    await ws.sync()
    for item in ("f1", "f2"):
        assert BOB not in ws.records.perm_emails(item) and CAROL in ws.records.perm_emails(item)
    before = len(ws.http.requests)
    await ws.sync()
    assert not _questions(ws, before)


async def test_a_person_who_always_meets_a_rate_limit_does_not_hold_the_questions(ws: Workspace) -> None:
    await _nobody_synced_in_a_restricted_drive(ws)
    leave_group(ws, "team@example.com", BOB)
    ws.http.fail("GET", "/drive/v3/files/f1", 429, "rateLimitExceeded")
    for _ in range(4):
        await ws.sync()
    assert BOB in ws.records.perm_emails("f1") and BOB not in ws.records.perm_emails("f2")
    assert not ws.sync_points.value("shared_drive_holder_round_sd-1")["asking_holders"], "the round is done"
    ws.http.clear_faults()
    await ws.sync()
    assert BOB not in ws.records.perm_emails("f1") and CAROL in ws.records.perm_emails("f1")


async def test_who_was_still_in_a_group_is_asked_when_the_limits_go_during_the_questions(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.ee.permission_sync.google_drive_workspace as drive_permissions

    await _nobody_synced_in_a_restricted_drive(ws)
    monkeypatch.setattr(drive_permissions, "HOLDER_QUESTIONS_A_RUN", 1)
    leave_group(ws, "team@example.com", BOB)
    await ws.sync()
    assert ws.sync_points.value("shared_drive_holder_round_sd-1")["sure_of"] == [CAROL, PARTNER], "still in the group"
    assert not any(opens(ws, PARTNER, item) for item in ("f1", "f2"))
    ws.world.drives["sd-1"]["restrictions"] = {}
    leave_group(ws, "team@example.com", CAROL)
    for _ in range(5):
        await ws.sync()
    assert not any({BOB, CAROL} & ws.records.perm_emails(item) for item in ("f1", "f2"))
    assert not any(opens(ws, PARTNER, item) for item in ("f1", "f2"))


@pytest.mark.parametrize("start", ["stays", "is deleted"])
async def test_a_second_change_in_the_middle_of_the_questions_reaches_every_item(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch, start: str,
) -> None:
    """Two questions a run. The item the second round began at may be gone before it comes by there again."""
    import app.ee.permission_sync.google_drive_workspace as drive_permissions

    await _nobody_synced_in_a_restricted_drive(ws)
    for item in ("f3", "f4", "f5"):
        ws.world.add_item(item, f"{item}.txt", parent="sd-1", perms=[
            {"type": "group", "role": "reader", "emailAddress": "team@example.com"}])
    ws.world.drives["sd-1"]["members"][ALICE] = "organizer"
    await ws.sync()
    del ws.world.drives["sd-1"]["members"][ALICE]
    for _ in range(2):
        await ws.sync()
    items = {"f1", "f2", "f3", "f4", "f5"}
    assert all({BOB, CAROL} <= ws.records.perm_emails(item) for item in items)
    monkeypatch.setattr(drive_permissions, "HOLDER_QUESTIONS_A_RUN", 2)
    leave_group(ws, "team@example.com", BOB)
    await ws.sync()
    leave_group(ws, "team@example.com", CAROL)
    await ws.sync()
    first = ws.sync_points.value("shared_drive_holder_round_sd-1")["round_from"]
    assert first
    if start == "is deleted":
        gone = next(item for item in items if ws.records.records[item].id == first)
        items.remove(gone)
        del ws.records.records[gone]
    for _ in range(8):
        await ws.sync()
    assert not any({BOB, CAROL} & ws.records.perm_emails(item) for item in items)
    assert not ws.sync_points.value("shared_drive_holder_round_sd-1")["asking_holders"]


async def test_a_full_sync_does_not_begin_the_questions_of_a_large_drive_again(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three pages of one item, one page a run, and a full sync before the second: every item is asked about in three."""
    import app.ee.permission_sync.google_drive_workspace as drive_permissions

    await _nobody_synced_in_a_restricted_drive(ws)
    ws.world.add_item("f3", "f3.txt", parent="sd-1", perms=[{"type": "group", "role": "reader", "emailAddress": "team@example.com"}])
    ws.world.drives["sd-1"]["members"][ALICE] = "organizer"
    await ws.sync()
    del ws.world.drives["sd-1"]["members"][ALICE]
    for _ in range(2):
        await ws.sync()
    items = ("f1", "f2", "f3")
    assert all({BOB, CAROL} <= ws.records.perm_emails(item) for item in items)

    monkeypatch.setattr(drive_permissions, "FILTER_CLEANUP_PAGE_SIZE", 1)
    monkeypatch.setattr(drive_permissions, "HOLDER_QUESTIONS_A_RUN", 1)
    leave_group(ws, "team@example.com", BOB)
    asked: list[str] = []
    for full in (False, True, False):
        before = len(ws.http.requests)
        if full:
            ws.sync_points.prepare_full_sync()
            ws.records.begin_full_sync_run(CONNECTOR_ID)
        await ws.sync()
        ws.records.full_sync_seen = None
        asked += dict.fromkeys(item for _, item in _questions(ws, before))
    assert sorted(asked) == sorted(items), "each run asks about the next item"
    assert not any(BOB in ws.records.perm_emails(item) for item in items)
    assert all(CAROL in ws.records.perm_emails(item) for item in items)


async def test_the_questions_of_a_large_drive_are_spread_over_runs_until_all_are_asked(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.ee.permission_sync.google_drive_workspace as drive_permissions

    await _nobody_synced_in_a_restricted_drive(ws)
    monkeypatch.setattr(drive_permissions, "HOLDER_QUESTIONS_A_RUN", 1)
    leave_group(ws, "team@example.com", BOB)
    asked: list[tuple[str, str]] = []
    for left in (1, 0):
        before = len(ws.http.requests)
        await ws.sync()
        asked += _questions(ws, before)
        assert sum(BOB in ws.records.perm_emails(item) for item in ("f1", "f2")) == left
        if left:  # one more leaves before the first is done: both are asked about, on every item
            leave_group(ws, "team@example.com", CAROL)
            monkeypatch.setattr(drive_permissions, "HOLDER_QUESTIONS_A_RUN", 100)
    assert not any({BOB, CAROL} & ws.records.perm_emails(item) for item in ("f1", "f2"))
    before = len(ws.http.requests)
    await ws.sync()
    assert not _questions(ws, before), "and then it is done"


async def test_a_group_that_changes_in_every_run_does_not_keep_the_last_items_from_being_asked_about(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One item a run, and somebody else leaves before each: the questions go on where they stopped."""
    import app.ee.permission_sync.google_drive_workspace as drive_permissions

    more = [f"p{i}@example.com" for i in range(2)]
    for email in more:
        ws.world.add_user(email)
        ws.records.active_users.append(User(id=f"u-{email}", email=email, is_active=True))
    await _nobody_synced_in_a_restricted_drive(ws)
    ws.world.groups["team@example.com"]["members"].extend(more)
    ws.world.add_item("f3", "f3.txt", parent="sd-1", perms=[
        {"type": "group", "role": "reader", "emailAddress": "team@example.com"}])
    ws.world.drives["sd-1"]["members"][ALICE] = "organizer"
    await ws.sync()
    del ws.world.drives["sd-1"]["members"][ALICE]
    await ws.sync()
    await ws.sync()
    items = ("f1", "f2", "f3")
    leavers = [BOB, *more]
    assert all({CAROL, *leavers} <= ws.records.perm_emails(item) for item in items)

    monkeypatch.setattr(drive_permissions, "HOLDER_QUESTIONS_A_RUN", 1)
    asked: list[str] = []
    for gone in leavers:
        leave_group(ws, "team@example.com", gone)
        before = len(ws.http.requests)
        await ws.sync()
        asked += dict.fromkeys(item for _, item in _questions(ws, before))
    assert sorted(asked) == sorted(items), "each run asks about the next item"
    assert not any(BOB in ws.records.perm_emails(item) for item in items), "the first to leave is gone from the last item too"

    for _ in items:
        await ws.sync()
    assert not any(set(leavers) & ws.records.perm_emails(item) for item in items), "a whole round since the last change"
    assert all(CAROL in ws.records.perm_emails(item) for item in items)
    before = len(ws.http.requests)
    await ws.sync()
    assert not _questions(ws, before), "and then it is done"


async def test_limits_applied_to_only_some_of_the_stored_items_are_applied_again(ws: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:
    _team_files(ws)
    ws.world.groups["team@example.com"]["members"][:] = [BOB]  # all of the domain: the group is stored whole
    await ws.sync()
    assert "team@example.com" in ws.records.perm_emails("f1") | {who for who, _, _ in ws.grants("f1")}
    del ws.world.drives["sd-1"]["members"][ALICE]
    ws.world.groups["team@example.com"]["members"].append(PARTNER)
    real, met = type(ws.connector)._drop_grants_the_drive_keeps_out, []

    async def second_fails(self: object, record: FileRecord, drive_id: str) -> None:
        if len(met) == 1:
            raise RuntimeError("the store went away")
        met.append(record.external_record_id)
        await real(self, record, drive_id)

    with monkeypatch.context() as broken:
        broken.setattr(type(ws.connector), "_drop_grants_the_drive_keeps_out", second_fails)
        await ws.sync()
    assert len(met) == 1 and ws.incomplete

    met.clear()

    async def seen(self: object, record: FileRecord, drive_id: str) -> None:
        met.append(record.external_record_id)
        await real(self, record, drive_id)

    monkeypatch.setattr(type(ws.connector), "_drop_grants_the_drive_keeps_out", seen)
    await ws.sync()
    assert {"f1", "f2"} <= set(met), "the next run applies them to every item"
    for item in ("f1", "f2"):
        assert ws.grants(item) == {(BOB, "USER", "READ")}, "the group holds an outsider now, so only its other people stay"
    met.clear()
    await ws.sync()
    assert not met, "and once"


@pytest.mark.parametrize("fresh", [False, True], ids=["same instance", "another instance"])
async def test_a_reindex_of_a_folder_that_turned_limited_leaves_what_is_below_it_to_the_next_run(ws: Workspace, fresh: bool) -> None:
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "reader"})
    ws.world.folder("dir", "Plans", parent="sd-1")
    ws.world.add_item("f", "x.txt", parent="dir")
    await ws.sync()
    _old_style_grant(ws, "f", BOB)
    ws.world._mutate("dir", lambda: ws.world._bump("dir", inheritedPermissionsDisabled=True))
    old = await _another_instance(ws) if fresh else None
    await ws.connector.reindex_records([ws.records.records["dir"]])

    await ws.sync()

    assert not reaches(ws, BOB, "f"), "the limit cuts Bob out of everything below"
    assert reaches(ws, ALICE, "f"), "a Manager keeps it"
    if old:
        await old.cleanup()


async def test_members_only_a_non_member_who_joins_a_kept_group_gets_nothing(ws: Workspace) -> None:
    ws.world.add_user(CAROL)
    ws.world.add_group("eng@example.com", [BOB])
    ws.world.add_group("kept@example.com", [BOB])
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", "eng@example.com": "reader"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[
        {"type": "group", "role": "reader", "emailAddress": "kept@example.com"},
    ])
    await ws.sync()
    assert "kept@example.com" in f1_people(ws) and CAROL not in f1_people(ws)

    join_group(ws, "kept@example.com", CAROL)
    before = len(ws.http.requests)
    await ws.sync()

    assert drive_listings(ws, before) > 0
    assert "kept@example.com" not in f1_people(ws) and CAROL not in f1_people(ws) and BOB in f1_people(ws)


async def test_a_person_who_leaves_a_members_only_drive_loses_their_own_shares_on_the_next_run(ws: Workspace) -> None:
    ws.world.add_user(CAROL)
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", CAROL: "reader"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[{"type": "user", "role": "writer", "emailAddress": CAROL}])
    await ws.sync()
    assert CAROL in f1_people(ws)

    del ws.world.drives["sd-1"]["members"][CAROL]  # the drive's change log names the member's removal, not its items
    before = len(ws.http.requests)
    await ws.sync()

    assert drive_listings(ws, before) > 0, "the drive is read again: who it keeps out changed"
    assert CAROL not in f1_people(ws)


async def test_a_person_who_leaves_a_members_only_drive_loses_their_share_when_only_a_reader_reads_it_again(
    ws: Workspace,
) -> None:
    ws.world.add_user(CAROL)
    ws.records.active_users.append(User(id="u-carol", email=CAROL, is_active=True))
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", BOB: "reader", CAROL: "reader"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[{"type": "user", "role": "writer", "emailAddress": CAROL}])
    await ws.sync()
    assert CAROL in f1_people(ws)

    # Carol leaves, and so does Alice, the only synced organizer: Bob, a reader, reads it again and sees an empty
    # list, so the item keeps its stored grants.
    for person in (ALICE, CAROL):
        del ws.world.drives["sd-1"]["members"][person]
    before = len(ws.http.requests)
    await ws.sync()

    assert drive_listings(ws, before) > 0
    assert CAROL not in f1_people(ws), "the drive keeps out non-members, whatever the item's list"
    assert "f1" in ws.records.records, "the item stays for the drive's members"


async def test_a_group_share_a_non_member_joins_goes_when_only_a_reader_reads_the_drive_again(ws: Workspace) -> None:
    ws.world.add_user(CAROL)
    ws.world.add_group("eng@example.com", [BOB])
    ws.world.add_group("kept@example.com", [BOB])
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", "eng@example.com": "reader"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[
        {"type": "group", "role": "reader", "emailAddress": "kept@example.com"},
    ])
    await ws.sync()
    assert "kept@example.com" in f1_people(ws)

    # Alice, the only synced organizer, leaves: Bob, a reader, reads the drive again and sees an empty list.
    del ws.world.drives["sd-1"]["members"][ALICE]
    join_group(ws, "kept@example.com", CAROL)
    before = len(ws.http.requests)
    await ws.sync()

    assert drive_listings(ws, before) > 0
    assert "kept@example.com" not in f1_people(ws), "Carol, not a member, would reach it through the group"
    # Bob, who read it, has it from the drive. Dana is in no group and nobody's guest.
    assert opens(ws, BOB, "f1") and not any(opens(ws, email, "f1") for email in (CAROL, PARTNER))

    leave_group(ws, "eng@example.com", BOB)
    await ws.sync()
    assert not any(opens(ws, email, "f1") for email in (BOB, CAROL, PARTNER))


DEE = "dee@example.com"


async def test_a_writer_group_split_on_a_relist_with_an_empty_list_keeps_its_passing_members_writers(
    ws: Workspace,
) -> None:
    ws.world.add_user(CAROL)
    # Dee, a drive member through eng, is in a writer group and a reader group, and is not the one relisting.
    ws.world.add_group("eng@example.com", [BOB, DEE])
    ws.world.add_group("kept@example.com", [BOB, DEE])
    ws.world.add_group("readers@example.com", [DEE])
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", "eng@example.com": "reader"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[
        {"type": "group", "role": "writer", "emailAddress": "kept@example.com"},
        {"type": "group", "role": "reader", "emailAddress": "readers@example.com"},
    ])
    await ws.sync()
    assert {("kept@example.com", "GROUP", "WRITE"), ("readers@example.com", "GROUP", "READ")} <= ws.grants("f1")

    # Alice leaves, Carol, not a member, joins both groups, and the relist only ever sees an empty list: the drive
    # does not let its writers share, so Bob, writing through a group, reads no sharing.
    del ws.world.drives["sd-1"]["members"][ALICE]
    for group in ("kept@example.com", "readers@example.com"):
        join_group(ws, group, CAROL)
    ws.world.files["f1"].perm_access = "empty"
    ws.world.files["f1"].meta["capabilities"] = {"canShare": False, "canListChildren": False}
    await ws.sync()

    assert not {"kept@example.com", "readers@example.com", CAROL} & f1_people(ws)
    assert (BOB, "USER", "WRITE") in ws.grants("f1"), "Bob, a member, writes through the group as before"
    assert {g for g in ws.grants("f1") if g[0] == DEE} == {(DEE, "USER", "WRITE")}, (
        "Dee writes through one group and reads through the other: she stays a writer"
    )

    # Another reader-only relist: Bob's own grant from it is a read grant, which must not lower what the split gave.
    ws.world.drives["sd-1"]["members"]["fay@example.com"] = "reader"
    await ws.sync()

    assert {g for g in ws.grants("f1") if g[0] in (BOB, DEE)} == {(BOB, "USER", "WRITE"), (DEE, "USER", "WRITE")}, (
        "the fallback's read grant does not replace Bob's write grant"
    )


async def test_an_audience_grant_goes_when_a_drive_turns_members_only_and_only_a_reader_reads_it_again(
    ws: Workspace,
) -> None:
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", BOB: "reader"})
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[discoverable("domain", domain="example.com")])
    await ws.sync()
    assert "domain-members:example.com" in f1_people(ws)

    ws.world.drives["sd-1"]["restrictions"] = MEMBERS_ONLY
    del ws.world.drives["sd-1"]["members"][ALICE]
    await ws.sync()

    assert "domain-members:example.com" not in f1_people(ws), "a members-only drive is read by its members alone"
    assert "f1" in ws.records.records


async def test_a_members_only_drive_its_last_synced_member_leaves_drops_their_stored_share(ws: Workspace) -> None:
    ws.world.add_user("boss@example.com", suspended=True)
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", "boss@example.com": "organizer"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[{"type": "user", "role": "writer", "emailAddress": ALICE}])
    await ws.sync()
    assert ALICE in f1_people(ws)

    # Alice, the only synced member, leaves: nobody synced lists the drive again.
    del ws.world.drives["sd-1"]["members"][ALICE]
    await ws.sync()

    assert ALICE not in f1_people(ws), "her own share no longer opens a file of a drive she is not in"


async def test_an_external_member_who_leaves_a_members_only_drive_loses_their_share_on_a_reader_only_relist(
    ws: Workspace,
) -> None:
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", BOB: "reader", PARTNER: "reader"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[{"type": "user", "role": "writer", "emailAddress": PARTNER}])
    await ws.sync()
    assert PARTNER in f1_people(ws), "a person outside the account, stored by address"

    for person in (ALICE, PARTNER):
        del ws.world.drives["sd-1"]["members"][person]
    await ws.sync()

    assert PARTNER not in f1_people(ws)


async def test_a_person_who_joins_a_members_only_drive_gets_their_own_shares_on_the_next_run(ws: Workspace) -> None:
    ws.world.add_user(CAROL)
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[{"type": "user", "role": "writer", "emailAddress": CAROL}])
    await ws.sync()
    assert CAROL not in f1_people(ws), "not a member: her share does not open it"

    ws.world.drives["sd-1"]["members"][CAROL] = "reader"
    await ws.sync()

    assert CAROL in f1_people(ws)


def _forget_the_member_list(ws: Workspace, drive_id: str) -> None:
    """A members-only drive synced before its member list was remembered: the restrictions stored, no list."""
    from app.ee.permission_sync.google_drive_workspace import (
        DRIVE_DIRECT_MEMBERS_MARK,
        DRIVE_RESTRICTIONS_SYNC_POINT_PREFIX,
    )

    key = next(k for k in ws.sync_points.sync_points if k.endswith(f"{DRIVE_RESTRICTIONS_SYNC_POINT_PREFIX}{drive_id}"))
    stored = ws.sync_points.sync_points[key]
    stored["group_hashes"] = [h for h in stored.get("group_hashes") or [] if not h.startswith(f"{DRIVE_DIRECT_MEMBERS_MARK}|")]


async def test_a_members_only_drive_synced_before_its_member_list_was_kept_is_read_again_once(ws: Workspace) -> None:
    ws.world.add_user(CAROL)
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", CAROL: "reader"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[{"type": "user", "role": "writer", "emailAddress": CAROL}])
    await ws.sync()
    _forget_the_member_list(ws, "sd-1")
    del ws.world.drives["sd-1"]["members"][CAROL]

    await ws.sync()

    assert CAROL not in f1_people(ws)


async def test_a_member_group_leaving_a_members_only_drive_takes_its_peoples_own_shares_on_the_next_run(
    ws: Workspace,
) -> None:
    ws.world.add_user(CAROL)
    ws.world.add_group("eng@example.com", [CAROL])
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", "eng@example.com": "reader"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[{"type": "user", "role": "writer", "emailAddress": CAROL}])
    await ws.sync()
    assert CAROL in f1_people(ws)

    del ws.world.drives["sd-1"]["members"]["eng@example.com"]  # the group's people are unchanged
    await ws.sync()

    assert CAROL not in f1_people(ws), "a member only through the group no longer opens it"


async def test_a_member_leaving_during_a_run_is_caught_by_the_next_run(ws: Workspace) -> None:
    ws.world.add_user(CAROL)
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", CAROL: "reader"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[{"type": "user", "role": "writer", "emailAddress": CAROL}])
    ws.world.add_item("f2", "notes.txt", parent="sd-1", perms=[{"type": "user", "role": "writer", "emailAddress": CAROL}])
    await ws.sync()
    ws.world.rename("f2", "notes-v2.txt")  # read again this run, after the member list was checked
    real = next(h for m, p, h in ws.http._routes if m == "GET" and p.pattern.endswith("/changes$"))
    left: list[bool] = []

    def changes(req: ApiRequest) -> object:
        if req.query.get("driveId") == "sd-1" and not left:
            left.append(True)
            del ws.world.drives["sd-1"]["members"][CAROL]
        return real(req)

    ws.http.route("GET", r"/drive/v3/changes", changes)
    await ws.sync()
    assert left
    await ws.sync()

    assert CAROL not in f1_people(ws), "the unchanged item is rewritten too"


async def test_a_file_deleted_before_a_relist_drops_the_drive_token_is_still_removed(ws: Workspace) -> None:
    ws.world.add_user(CAROL)
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", CAROL: "reader"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1")
    ws.world.add_item("f2", "old.txt", parent="sd-1")
    await ws.sync()
    assert "f2" in ws.records.records

    # Deleted for good, then a member leaves: the relist drops the drive token that would have reported the delete.
    ws.world.delete("f2")
    del ws.world.drives["sd-1"]["members"][CAROL]
    await ws.sync()

    assert "f2" not in ws.records.records, "the relisted drive's unseen item is checked as removed"
    assert "f1" in ws.records.records


def _drive_point(ws: Workspace, email: str, drive_id: str) -> dict | None:
    user_id = ws.world.users[email].user_id
    return next((v for k, v in ws.sync_points.sync_points.items() if k.endswith(f"drives/{user_id}_{drive_id}")), None)


async def test_a_second_relist_keeps_the_unseen_item_check_the_first_one_owes(ws: Workspace) -> None:
    from app.connectors.sources.google.drive.team.connector import DRIVE_RELISTED

    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1")
    await ws.sync()
    assert (_drive_point(ws, ALICE, "sd-1") or {}).get("pageToken")

    await ws.connector._read_drive_again("sd-1", reseed=False)
    await ws.connector._read_drive_again("sd-1", reseed=False)  # before the first relist's listing completed

    assert (_drive_point(ws, ALICE, "sd-1") or {}).get(DRIVE_RELISTED), "the check is still owed"


async def test_a_relist_that_stops_halfway_loses_no_removal(ws: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whichever of its writes the run stops after, the token or the check of what is missing is still there."""
    from app.connectors.sources.google.drive.team.connector import (
        DRIVE_RELISTED,
        HELD_REMOVED_CHANGES,
    )

    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1")
    await ws.sync()
    points = ws.connector.drive_delta_sync_point
    _drive_point(ws, ALICE, "sd-1")[HELD_REMOVED_CHANGES] = ["gone:4"]
    for name in ("delete_sync_point", "update_sync_point"):
        write = getattr(points, name)

        async def stops(key: str, *args: object, _write: object = write) -> None:
            await _write(key, *args)
            if key.endswith(f"{ws.world.users[ALICE].user_id}_sd-1"):
                raise RuntimeError("the process ends here")

        with monkeypatch.context() as patch:
            patch.setattr(points, name, stops)
            with contextlib.suppress(RuntimeError):
                await ws.connector._read_drive_again("sd-1", reseed=False)
        point = _drive_point(ws, ALICE, "sd-1") or {}
        assert point.get("pageToken") or point.get(DRIVE_RELISTED), name
    assert not point.get(HELD_REMOVED_CHANGES), "a listing from the start counts removals from the start"


async def test_an_undecided_unseen_item_after_a_relist_is_kept_to_check_again(ws: Workspace) -> None:
    from app.connectors.sources.google.drive.team.connector import _Settled

    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1")
    await ws.sync()
    connector = ws.connector
    alice = next(u for u in connector.synced_users if u.email == ALICE)

    async def undecided(*_: object, **__: object) -> object:
        return _Settled.UNDECIDED  # a member group of the drive could not be read

    connector._apply_shared_drive_removal = undecided
    connector._sync_ledger.seen.clear()  # this run's listing did not see f1
    await connector._check_unseen_after_relist("sd-1", alice, None)

    _, parts = await connector._read_undecided(connector._undecided_key(alice, "sd-1"))
    assert any(e.startswith("f1:") for part in parts for e in part), "parked with the undecided removals"


async def test_an_unseen_item_whose_check_raises_undecided_after_a_relist_is_kept_to_check_again(ws: Workspace) -> None:
    from app.connectors.sources.google.drive.team.connector import _RemovalUndecided

    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1")
    await ws.sync()
    connector = ws.connector
    alice = next(u for u in connector.synced_users if u.email == ALICE)

    async def unanswered(*_: object, **__: object) -> object:
        raise _RemovalUndecided("nobody of its audience answered")

    connector._apply_shared_drive_removal = unanswered
    connector._sync_ledger.seen.clear()  # this run's listing did not see f1
    await connector._check_unseen_after_relist("sd-1", alice, None)  # the listing's token can be saved

    _, parts = await connector._read_undecided(connector._undecided_key(alice, "sd-1"))
    assert any(e.startswith("f1:") for part in parts for e in part), "parked with the undecided removals"


async def test_a_dropped_checkpoint_keeps_the_unseen_item_check_a_relist_owes(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.connectors.sources.google.drive.team.connector import DRIVE_RELISTED

    ws.world.add_user(CAROL)
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", CAROL: "reader"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1")
    await ws.sync()
    connector = ws.connector
    with monkeypatch.context() as patch:
        patch.setattr(connector, "_too_many_failed", lambda _failed: True)
        del ws.world.drives["sd-1"]["members"][CAROL]  # a relist drops the token
        await ws.sync()

    assert (_drive_point(ws, ALICE, "sd-1") or {}).get(DRIVE_RELISTED), "the check the relist owes is kept"


@pytest.mark.parametrize("read", ["changes", "listing"])
async def test_a_file_deleted_after_too_many_failed_goes_though_the_run_stopped_there(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """The drive is listed again from the start, and that names no file that is gone: the check of what is missing does,
    whichever of its writes the run ends after."""
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer"}, MEMBERS_ONLY)
    for file_id in ("f1", "f2"):
        ws.world.add_item(file_id, f"{file_id}.txt", parent="sd-1")
    await ws.sync()
    points = ws.connector.drive_delta_sync_point
    if read == "listing":
        await ws.connector._read_drive_again("sd-1", reseed=False)
    with monkeypatch.context() as patch:
        patch.setattr(ws.connector, "_too_many_failed", lambda _failed: True)
        for name in ("delete_sync_point", "update_sync_point"):
            write = getattr(points, name)

            async def ends(key: str, *args: object, _write: object = write) -> None:
                if ws.world.files["f1"].deleted:
                    raise RuntimeError("the process has ended")
                await _write(key, *args)
                if key.endswith(f"{ws.world.users[ALICE].user_id}_sd-1"):
                    ws.world.delete("f1")

            patch.setattr(points, name, ends)
        with contextlib.suppress(Exception):
            await ws.sync()
    assert ws.world.files["f1"].deleted and "f1" in ws.records.records

    await ws.sync()

    assert "f1" not in ws.records.records and "f2" in ws.records.records


async def relisted(ws: Workspace) -> bool:
    before = len(ws.http.requests)
    await ws.sync()
    return drive_listings(ws, before) > 0


async def test_an_outsider_joining_a_group_kept_whole_loses_the_group_grant_on_the_next_run(ws: Workspace) -> None:
    domain_drive(ws, {"team@example.com": [BOB, CAROL]})
    await ws.sync()
    assert ws.grants("f1") == {("team@example.com", "GROUP", "WRITE")}

    join_group(ws, "team@example.com", PARTNER)

    assert await relisted(ws)
    assert ws.grants("f1") == {(BOB, "USER", "WRITE"), (CAROL, "USER", "WRITE")}


async def test_a_person_leaving_an_expanded_group_loses_their_individual_grant(ws: Workspace) -> None:
    domain_drive(ws, {"mixed@example.com": [BOB, CAROL, PARTNER]})
    await ws.sync()
    assert ws.grants("f1") == {(BOB, "USER", "WRITE"), (CAROL, "USER", "WRITE")}

    leave_group(ws, "mixed@example.com", CAROL)

    assert await relisted(ws)
    assert ws.grants("f1") == {(BOB, "USER", "WRITE")}


async def test_a_person_leaving_a_member_group_loses_their_direct_share(ws: Workspace) -> None:
    ws.world.add_user(CAROL)
    ws.world.add_group("eng@example.com", [BOB, CAROL])
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", "eng@example.com": "writer"}, MEMBERS_ONLY)
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[
        {"type": "user", "role": "writer", "emailAddress": BOB},
        {"type": "user", "role": "writer", "emailAddress": CAROL},
    ])
    await ws.sync()
    assert f1_people(ws) == {BOB, CAROL}

    leave_group(ws, "eng@example.com", CAROL)

    assert await relisted(ws)
    assert f1_people(ws) == {BOB}


async def test_groups_that_did_not_change_cost_no_relist(ws: Workspace) -> None:
    domain_drive(ws, {"team@example.com": [BOB, CAROL]})
    await ws.sync()
    assert not await relisted(ws)
    assert not await relisted(ws)
    assert ws.grants("f1") == {("team@example.com", "GROUP", "WRITE")}


async def test_an_unrestricted_drive_records_nothing_about_its_groups(ws: Workspace) -> None:
    ws.world.add_group("team@example.com", [BOB, CAROL])
    ws.world.add_user(CAROL)
    ws.world.add_drive("sd-1", "Board", {ALICE: "organizer", BOB: "writer"})
    ws.world.add_item("f1", "plan.txt", parent="sd-1", perms=[
        {"type": "group", "role": "writer", "emailAddress": "team@example.com"},
    ])
    await ws.sync()
    join_group(ws, "team@example.com", PARTNER)
    assert not await relisted(ws)
    assert not [w for k, w in ws.sync_points.writes if "shared_drive_restrictions_sd-1" in k and w.get("group_hashes")]


# --- discoverable shares: the rest of the lifecycle ---------------------------

async def test_a_suspended_person_is_in_the_audience_again_when_reinstated(ws: Workspace) -> None:
    await ws.sync()
    ws.world.users[BOB].suspended = True
    await ws.sync()
    assert BOB not in {m.email for m in ws.records.user_groups["workspace-members"][1]}
    ws.world.users[BOB].suspended = False
    await ws.sync()
    assert BOB in {m.email for m in ws.records.user_groups["workspace-members"][1]}


async def test_a_share_turned_off_loses_its_audience_grant(ws: Workspace) -> None:
    ws.world.add_item("f", "x.txt", parent="root-alice", owner=ALICE, perms=[discoverable("anyone")])
    await ws.sync()
    assert ("workspace-members", "GROUP", "READ") in ws.grants("f")

    def off() -> None:
        ws.world.files["f"].perms = []

    ws.world._mutate("f", off)
    await ws.sync()
    assert ("workspace-members", "GROUP", "READ") not in ws.grants("f")


async def test_a_limited_item_whose_permissions_cannot_be_read_stops_inheriting_what_a_folder_above_it_shares(ws: Workspace) -> None:
    ws.world.add_item("f", "x.txt", parent="root-alice", owner=ALICE, perms=[discoverable("anyone")])
    await ws.sync()
    assert "f" not in ws.records.stopped_inheriting

    ws.world._mutate("f", lambda: ws.world._bump("f", inheritedPermissionsDisabled=True))
    ws.http.fail("GET", "/drive/v3/files/f/permissions", 500, "backendError")
    await ws.sync()

    assert "f" in ws.records.stopped_inheriting  # known from its metadata: a limited item inherits nothing
    assert any(g[1] == "USER" for g in ws.grants("f"))
    # nothing above it is shared with the audience, so the grant is the item's own share and stays
    assert ("workspace-members", "GROUP", "READ") in ws.grants("f")


async def test_an_unreadable_limited_item_whose_folders_above_cannot_be_read_loses_its_audience_grants(ws: Workspace) -> None:
    ws.world.folder("dir", "Team", parent="root-alice", owner=ALICE)
    ws.world.add_item("f", "x.txt", parent="dir", owner=ALICE, perms=[discoverable("anyone")])
    await ws.sync()

    async def unreadable(record: object) -> list:
        raise RuntimeError("graph unavailable")

    ws.records.get_groups_with_access_to_record = unreadable
    ws.world._mutate("f", lambda: ws.world._bump("f", inheritedPermissionsDisabled=True))
    ws.http.fail("GET", "/drive/v3/files/f/permissions", 500, "backendError")
    await ws.sync()

    # Nothing above shares it, but that could not be read: the grant may have come from above, so it goes.
    assert ("workspace-members", "GROUP", "READ") not in ws.grants("f")
    assert any(g[1] == "USER" for g in ws.grants("f"))


async def test_an_unreadable_limited_item_loses_an_audience_grant_a_folder_above_it_holds_until_it_is_read(
    ws: Workspace,
) -> None:
    ws.world.folder("dir", "Team", parent="root-alice", owner=ALICE, perms=[discoverable("anyone")])
    ws.world.add_item("f", "x.txt", parent="dir", owner=ALICE)
    await ws.sync()
    assert ("workspace-members", "GROUP", "READ") in ws.grants("f"), "the list names what the item inherits"

    ws.world._mutate("f", lambda: ws.world._bump("f", inheritedPermissionsDisabled=True))
    ws.http.fail("GET", "/drive/v3/files/f/permissions", 500, "backendError")
    await ws.sync()

    # the stored grant may be the folder's share, which a limited item no longer gets
    assert ("workspace-members", "GROUP", "READ") not in ws.grants("f")
    assert any(g[1] == "USER" for g in ws.grants("f")), "what else is stored stays"
    assert ("workspace-members", "GROUP", "READ") in ws.grants("dir")


async def test_a_shared_drive_reader_gets_no_grant_of_its_own_when_a_manager_can_list_the_item(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "reader"})
    ws.world.folder("dir", "Plans", parent="sd-1")
    ws.world.add_item("f", "x.txt", parent="dir")
    await ws.sync()

    # Bob reads as a member of the drive: through the folder, so a limit on it cuts him out as Google does.
    assert BOB not in ws.records.perm_emails("f")
    assert BOB not in ws.records.perm_emails("dir")
    assert ws.records.records["f"].inherit_permissions is True


async def test_a_reader_cut_out_by_a_limited_folder_keeps_no_grant_below_it(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "reader"})
    ws.world.folder("dir", "Plans", parent="sd-1")
    ws.world.add_item("f", "x.txt", parent="dir")
    await ws.sync()

    ws.world._mutate("dir", lambda: ws.world._bump("dir", inheritedPermissionsDisabled=True))
    await ws.sync()

    assert ws.records.records["dir"].inherit_permissions is False
    assert BOB not in ws.records.perm_emails("dir")
    assert BOB not in ws.records.perm_emails("f"), "only the folder's own grants and its Managers reach below a limit"


async def test_a_drive_with_no_manager_gives_its_reading_members_no_grant_that_outlasts_a_limited_folder(
    ws: Workspace, caplog: pytest.LogCaptureFixture
) -> None:
    ws.world.add_drive("sd-1", "Team", {ALICE: "reader", BOB: "reader"})
    ws.world.folder("dir", "Plans", parent="sd-1")
    ws.world.add_item("f", "x.txt", parent="dir")
    await ws.sync()
    assert BOB not in ws.records.perm_emails("f") and reaches(ws, BOB, "f"), "a member, through the drive"
    assert sum(
        "sd-1 has no active member who can read its items' sharing" in r.getMessage() for r in caplog.records
    ) == 1, "once per run"

    ws.world._mutate("dir", lambda: ws.world._bump("dir", inheritedPermissionsDisabled=True))
    await ws.sync()

    assert not reaches(ws, BOB, "f") and not reaches(ws, ALICE, "f"), "the limit cuts both members out"
    assert not reaches(ws, BOB, "dir")


async def test_a_reading_member_loses_a_grant_of_their_own_stored_by_an_earlier_sync_when_no_manager_can_list(
    ws: Workspace,
) -> None:
    ws.world.add_drive("sd-1", "Team", {ALICE: "reader", BOB: "reader"})
    ws.world.folder("dir", "Plans", parent="sd-1")
    ws.world.add_item("f", "x.txt", parent="dir")
    await ws.sync()
    # As an earlier version stored it: Bob's own grant on the item, standing in for his membership.
    ws.records.permissions["f"] = [Permission(email=BOB, type=PermissionType.READ, entity_type=EntityType.USER)]

    ws.world.rename("f", "y.txt")
    ws.world._mutate("dir", lambda: ws.world._bump("dir", inheritedPermissionsDisabled=True))
    await ws.sync()

    assert BOB not in ws.records.perm_emails("f")
    assert not reaches(ws, BOB, "f"), "the limit cuts him out"


async def test_a_drive_reader_with_a_write_grant_of_their_own_keeps_it_when_nobody_can_list(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Team", {ALICE: "reader", BOB: "reader"})
    ws.world.folder("dir", "Plans", parent="sd-1")
    ws.world.add_item("f", "x.txt", parent="dir", perms=[{"type": "user", "role": "writer", "emailAddress": BOB}])
    await ws.sync()
    assert (BOB, "USER", "WRITE") in ws.grants("f"), "Bob, a writer, read the item's sharing"

    # The drive stops letting writers share: nobody can list the item any more, and Bob still edits it.
    ws.world.files["f"].meta["capabilities"] = {"canShare": False, "canListChildren": False}
    ws.world.rename("f", "y.txt")
    await ws.sync()

    assert (BOB, "USER", "WRITE") in ws.grants("f"), "his own grant gives more than the drive's reader role"
    assert reaches(ws, BOB, "f")


def _old_style_grant(ws: Workspace, external_id: str, email: str) -> None:
    """A reader's own grant on an item, as an earlier version stored it to stand in for their drive membership."""
    ws.records.permissions[external_id] = [
        *ws.records.permissions.get(external_id, []),
        Permission(email=email, type=PermissionType.READ, entity_type=EntityType.USER),
    ]


def _as_before_the_upgrade(ws: Workspace) -> None:
    """No mark that the drives were listed again once (the key is spelled out, as an earlier version has none)."""
    for key in [k for k in ws.sync_points.sync_points if k.endswith("stand_in_grants_cleared")]:
        del ws.sync_points.sync_points[key]


async def test_a_folder_turning_limited_takes_an_old_style_grant_off_the_items_below_it(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "reader"})
    ws.world.folder("dir", "Plans", parent="sd-1")
    ws.world.folder("sub", "Sub", parent="dir")
    ws.world.add_item("f", "x.txt", parent="sub")
    await ws.sync()
    _old_style_grant(ws, "f", BOB)
    assert reaches(ws, BOB, "f")

    # The changes feed reports the folder alone.
    ws.world._mutate("dir", lambda: ws.world._bump("dir", inheritedPermissionsDisabled=True))
    await ws.sync()

    assert BOB not in ws.records.perm_emails("f")
    assert not reaches(ws, BOB, "f") and not reaches(ws, BOB, "sub"), "the limit cuts Bob out of everything below"
    assert reaches(ws, ALICE, "f"), "a Manager keeps it"


async def test_the_items_below_a_folder_turning_limited_are_checked_over_several_runs_past_the_bound(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.ee.permission_sync.google_drive_workspace as drive_permissions

    monkeypatch.setattr(drive_permissions, "LIMITED_SUBTREE_MAX_CHECKS", 1)
    carol = "carol@example.com"
    ws.world.add_user(carol)
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "reader", carol: "reader"})
    ws.world.folder("dir", "Plans", parent="sd-1")
    ws.world.add_item("f1", "a.txt", parent="dir", perms=[reader(BOB)])  # his own grants, which the limit keeps
    ws.world.add_item("f2", "b.txt", parent="dir", perms=[reader(BOB)])
    ws.world.add_item("f3", "c.txt", parent="dir")
    await ws.sync()
    _old_style_grant(ws, "f3", carol)

    ws.world._mutate("dir", lambda: ws.world._bump("dir", inheritedPermissionsDisabled=True))
    await ws.sync()
    # Every member's own grant below the folder goes at once, so nothing a grant does not name stays open;
    # the bound only paces giving back the grants the lists name: one this run.
    assert carol not in ws.records.perm_emails("f3")
    # Ids are random, so which item is read first is too: at most one has his grant back.
    assert sum(BOB in ws.records.perm_emails(f) for f in ("f1", "f2")) <= 1
    assert (await ws.connector._load_limited_pending())[("sd-1", "dir")]["after"] is not None, "one read this run"

    await ws.sync()  # nothing changed at the source: the rest is read from the checkpoint, one item a run
    await ws.sync()
    assert BOB in ws.records.perm_emails("f1") and BOB in ws.records.perm_emails("f2")
    assert carol not in ws.records.perm_emails("f3")


async def test_no_member_keeps_a_stand_in_grant_below_a_limited_folder_past_the_run_it_turned_limited(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.ee.permission_sync.google_drive_workspace as drive_permissions

    monkeypatch.setattr(drive_permissions, "LIMITED_SUBTREE_MAX_CHECKS", 1)
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "reader"})
    ws.world.folder("dir", "Plans", parent="sd-1")
    items = [f"f{i}" for i in range(5)]
    for item in items:
        ws.world.add_item(item, f"{item}.txt", parent="dir")
    await ws.sync()
    for item in items:
        _old_style_grant(ws, item, BOB)

    ws.world._mutate("dir", lambda: ws.world._bump("dir", inheritedPermissionsDisabled=True))
    await ws.sync()

    # However many items lie below, the bound does not leave any open to him for another run.
    assert not any(reaches(ws, BOB, item) for item in items)


async def test_a_descendant_a_manager_got_no_list_for_waits_and_gets_its_direct_grant_back(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "reader"})
    ws.world.folder("dir", "Plans", parent="sd-1")
    ws.world.add_item("f1", "a.txt", parent="dir", perms=[reader(BOB)])  # his own grant, which the limit keeps
    await ws.sync()
    assert BOB in ws.records.perm_emails("f1")

    _viewer_list_for(ws, "f1", ALICE, [])  # the Manager's read comes back empty: not a list
    ws.world._mutate("dir", lambda: ws.world._bump("dir", inheritedPermissionsDisabled=True))
    await ws.sync()
    assert ws.incomplete

    _viewer_list_for(ws, "f1", "nobody@example.com", [])  # reads answer as usual again
    await ws.sync()
    assert BOB in ws.records.perm_emails("f1"), "the list names him, so his grant comes back"


async def test_a_descendant_whose_read_keeps_failing_holds_back_none_after_it(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "reader"})
    ws.world.folder("dir", "Plans", parent="sd-1")
    ws.world.add_item("a", "a.txt", parent="dir", perms=[reader(BOB)])
    ws.world.add_item("b", "b.txt", parent="dir", perms=[reader(BOB)])  # his own grants, which the limit keeps
    await ws.sync()
    a_id, b_id = ws.records.records["a"].id, ws.records.records["b"].id
    first, second = sorted([("a", a_id), ("b", b_id)], key=lambda t: t[1])
    _viewer_list_for(ws, first[0], ALICE, [])  # whichever is read first never gets a list from its Manager

    ws.world._mutate("dir", lambda: ws.world._bump("dir", inheritedPermissionsDisabled=True))
    await ws.sync()

    assert BOB in ws.records.perm_emails(second[0]), "read after the one that failed, in the same run"
    assert BOB not in ws.records.perm_emails(first[0]), "not read yet: nothing given back from no list"
    pending = await ws.connector._load_limited_pending()
    assert pending[("sd-1", "dir")]["retry"] == [first[1]], "kept to read again, though the cursor went past it"

    _viewer_list_for(ws, first[0], "nobody@example.com", [])  # reads answer as usual again
    await ws.sync()
    assert BOB in ws.records.perm_emails(first[0])
    assert ("sd-1", "dir") not in await ws.connector._load_limited_pending()


async def test_a_descendant_check_that_fails_still_spends_the_runs_bound(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.ee.permission_sync.google_drive_workspace as drive_permissions

    monkeypatch.setattr(drive_permissions, "LIMITED_SUBTREE_MAX_CHECKS", 1)
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "reader"})
    for d in ("dirA", "dirB"):
        ws.world.folder(d, d, parent="sd-1")
        ws.world.add_item(f"{d}-1", "x.txt", parent=d)
    await ws.sync()

    ws.http.fail("GET", "/drive/v3/files/dirA-1/permissions", 500, "backendError", when=lambda r: r.identity == ALICE)
    for d in ("dirA", "dirB"):
        ws.world._mutate(d, lambda d=d: ws.world._bump(d, inheritedPermissionsDisabled=True))
    before = len(ws.http.requests)
    await ws.sync()

    assert not [r for r in ws.http.requests[before:] if r.path == "/drive/v3/files/dirB-1/permissions"], (
        "the one check this run was spent on dirA's item, though it failed"
    )


async def test_a_folder_the_bound_never_reached_stays_pending_until_it_is_checked(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.ee.permission_sync.google_drive_workspace as drive_permissions

    monkeypatch.setattr(drive_permissions, "LIMITED_SUBTREE_MAX_CHECKS", 1)
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "reader"})
    for folder, item in (("dir-a", "fa"), ("dir-b", "fb")):
        ws.world.folder(folder, folder, parent="sd-1")
        ws.world.add_item(item, f"{item}.txt", parent=folder)
    await ws.sync()
    _old_style_grant(ws, "fa", BOB)
    _old_style_grant(ws, "fb", BOB)

    for folder in ("dir-a", "dir-b"):
        ws.world._mutate(folder, lambda folder=folder: ws.world._bump(folder, inheritedPermissionsDisabled=True))
    await ws.sync()  # dir-a's item uses the whole bound; dir-b is not reached
    await ws.sync()

    assert not reaches(ws, BOB, "fa") and not reaches(ws, BOB, "fb")


async def test_a_member_a_group_grant_admits_keeps_their_grant_below_a_folder_turning_limited(ws: Workspace) -> None:
    ws.world.add_group("team@example.com", [BOB])
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "reader"})
    ws.world.folder("dir", "Plans", parent="sd-1")
    ws.world.add_item("f", "x.txt", parent="dir", perms=[{"type": "group", "role": "reader", "emailAddress": "team@example.com"}])
    await ws.sync()
    _old_style_grant(ws, "f", BOB)

    ws.world._mutate("dir", lambda: ws.world._bump("dir", inheritedPermissionsDisabled=True))
    await ws.sync()

    # His own grant stood in for membership and goes; the item's group grant, which admits him, stays.
    assert ("team@example.com", "GROUP", "READ") in ws.grants("f")
    assert BOB in {m.email for m in ws.records.user_groups["team@example.com"][1]}


async def test_a_manager_keeps_their_grant_on_a_limited_folder_below_one_turning_limited(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "reader"})
    ws.world.folder("dir", "Plans", parent="sd-1")
    ws.world.folder("sub", "Sub", parent="dir").meta["inheritedPermissionsDisabled"] = True
    ws.world.add_item("f", "x.txt", parent="sub")
    await ws.sync()
    assert ALICE in ws.records.perm_emails("sub"), "a limited folder stores its Managers"

    ws.world._mutate("dir", lambda: ws.world._bump("dir", inheritedPermissionsDisabled=True))
    await ws.sync()

    assert ALICE in ws.records.perm_emails("sub") and reaches(ws, ALICE, "f"), "Managers keep access through limits"


async def test_a_direct_grant_below_a_folder_turning_limited_stays(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "reader"})
    ws.world.folder("dir", "Plans", parent="sd-1")
    ws.world.add_item("f", "x.txt", parent="dir", perms=[reader(BOB)])
    await ws.sync()

    ws.world._mutate("dir", lambda: ws.world._bump("dir", inheritedPermissionsDisabled=True))
    await ws.sync()

    assert reaches(ws, BOB, "f"), "his own grant on the item, which the Manager's list names"


async def test_the_first_sync_after_the_upgrade_replaces_old_style_grants(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "reader"})
    ws.world.folder("dir", "Plans", parent="sd-1")
    ws.world.add_item("f", "x.txt", parent="dir")
    ws.world.folder("locked", "Locked", parent="sd-1").meta["inheritedPermissionsDisabled"] = True
    ws.world.add_item("g", "y.txt", parent="locked")
    await ws.sync()
    # As an earlier version left them: Bob's own grants, one on an item he still reads through the drive, one below
    # a folder that was already limited.
    _old_style_grant(ws, "f", BOB)
    _old_style_grant(ws, "g", BOB)
    _as_before_the_upgrade(ws)

    await ws.sync()

    assert BOB not in ws.records.perm_emails("f") and reaches(ws, BOB, "f"), "through the drive, not a grant of his own"
    assert BOB not in ws.records.perm_emails("g") and not reaches(ws, BOB, "g")
    assert reaches(ws, ALICE, "g")

    _old_style_grant(ws, "f", BOB)
    await ws.sync()
    assert BOB in ws.records.perm_emails("f"), "once per drive: the next run does not list it again"


async def test_a_reader_whose_membership_a_member_group_hides_gets_no_grant_of_their_own(ws: Workspace) -> None:
    ws.world.add_group("eng@example.com", [BOB])
    ws.world.add_drive("sd-1", "Team", {"eng@example.com": "reader"})  # no Manager: the reader's own read decides
    ws.world.folder("dir", "Plans", parent="sd-1")
    ws.world.add_item("f", "x.txt", parent="dir")
    ws.world.unlistable_groups["eng@example.com"] = 403
    await ws.sync()

    # Bob may be a member through eng@, which cannot be listed: neither a grant of his own nor none is safe yet.
    assert BOB not in ws.records.perm_emails("f")
    assert ws.incomplete

    del ws.world.unlistable_groups["eng@example.com"]
    await ws.sync()
    assert not ws.incomplete
    # A member through eng@: he reaches it from the drive (its record group grants eng@), not a grant of his own.
    assert "f" in ws.records.records and BOB not in ws.records.perm_emails("f")
    assert ws.records.records["f"].inherit_permissions and ws.records.records["dir"].inherit_permissions


async def test_a_person_a_my_drive_limited_folder_lists_for_its_metadata_only_gets_no_grant(ws: Workspace) -> None:
    carol = "carol@example.com"
    ws.world.add_user(carol)
    # Google lists a person the limit cut out with view "metadata" and role reader
    # (https://developers.google.com/workspace/drive/api/guides/limited-expansive-access).
    ws.world.folder("locked", "Locked", parent="root-alice", owner=ALICE, perms=[
        {"type": "user", "role": "reader", "emailAddress": carol},
        {"type": "user", "role": "reader", "emailAddress": BOB, "view": "metadata"},
    ]).meta["inheritedPermissionsDisabled"] = True
    await ws.sync()

    assert carol in ws.records.perm_emails("locked")
    assert BOB not in ws.records.perm_emails("locked"), "he sees its name, not its content"
    fields = [r.query.get("fields", "") for r in ws.http.requests if r.path == "/drive/v3/files/locked/permissions"]
    assert fields and all("view" in f for f in fields), "the read asks for each entry's view"


def _viewer_list_for(ws: Workspace, file_id: str, reader_email: str, entries: list[dict]) -> None:
    """The reader's permission read of the item answers these entries (a list a Viewer is not given in full);
    anyone else's is as usual."""
    real = next(h for m, p, h in ws.http._routes if m == "GET" and p.pattern == r"^/drive/v3/files/([^/]+)/permissions$")

    def answer(req: ApiRequest) -> object:
        if req.identity == reader_email and req.path == f"/drive/v3/files/{file_id}/permissions":
            return {"permissions": entries}
        return real(req)

    ws.http.route("GET", r"/drive/v3/files/([^/]+)/permissions", answer)  # the latest route matching wins


async def test_a_viewers_list_of_a_shared_drive_item_is_read_again_by_one_who_can_read_sharing(ws: Workspace) -> None:
    carol, dana = "carol@example.com", "dana@example.com"
    ws.world.add_user(carol)
    ws.world.add_user(dana)
    ws.world.add_drive("sd-1", "Team", {BOB: "reader", dana: "organizer"})
    ws.world.add_item("f", "x.txt", parent="sd-1", perms=[reader(carol)])
    # A Viewer "can't access detailed file permissions" (ref-roles), so whatever it is given is not the item's list.
    _viewer_list_for(ws, "f", BOB, [{"id": "p-bob", "type": "user", "role": "reader", "emailAddress": BOB}])
    await ws.sync()

    assert carol in ws.records.perm_emails("f"), "read as Dana, a Manager"
    assert BOB not in ws.records.perm_emails("f"), "a member: through the drive"


async def test_with_no_manager_a_contributor_reads_a_shared_drive_items_sharing(ws: Workspace) -> None:
    carol, erin = "carol@example.com", "erin@example.com"
    ws.world.add_user(carol)
    ws.world.add_user(erin)
    # No Manager; Erin, a Contributor (writer), "can access detailed file permissions" (ref-roles).
    ws.world.add_drive("sd-1", "Team", {BOB: "reader", erin: "writer"})
    ws.world.add_item("f", "x.txt", parent="sd-1", perms=[reader(carol)])
    await ws.sync()

    assert carol in ws.records.perm_emails("f"), "her direct grant is learned from Erin's read"


async def test_a_viewer_of_another_organizations_shared_drive_keeps_the_list_they_read(ws: Workspace) -> None:
    carol = "carol@partner.example"
    ws.world.add_drive("sd-x", "Partner", {ALICE: "reader"})
    ws.world.drives["sd-x"]["foreign"] = True
    ws.world.add_item("x", "x.txt", parent="sd-x", perms=[reader(ALICE), reader(carol)])
    ws.world.files["x"].perm_access = "all"
    # Its member list is another organization's: this admin is refused it.
    ws.http.fail("GET", "/drive/v3/files/sd-x/permissions", 403, "insufficientFilePermissions",
                 when=lambda r: r.query.get("useDomainAdminAccess") == "true")
    await ws.sync()

    assert ALICE in ws.records.perm_emails("x")
    assert not ws.incomplete


async def test_a_folder_turning_limited_in_another_organizations_drive_leaves_the_run_complete(ws: Workspace) -> None:
    ws.world.add_drive("sd-x", "Partner", {ALICE: "fileOrganizer"})  # she can share it, so its list is hers to read
    ws.world.drives["sd-x"]["foreign"] = True
    ws.world.folder("dir", "Plans", parent="sd-x", perms=[reader(ALICE)])
    ws.http.fail("GET", "/drive/v3/files/sd-x/permissions", 403, "insufficientFilePermissions",
                 when=lambda r: r.query.get("useDomainAdminAccess") == "true")
    await ws.sync()
    ws.records.records["dir"].inherit_permissions = True  # stored while it inherited

    ws.world._mutate("dir", lambda: ws.world._bump("dir", inheritedPermissionsDisabled=True))
    before = len(ws.http.requests)
    await ws.sync()
    await ws.sync()

    assert not ws.incomplete, "its members are not the admin's to read, so nothing waits on them"
    assert not [
        r for r in ws.http.requests[before:]
        if r.path == "/drive/v3/files/sd-x/permissions" and r.query.get("useDomainAdminAccess") == "true"
    ]
    assert ALICE in ws.records.perm_emails("dir")


async def _stripped_folder_waiting_on_f1(ws: Workspace) -> None:
    """A folder in sd-1 turned limited: the members' own grants below it are gone, and f1's direct grant to Bob waits
    to be given back, since its Manager's read keeps coming back with no list."""
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "reader"})
    ws.world.folder("dir", "Plans", parent="sd-1")
    ws.world.add_item("f1", "a.txt", parent="dir", perms=[reader(BOB)])
    await ws.sync()
    _viewer_list_for(ws, "f1", ALICE, [])
    ws.world._mutate("dir", lambda: ws.world._bump("dir", inheritedPermissionsDisabled=True))
    await ws.sync()
    assert BOB not in ws.records.perm_emails("f1")
    assert (await ws.connector._load_limited_pending())[("sd-1", "dir")]["stripped"]


def _drives_listing_short(ws: Workspace) -> None:
    """The admin's drives.list answers with no drives; drives.get still finds each."""
    ws.http.route("GET", r"/drive/v3/drives", lambda req: {"drives": []})


async def test_a_settling_folder_outlives_a_short_drive_listing_and_gets_its_grants_back(ws: Workspace) -> None:
    await _stripped_folder_waiting_on_f1(ws)
    _viewer_list_for(ws, "f1", "nobody@example.com", [])  # reads answer as usual again
    _drives_listing_short(ws)
    await ws.sync()
    ws.http.route("GET", r"/drive/v3/drives", ws.world._drives_list)
    await ws.sync()

    assert BOB in ws.records.perm_emails("f1"), "the list names him: his grant comes back"


async def test_a_settling_folder_whose_drive_cannot_be_checked_waits_and_reads_no_members(ws: Workspace) -> None:
    await _stripped_folder_waiting_on_f1(ws)
    _drives_listing_short(ws)
    ws.http.fail("GET", "/drive/v3/drives/sd-1", 500, "backendError")
    before = len(ws.http.requests)
    await ws.sync()

    assert ("sd-1", "dir") in await ws.connector._load_limited_pending()
    assert ws.incomplete, "grants to give back are waiting on it"
    assert not [r for r in ws.http.requests[before:] if r.path == "/drive/v3/files/sd-1/permissions"]


async def test_a_settling_folder_of_a_deleted_drive_is_dropped(ws: Workspace) -> None:
    await _stripped_folder_waiting_on_f1(ws)
    del ws.world.drives["sd-1"]
    await ws.sync()

    assert ("sd-1", "dir") not in await ws.connector._load_limited_pending()


async def test_a_shared_drives_member_list_is_read_once_a_run_for_all_its_items(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "reader"})
    for i in range(4):
        ws.world.add_item(f"f{i}", f"{i}.txt", parent="sd-1")
    await ws.sync()

    admin_reads = [
        r for r in ws.http.requests
        if r.path == "/drive/v3/files/sd-1/permissions" and r.query.get("useDomainAdminAccess") == "true"
    ]
    assert len(admin_reads) == 1


async def test_a_manager_group_the_directory_will_not_list_keeps_a_members_stored_grant(ws: Workspace) -> None:
    ws.world.add_group("leads@example.com", [ALICE])
    ws.world.add_drive("sd-1", "Team", {"leads@example.com": "organizer", BOB: "reader"})
    ws.world.add_item("f", "x.txt", parent="sd-1", perms=[reader(BOB)])
    await ws.sync()
    assert BOB in ws.records.perm_emails("f")

    ws.http.fail("GET", "/admin/directory/v1/groups/leads@example.com/members", 403, "forbidden")
    ws.world._mutate("f", lambda: ws.world._bump("f", name="y.txt"))
    await ws.sync()

    # Whether a Manager could have read it is unknown: nothing is decided, and his direct grant stays.
    assert BOB in ws.records.perm_emails("f")
    assert ws.incomplete


async def test_a_member_group_that_holds_a_whole_domain_leaves_its_people_unknown(ws: Workspace) -> None:
    ws.world.add_group("everyone@example.com", ["customer:C0123"])
    ws.world.add_drive("sd-1", "Team", {"everyone@example.com": "reader"})  # no Manager: the reader's own read decides
    ws.world.folder("dir", "Plans", parent="sd-1")
    ws.world.add_item("f", "x.txt", parent="dir", perms=[{"type": "anyone", "role": "reader", "allowFileDiscovery": False}])
    await ws.sync()

    # Bob is in the domain, so a member through the group, though the directory lists no one: unknown, not a
    # non-member, so no grant of his own.
    assert BOB not in ws.records.perm_emails("f")
    assert ws.incomplete


async def test_a_folder_turning_limited_is_noted_before_the_feed_moves_on(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "reader"})
    ws.world.folder("dir", "Plans", parent="sd-1")
    ws.world.add_item("f", "x.txt", parent="dir")
    await ws.sync()
    _old_style_grant(ws, "f", BOB)
    connector = await ws.connector_()
    stop = RuntimeError("the run stops after the feeds")

    async def stopped() -> None:
        raise stop

    real_check = connector._clear_cut_out_grants_below_limited_folders
    connector._clear_cut_out_grants_below_limited_folders = stopped
    ws.world._mutate("dir", lambda: ws.world._bump("dir", inheritedPermissionsDisabled=True))
    with pytest.raises(RuntimeError):
        await ws.sync()
    assert BOB in ws.records.perm_emails("f"), "the run stopped before the check"

    connector._clear_cut_out_grants_below_limited_folders = real_check
    await ws.sync()  # the feeds have moved on and report nothing; the folder was noted on the checkpoint
    assert not reaches(ws, BOB, "f")


async def test_a_shared_drive_item_is_read_as_its_manager_once_for_all_its_reading_members(ws: Workspace) -> None:
    dana = "dana@example.com"
    ws.world.add_user(dana)
    ws.world.add_drive("sd-1", "Team", {dana: "organizer", ALICE: "reader", BOB: "reader"})
    ws.world.add_item("f", "x.txt", parent="sd-1")
    await ws.sync()

    as_manager = [
        r for r in ws.http.requests
        if r.identity == dana and r.path == "/drive/v3/files/f/permissions" and not r.query.get("pageToken")
    ]
    assert len(as_manager) == 1, "the list is the same for every member, so one Manager read serves them all"
    assert reaches(ws, ALICE, "f") and reaches(ws, BOB, "f")


async def test_a_link_shared_item_gives_a_drive_member_no_grant_that_outlasts_a_limited_folder(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "reader"})
    ws.world.folder("dir", "Plans", parent="sd-1")
    ws.world.add_item("f", "x.txt", parent="dir", perms=[{"type": "anyone", "role": "reader", "allowFileDiscovery": False}])
    await ws.sync()
    assert reaches(ws, BOB, "f"), "as a member of the drive"

    ws.world._mutate("dir", lambda: ws.world._bump("dir", inheritedPermissionsDisabled=True))
    await ws.sync()

    assert not reaches(ws, BOB, "f"), "the limit cuts his membership, and a link share names nobody"


async def test_a_direct_grant_removed_from_a_shared_drive_item_goes_though_only_readers_sync_it(ws: Workspace) -> None:
    carol, dana = "carol@example.com", "dana@example.com"
    ws.world.add_user(carol)
    ws.world.add_user(dana)  # in the Workspace, not synced here: only Bob's sync reads the drive
    ws.world.add_drive("sd-1", "Team", {dana: "organizer", BOB: "reader"})
    ws.world.add_item("f", "x.txt", parent="sd-1", perms=[reader(carol)])
    await ws.sync()
    assert carol in ws.records.perm_emails("f")

    ws.world.unshare("f", carol)
    await ws.sync()

    assert carol not in ws.records.perm_emails("f")


async def test_an_empty_permission_list_for_a_my_drive_item_is_read_again_so_a_removed_grant_goes(ws: Workspace) -> None:
    carol = "carol@example.com"
    ws.world.add_user(carol)
    ws.world.add_item("f", "x.txt", parent="root-alice", owner=ALICE, perms=[reader(BOB), reader(carol)])
    await ws.sync()
    assert (carol, "USER", "READ") in ws.grants("f")

    ws.world.unshare("f", carol)
    ws.world.files["f"].perm_access = "empty"  # a 200 with no entries: a My Drive item's list always names its owner
    await ws.sync()
    assert ws.incomplete, "not an answer: the item is read again"
    assert (BOB, "USER", "READ") in ws.grants("f"), "what was stored stays meanwhile"

    ws.world.files["f"].perm_access = None
    await ws.sync()
    assert not ws.incomplete
    assert (carol, "USER", "READ") not in ws.grants("f")
    assert (BOB, "USER", "READ") in ws.grants("f")


async def test_a_my_drive_item_that_keeps_failing_is_read_again_by_id_after_its_feed_moves_on(ws: Workspace) -> None:
    from app.connectors.core.base.sync_point.checkpoint_hold import MAX_HELD_RUNS

    carol = "carol@example.com"
    ws.world.add_user(carol)
    ws.world.add_item("f", "x.txt", parent="root-alice", owner=ALICE, perms=[reader(BOB), reader(carol)])
    await ws.sync()

    ws.world.unshare("f", carol)
    # Every permission read fails until the fault clears (an empty list is cut down after MAX_HELD_RUNS instead).
    ws.http.fail("GET", "/drive/v3/files/f/permissions", 500, "backendError")
    for _ in range(MAX_HELD_RUNS + 1):  # the feeds hold, then move on past the change
        await ws.sync()
    assert (carol, "USER", "READ") in ws.grants("f"), "kept as stored while it cannot be read"

    ws.http.clear_faults()
    await ws.sync()
    assert (carol, "USER", "READ") not in ws.grants("f"), "read again by id once the feed moved on"
    assert (BOB, "USER", "READ") in ws.grants("f")
    await ws.sync()
    assert not ws.incomplete


def _empty_list_for(ws: Workspace, file_id: str, *readers: str) -> None:
    """These readers' permission reads of the item answer a 200 with no entries; anyone else's are as usual."""
    real = next(h for m, p, h in ws.http._routes if m == "GET" and p.pattern == r"^/drive/v3/files/([^/]+)/permissions$")

    def answer(req: ApiRequest) -> object:
        if req.identity in readers and req.path == f"/drive/v3/files/{file_id}/permissions":
            return {"permissions": []}
        return real(req)

    ws.http.route("GET", r"/drive/v3/files/([^/]+)/permissions", answer)  # the latest route matching wins


async def test_an_empty_list_for_a_my_drive_item_is_read_again_as_its_owner(ws: Workspace) -> None:
    carol, dana = "carol@example.com", "dana@example.com"
    ws.world.add_user(carol)  # the owner: in the Workspace, not synced here
    ws.world.add_user(dana)
    ws.world.add_item("f", "x.txt", parent=f"root-{carol.split('@')[0]}", owner=carol, perms=[reader(BOB), reader(dana)])
    await ws.sync()
    assert (dana, "USER", "READ") in ws.grants("f")

    ws.world.unshare("f", dana)
    _empty_list_for(ws, "f", BOB)
    await ws.sync()

    assert (dana, "USER", "READ") not in ws.grants("f"), "the owner's list says she is gone"
    assert (BOB, "USER", "READ") in ws.grants("f")
    assert not ws.incomplete


async def test_an_empty_list_no_one_can_read_again_cuts_the_grants_to_what_is_proven(ws: Workspace) -> None:
    from app.connectors.core.base.sync_point.checkpoint_hold import MAX_HELD_RUNS

    dana = "dana@example.com"
    ws.world.add_user(dana)
    ws.world.add_item("f", "x.txt", parent="root-bob", owner=BOB, perms=[reader(ALICE), reader(dana)])
    await ws.sync()
    assert (dana, "USER", "READ") in ws.grants("f")

    ws.world.unshare("f", dana)
    _empty_list_for(ws, "f", BOB, ALICE)  # even the owner's read comes back empty
    for _ in range(MAX_HELD_RUNS - 1):
        await ws.sync()
    assert (dana, "USER", "READ") in ws.grants("f"), "kept as stored while it may still be read"
    await ws.sync()

    assert (dana, "USER", "READ") not in ws.grants("f"), "a grant no list can show is not kept for good"
    assert {ALICE, BOB} <= ws.records.perm_emails("f"), "its owner and the reader who opened it keep it"


def _lists_read_again(ws: Workspace) -> None:
    """Every permission read answers as usual again."""
    real = next(h for m, p, h in ws.http._routes if m == "GET" and p.pattern == r"^/drive/v3/files/([^/]+)/permissions$")
    ws.http.route("GET", r"/drive/v3/files/([^/]+)/permissions", real)


async def test_a_cut_list_is_read_again_by_id_until_a_real_list_restores_it(ws: Workspace) -> None:
    from app.connectors.core.base.sync_point.checkpoint_hold import MAX_HELD_RUNS

    dana = "dana@example.com"
    ws.world.add_user(dana)
    ws.world.add_item("f", "x.txt", parent="root-bob", owner=BOB, perms=[reader(ALICE), reader(dana)])
    await ws.sync()
    ws.world._mutate("f", lambda: ws.world._bump("f", name="y.txt"))  # reported once; failing, it is read each run
    _empty_list_for(ws, "f", BOB, ALICE)
    for _ in range(MAX_HELD_RUNS):
        await ws.sync()
    assert (dana, "USER", "READ") not in ws.grants("f"), "cut to what is proven"

    _lists_read_again(ws)  # nothing changed at the source, so no feed reports the item
    await ws.sync()

    assert (dana, "USER", "READ") in ws.grants("f"), "she still holds it, and the real list says so"


async def test_a_list_cut_during_a_full_listing_is_read_again_by_id_once_lists_can_be_read(ws: Workspace) -> None:
    from app.connectors.core.base.sync_point.checkpoint_hold import MAX_HELD_RUNS

    dana = "dana@example.com"
    ws.world.add_user(dana)
    ws.world.add_item("f", "x.txt", parent="root-bob", owner=BOB, perms=[reader(ALICE), reader(dana)])
    await ws.sync()
    for email in (ALICE, BOB):  # their Drives are listed in full again
        ws.sync_points.sync_points.pop(next(
            k for k in ws.sync_points.sync_points if k.endswith(f"/users/{ws.world.users[email].user_id}")
        ))
    _empty_list_for(ws, "f", BOB, ALICE)
    for _ in range(MAX_HELD_RUNS):  # held while it fails, each run a full listing; cut on the last
        await ws.sync()
    assert (dana, "USER", "READ") not in ws.grants("f"), "cut to what is proven"
    assert ws.user_checkpoint(BOB), "the listing moved on"

    _lists_read_again(ws)  # nothing changed at the source, so no feed reports the item
    await ws.sync()

    assert (dana, "USER", "READ") in ws.grants("f"), "read again by id: the real list names her"


async def test_more_cuts_than_the_cap_never_cost_the_feed_its_position(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.connectors.sources.google.drive.team.connector as drive_connector
    from app.connectors.core.base.sync_point.checkpoint_hold import MAX_HELD_RUNS

    monkeypatch.setattr(drive_connector, "MAX_FAILED_ITEMS", 1)
    dana = "dana@example.com"
    ws.world.add_user(dana)
    items = ["f1", "f2", "f3"]
    for item in items:
        ws.world.add_item(item, f"{item}.txt", parent="root-bob", owner=BOB, perms=[reader(ALICE), reader(dana)])
    ws.world.add_item("g", "g.txt", parent="root-bob", owner=BOB, perms=[reader(ALICE)])
    await ws.sync()
    for email in (ALICE, BOB):  # their Drives are listed in full again
        ws.sync_points.sync_points.pop(next(
            k for k in ws.sync_points.sync_points if k.endswith(f"/users/{ws.world.users[email].user_id}")
        ))
    real = next(h for m, p, h in ws.http._routes if m == "GET" and p.pattern == r"^/drive/v3/files/([^/]+)/permissions$")
    ws.http.route("GET", r"/drive/v3/files/([^/]+)/permissions", lambda req: (
        {"permissions": []} if req.path in {f"/drive/v3/files/{i}/permissions" for i in items} else real(req)
    ))
    for _ in range(MAX_HELD_RUNS):  # cut on the last: three cuts, a cap of one
        await ws.sync()
    assert not any((dana, "USER", "READ") in ws.grants(i) for i in items), "cut to what is proven"
    assert ws.user_checkpoint(ALICE) and ws.user_checkpoint(BOB), "the start token is saved whatever the count"

    _lists_read_again(ws)  # nothing changed at the source but this:
    ws.world.unshare("g", ALICE)
    before = len(ws.http.requests)
    await ws.sync()
    assert any(r.path == "/drive/v3/changes" for r in ws.http.requests[before:]), "the feed is read, not the listing"
    assert (ALICE, "USER", "READ") not in ws.grants("g"), "the removal it reports applies"

    for _ in range(len(items)):  # one a run, in turn
        await ws.sync()
    assert all((dana, "USER", "READ") in ws.grants(i) for i in items), "every cut item is read again in the end"


async def test_a_checkpoint_write_that_fails_after_the_queue_write_loses_no_item(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.connectors.sources.google.drive.team.connector as drive_connector
    from app.connectors.core.base.sync_point.checkpoint_hold import MAX_HELD_RUNS

    monkeypatch.setattr(drive_connector, "MAX_FAILED_ITEMS", 1)
    dana = "dana@example.com"
    ws.world.add_user(dana)
    items = ["f1", "f2", "f3"]
    for item in items:
        ws.world.add_item(item, f"{item}.txt", parent="root-bob", owner=BOB, perms=[reader(ALICE), reader(dana)])
    await ws.sync()
    for email in (ALICE, BOB):
        ws.sync_points.sync_points.pop(next(
            k for k in ws.sync_points.sync_points if k.endswith(f"/users/{ws.world.users[email].user_id}")
        ))
    real = next(h for m, p, h in ws.http._routes if m == "GET" and p.pattern == r"^/drive/v3/files/([^/]+)/permissions$")
    ws.http.route("GET", r"/drive/v3/files/([^/]+)/permissions", lambda req: (
        {"permissions": []} if req.path in {f"/drive/v3/files/{i}/permissions" for i in items} else real(req)
    ))
    for _ in range(MAX_HELD_RUNS):  # three cut, one on each checkpoint, two on each queue
        await ws.sync()
    _lists_read_again(ws)

    # The next run's checkpoint writes fail once each, after their queue was written.
    store, write = ws.sync_points, ws.sync_points.update_sync_point
    failed_once: set[str] = set()

    async def failing(key: str, data: dict) -> None:
        if "/users/" in key and drive_connector.FEED_FAILED_ITEMS in data and key not in failed_once:
            failed_once.add(key)
            raise RuntimeError("store down")
        await write(key, data)

    monkeypatch.setattr(store, "update_sync_point", failing)
    with contextlib.suppress(Exception):
        await ws.sync()
    monkeypatch.setattr(store, "update_sync_point", write)
    for _ in range(len(items) + 1):
        await ws.sync()

    assert all((dana, "USER", "READ") in ws.grants(i) for i in items), "no item fell between the queue and the checkpoint"


async def test_a_queue_write_that_fails_part_way_leaves_the_earlier_queue_whole(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.connectors.sources.google.drive.team.connector as drive_connector

    monkeypatch.setattr(drive_connector, "MAX_FAILED_ITEMS", 1)
    await ws.sync()
    connector, store = ws.connector, ws.sync_points
    await connector._write_id_queue("q", ["a", "b", "c"], read=[])
    write = store.update_sync_point

    async def failing(key: str, data: dict) -> None:
        if key.endswith("q") and "parts" in data:  # the first key's write, after the new parts
            raise RuntimeError("store down")
        await write(key, data)

    monkeypatch.setattr(store, "update_sync_point", failing)
    with contextlib.suppress(RuntimeError):
        await connector._write_id_queue("q", ["x", "y", "z"], read=["a", "b", "c"])
    monkeypatch.setattr(store, "update_sync_point", write)

    assert await connector._read_id_queue("q") == ["a", "b", "c"]


@pytest.mark.parametrize("saved", ["once the list is read", "once the checkpoint is written"])
async def test_an_id_saved_late_stays_on_the_list_the_next_run_replaces(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch, saved: str,
) -> None:
    """The save of a stopped sync may end only when the next run is at work."""
    import app.connectors.sources.google.drive.team.connector as drive_connector

    monkeypatch.setattr(drive_connector, "MAX_FAILED_ITEMS", 1)
    await ws.sync()
    connector, user = ws.connector, next(u for u in ws.connector.synced_users if u.email == ALICE)
    key, read = connector._feed_queue_key(user), connector._read_id_queue
    await connector._write_id_queue(key, ["a", "b"], read=[])

    async def save() -> None:
        await drive_connector.save_when_stopped(connector.drive_delta_sync_point, key, {"late"}, connector.logger)

    async def read_and_save(of: str) -> list[str]:
        waiting = await read(of)
        await save()
        return waiting

    if saved == "once the list is read":
        monkeypatch.setattr(connector, "_read_id_queue", read_and_save)
    carried, rest = await connector._failed_ids_to_carry(user, {"c"}, relisted=False, answered={"a"})
    if saved != "once the list is read":
        await save()
    await connector._trim_feed_queue(user, carried, rest)

    assert carried == ["b"]
    assert await read(key) == ["c", "late"], "and the ids that were answered or carried are gone"


async def test_an_item_read_again_by_id_then_reported_removed_in_the_same_run_is_not_written(ws: Workspace) -> None:
    await ws.sync()
    # A new item of Bob's shared with Alice, waiting on her checkpoint to be read again by id.
    ws.world.add_item("n", "n.txt", parent="root-bob", owner=BOB, perms=[reader(ALICE)])
    key = next(k for k in ws.sync_points.sync_points if k.endswith(f"/users/{ws.world.users[ALICE].user_id}"))
    ws.sync_points.sync_points[key]["feed_failed_items"] = ["n"]
    ws.records.records.pop("n", None)
    ws.records.permissions.pop("n", None)
    # Her read by id finds it; then she loses it, and her feed in the same run says so.
    real = next(h for m, p, h in ws.http._routes if m == "GET" and p.pattern == r"^/drive/v3/files/([^/]+)/permissions$")
    unshared: list[bool] = []

    def permissions(req: ApiRequest) -> object:
        answer = real(req)
        if req.identity == ALICE and req.path == "/drive/v3/files/n/permissions" and not unshared:
            unshared.append(True)
            ws.world.unshare("n", ALICE)
        return answer

    ws.http.route("GET", r"/drive/v3/files/([^/]+)/permissions", permissions)
    bob = ws.world.users.pop(BOB)  # only Alice's run this time, so no other read of the item writes it
    try:
        await ws.sync()
    finally:
        ws.world.users[BOB] = bob

    assert unshared, "her read by id came first"
    assert ALICE not in ws.records.perm_emails("n"), "the flush does not write the access her feed just removed"


def _after_permission_read_by(ws: Workspace, file_id: str, reader_email: str, then: Callable[[], None]) -> list[bool]:
    """Run `then` right after the reader's first permission read of the item; returns a flag list it fills."""
    real = next(h for m, p, h in ws.http._routes if m == "GET" and p.pattern == r"^/drive/v3/files/([^/]+)/permissions$")
    done: list[bool] = []

    def permissions(req: ApiRequest) -> object:
        answer = real(req)
        if req.identity == reader_email and req.path == f"/drive/v3/files/{file_id}/permissions" and not done:
            done.append(True)
            then()
        return answer

    ws.http.route("GET", r"/drive/v3/files/([^/]+)/permissions", permissions)
    return done


async def test_an_item_read_again_by_id_then_trashed_in_the_same_run_is_not_written(ws: Workspace) -> None:
    await ws.sync()
    ws.world.add_item("n", "n.txt", parent="root-bob", owner=BOB, perms=[reader(ALICE)])
    key = next(k for k in ws.sync_points.sync_points if k.endswith(f"/users/{ws.world.users[ALICE].user_id}"))
    ws.sync_points.sync_points[key]["feed_failed_items"] = ["n"]
    # Drive reports a trashed file as a change with `removed: false` and `file.trashed`.
    done = _after_permission_read_by(ws, "n", ALICE, lambda: ws.world.trash("n"))
    bob = ws.world.users.pop(BOB)  # only Alice's run this time, so no other read of the item writes it
    try:
        await ws.sync()
    finally:
        ws.world.users[BOB] = bob

    assert done, "her read by id came first"
    assert "n" not in ws.records.records, "the flush does not write an item her feed reported in the trash"


async def test_a_new_item_below_a_folder_trashed_in_the_same_run_is_not_written(ws: Workspace) -> None:
    ws.world.folder("top", "Top", parent="root-bob", owner=BOB, perms=[reader(ALICE)])
    ws.world.folder("sub", "Sub", parent="top", owner=BOB)
    await ws.sync()
    ws.world.add_item("c", "c.txt", parent="sub", owner=BOB, perms=[reader(ALICE)])
    key = next(k for k in ws.sync_points.sync_points if k.endswith(f"/users/{ws.world.users[ALICE].user_id}"))
    ws.sync_points.sync_points[key]["feed_failed_items"] = ["c"]
    # Only the folder is reported trashed: Google does not say each descendant gets a change of its own.
    done = _after_permission_read_by(ws, "c", ALICE, lambda: ws.world.trash("top"))
    bob = ws.world.users.pop(BOB)  # only Alice's run this time, so no other read of the item writes it
    try:
        await ws.sync()
    finally:
        ws.world.users[BOB] = bob

    assert done, "her read by id came first"
    assert "c" not in ws.records.records, "below a folder in the trash: not written"
    assert "top" not in ws.records.records, "nor its folders, as placeholders above it"


async def test_an_item_read_again_by_id_then_deleted_in_the_same_run_is_not_written(ws: Workspace) -> None:
    await ws.sync()
    ws.world.add_item("n", "n.txt", parent="root-bob", owner=BOB, perms=[reader(ALICE)])
    key = next(k for k in ws.sync_points.sync_points if k.endswith(f"/users/{ws.world.users[ALICE].user_id}"))
    ws.sync_points.sync_points[key]["feed_failed_items"] = ["n"]
    # Created and deleted for good in one sync: her read by id comes first, then her feed reports it removed.
    done = _after_permission_read_by(ws, "n", ALICE, lambda: ws.world.delete("n"))
    bob = ws.world.users.pop(BOB)  # only Alice's run this time, so no later run of Bob's tidies it up
    try:
        await ws.sync()
    finally:
        ws.world.users[BOB] = bob

    assert done, "her read by id came first"
    assert "n" not in ws.records.records, "nobody can open it any more: not written, for anyone"


async def test_a_shared_drive_item_read_again_by_id_then_deleted_in_the_same_run_is_not_written(ws: Workspace) -> None:
    from app.connectors.sources.google.drive.team.connector import FAILED_ITEMS

    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer"})
    await ws.sync()
    ws.world.add_item("s", "s.txt", parent="sd-1")
    user_id = ws.world.users[ALICE].user_id
    key = next(k for k in ws.sync_points.sync_points if k.endswith("_sd-1") and user_id in k)
    ws.sync_points.sync_points[key][FAILED_ITEMS] = ["s"]
    done = _after_permission_read_by(ws, "s", ALICE, lambda: ws.world.delete("s"))
    await ws.sync()

    assert done, "her read by id came first"
    assert "s" not in ws.records.records, "the drive's feed said removed, and nobody can open it: not written"


async def test_a_new_item_below_a_child_kept_when_its_removed_folder_went_is_written(ws: Workspace) -> None:
    from app.connectors.sources.google.drive.team.connector import FAILED_ITEMS

    erin = "erin@example.com"
    ws.world.add_user(erin)
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", erin: "organizer"})
    ws.world.folder("d", "Old", parent="sd-1")
    ws.world.folder("k", "Kept", parent="d")
    await ws.sync()
    ws.world.add_item("n", "n.txt", parent="k")
    user_id = ws.world.users[ALICE].user_id
    key = next(k for k in ws.sync_points.sync_points if k.endswith("_sd-1") and user_id in k)
    ws.sync_points.sync_points[key][FAILED_ITEMS] = ["n"]
    # The folder goes; the folder below it is still open (here: the source deletes only the folder), so it is kept.
    done = _after_permission_read_by(ws, "n", ALICE, lambda: ws.world.delete("d"))
    await ws.sync()

    assert done, "her read by id came first"
    assert "d" not in ws.records.records
    assert "k" in ws.records.records, "still open: kept"
    assert "n" in ws.records.records, "below the kept folder: written"


async def test_a_folder_the_reporter_lost_but_another_opens_keeps_its_new_child_for_the_other(ws: Workspace) -> None:
    erin = "erin@example.com"
    ws.world.add_user(erin)
    ws.world.folder("f", "Shared", parent="root-bob", owner=BOB, perms=[reader(ALICE), reader(erin)])
    await ws.sync()
    ws.world.add_item("c", "c.txt", parent="f", owner=BOB)
    key = next(k for k in ws.sync_points.sync_points if k.endswith(f"/users/{ws.world.users[ALICE].user_id}"))
    ws.sync_points.sync_points[key]["feed_failed_items"] = ["c"]
    # Alice reads the new child by id, then loses the folder before her feed is read. Bob and Erin still open
    # both, though their own feeds fail this run, so only Alice's read can write the child now.
    real = next(h for m, p, h in ws.http._routes if m == "GET" and p.pattern.endswith("/changes$"))
    done: list[bool] = []

    def changes(req: ApiRequest) -> object:
        if req.identity in (BOB, erin):
            return google_error(500, "backendError")
        if req.identity == ALICE and not done:
            done.append(True)
            ws.world.unshare("f", ALICE)
        return real(req)

    ws.http.route("GET", r"/drive/v3/changes", changes)
    await ws.sync()

    assert done, "her read by id came first"
    assert "f" in ws.records.records, "Erin still opens the folder: only Alice's grant went"
    assert erin in ws.records.perm_emails("c"), "the child is written for whoever still opens it"
    assert ALICE not in ws.records.perm_emails("c"), "but not for Alice, who lost the folder"


async def test_a_new_file_below_an_unknown_folder_under_one_trashed_this_run_is_read_again_not_written(
    ws: Workspace,
) -> None:
    ws.world.folder("top", "Top", parent="root-bob", owner=BOB, perms=[reader(ALICE)])
    await ws.sync()
    ws.world.folder("mid", "Mid", parent="top", owner=BOB)  # never stored, never read this run
    ws.world.add_item("c", "c.txt", parent="mid", owner=BOB, perms=[reader(ALICE)])
    key = next(k for k in ws.sync_points.sync_points if k.endswith(f"/users/{ws.world.users[ALICE].user_id}"))
    ws.sync_points.sync_points[key]["feed_failed_items"] = ["c"]
    done = _after_permission_read_by(ws, "c", ALICE, lambda: ws.world.trash("top"))
    bob = ws.world.users.pop(BOB)
    try:
        await ws.sync()
    finally:
        ws.world.users[BOB] = bob

    assert done, "her read by id came first"
    assert "c" not in ws.records.records, "its folders above are not known, and one this run trashed may hold it"
    assert "c" in (ws.sync_points.sync_points[key].get("feed_failed_items") or []), "kept to read again by id"


async def test_the_flush_settles_new_records_against_what_the_sync_withdrew(ws: Workspace) -> None:
    from app.config.constants.arangodb import Connectors
    from app.connectors.sources.google.drive.team import connector as drive_connector
    from app.models.entities import FileRecord, OriginTypes, RecordType

    await ws.sync()
    connector = ws.connector

    def new(ext: str, parent: str) -> FileRecord:
        return FileRecord(
            org_id="org-1", record_name=ext, record_type=RecordType.FILE, external_record_id=ext,
            parent_external_record_id=parent, version=1, origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.GOOGLE_DRIVE, connector_id=CONNECTOR_ID, is_file=True,
            shared_with_me_record_group_ids=[f"0S:{ALICE}"],
        )

    def grants(*emails: str) -> list:
        return [Permission(email=e, type=PermissionType.READ, entity_type=EntityType.USER) for e in emails]

    # A shared drive folder removed from Alice's feed: kept because Erin still opens it (lost), or removed for
    # everyone (deleted), with a new child waiting in the batch under each.
    erin = "erin@example.com"
    w = drive_connector._SyncWithdrawals(ALICE)
    w.lost.add("kept-folder")
    w.deleted.add("gone-folder")
    drive_connector._withdrawals.set(w)
    failed = connector._track_failed_items()
    written: list = []

    async def capture(batch: list) -> None:
        written.extend(batch)

    connector.data_entities_processor.on_new_records = capture
    batch = [(new("open-child", "kept-folder"), grants(ALICE, erin)), (new("gone-child", "gone-folder"), grants(erin))]
    await connector._flush_batch(batch)
    drive_connector._withdrawals.set(None)

    assert [r.external_record_id for r, _ in written] == ["open-child"]
    record, perms = written[0]
    assert {p.email for p in perms} == {erin}, "written for Erin, who still opens it; not for Alice"
    assert record.shared_with_me_record_group_ids == []
    assert failed == {"open-child", "gone-child"}, "both read again by id: nothing passed over"


async def test_a_shared_drive_item_read_again_by_id_then_trashed_in_the_same_run_is_not_written(ws: Workspace) -> None:
    from app.connectors.sources.google.drive.team.connector import FAILED_ITEMS

    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer"})
    await ws.sync()
    ws.world.add_item("s", "s.txt", parent="sd-1")
    user_id = ws.world.users[ALICE].user_id
    key = next(k for k in ws.sync_points.sync_points if k.endswith("_sd-1") and user_id in k)
    ws.sync_points.sync_points[key][FAILED_ITEMS] = ["s"]
    done = _after_permission_read_by(ws, "s", ALICE, lambda: ws.world.trash("s"))
    await ws.sync()

    assert done, "her read by id came first"
    assert "s" not in ws.records.records, "the flush does not write an item the drive's feed reported in the trash"


def _new_file_record(ext: str, parent: str) -> object:
    from app.config.constants.arangodb import Connectors
    from app.models.entities import FileRecord, OriginTypes, RecordType

    return FileRecord(
        org_id="org-1", record_name=ext, record_type=RecordType.FILE, external_record_id=ext,
        parent_external_record_id=parent, version=1, origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.GOOGLE_DRIVE, connector_id=CONNECTOR_ID, is_file=True,
    )


async def test_a_shared_drive_file_kept_for_another_member_is_lost_to_the_reporter(ws: Workspace) -> None:
    from functools import partial

    from app.connectors.sources.google.drive.team import connector as drive_connector
    from app.connectors.sources.google.drive.utils.folder_filter_utils import (
        FolderFailureRuns,
    )

    erin = "erin@example.com"
    ws.world.add_user(erin)
    ws.records.active_users.append(User(id="u-erin", email=erin, is_active=True))
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", erin: "organizer"})
    ws.world.add_item("f", "f.txt", parent="sd-1", perms=[reader(ALICE)])
    await ws.sync()
    assert ALICE in ws.records.perm_emails("f")
    connector = ws.connector
    alice = next(u for u in connector.synced_users if u.email == ALICE)
    # Her feed reports the file removed and her own check does not open it; Erin's does.
    ws.http.fail("GET", "/drive/v3/files/f", 404, "notFound", when=lambda r: r.identity == ALICE)
    w = drive_connector._SyncWithdrawals(ALICE)
    drive_connector._withdrawals.set(w)
    try:
        await connector._bounded_removal(
            "f", "sd-1", FolderFailureRuns(None), "k", connector._undecided_key(alice, "sd-1"),
            partial(connector._apply_shared_drive_removal, "f", alice, "sd-1", None),
        )
    finally:
        drive_connector._withdrawals.set(None)

    assert "f" in ws.records.records, "Erin still opens it: kept"
    assert ALICE not in ws.records.perm_emails("f"), "her own grant went"
    assert "f" in w.lost and "f" not in w.kept, "a new record of it is written without her"


async def test_an_undecided_shared_drive_removal_is_lost_to_the_reporter(ws: Workspace) -> None:
    from app.connectors.sources.google.drive.team import connector as drive_connector
    from app.connectors.sources.google.drive.utils.folder_filter_utils import (
        FolderFailureRuns,
    )

    await ws.sync()
    connector = ws.connector
    alice = next(u for u in connector.synced_users if u.email == ALICE)

    async def undecided() -> object:  # what the drive removal answers once her grant went and a member group is unread
        return drive_connector._Settled.UNDECIDED

    w = drive_connector._SyncWithdrawals(ALICE)
    drive_connector._withdrawals.set(w)
    try:
        await connector._bounded_removal(
            "f", "sd-1", FolderFailureRuns(None), "k", connector._undecided_key(alice, "sd-1"), undecided,
        )
    finally:
        drive_connector._withdrawals.set(None)

    assert "f" in w.lost, "her grant went before the answer: a new record of it is written without her"


async def test_a_placeholder_below_a_removed_folder_lets_no_new_record_under_it_be_written(ws: Workspace) -> None:
    from app.connectors.sources.google.drive.team import connector as drive_connector

    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer"})
    ws.world.folder("d", "Old", parent="sd-1")
    await ws.sync()
    connector = ws.connector
    alice = next(u for u in connector.synced_users if u.email == ALICE)
    folder = ws.records.records["d"]
    # A stand-in below the folder for a folder never read, with a new record under it waiting in the batch.
    ws.records.records["p"] = folder.model_copy(update={
        "id": "rec-p", "external_record_id": "p", "record_name": "p", "parent_external_record_id": "d",
        "is_placeholder": True,
    })
    ws.world.delete("d")
    w = drive_connector._SyncWithdrawals(ALICE)
    drive_connector._withdrawals.set(w)
    written: list = []

    async def capture(batch: list) -> None:
        written.extend(batch)

    try:
        assert await connector._apply_shared_drive_removal("d", alice, "sd-1", None) is drive_connector._Settled.REMOVED
        connector.data_entities_processor.on_new_records = capture
        await connector._flush_batch([(_new_file_record("n", "p"), [])])
    finally:
        drive_connector._withdrawals.set(None)

    assert "p" not in w.kept, "nobody was asked whether the stand-in is open"
    assert written == [], "below the deleted folder: not written"


async def _flush_one(ws: Workspace, record: object, perms: list, *, unsettled: str) -> list:
    """Flush one new record while the sync's own removal of `unsettled` (the record or a folder above it) found
    nothing stored; returns what was written."""
    from app.connectors.sources.google.drive.team import connector as drive_connector

    connector = ws.connector
    w = drive_connector._SyncWithdrawals(ALICE)
    w.unsettled.add(unsettled)
    drive_connector._withdrawals.set(w)
    written: list = []

    async def capture(batch: list) -> None:
        written.extend(batch)

    connector.data_entities_processor.on_new_records = capture
    try:
        await connector._flush_batch([(record, perms)])
    finally:
        drive_connector._withdrawals.set(None)
    return written


async def test_a_new_record_below_a_folder_removed_with_nothing_stored_is_written_for_whoever_still_opens_it(
    ws: Workspace,
) -> None:
    erin = "erin@example.com"
    ws.world.add_user(erin)
    ws.records.active_users.append(User(id="u-erin", email=erin, is_active=True))
    ws.world.add_item("c", "c.txt", parent="root-bob", owner=BOB, perms=[reader(erin)])
    await ws.sync()
    grants = [Permission(email=e, type=PermissionType.READ, entity_type=EntityType.USER) for e in (ALICE, erin)]

    written = await _flush_one(ws, _new_file_record("c", "top"), grants, unsettled="top")

    assert [r.external_record_id for r, _ in written] == ["c"], "Erin still opens it: written"
    assert {p.email for p in written[0][1]} == {erin}, "without Alice, whose feed removed the folder above it"


async def test_without_a_licence_key_a_new_record_whose_shares_were_not_read_is_kept(ws: Workspace) -> None:
    ws.world.add_item("c", "c.txt", parent="root-bob", owner=BOB, perms=[reader(ALICE)])
    await ws.sync()
    ws.records.skips_permission_writes = AsyncMock(return_value=True)  # unlicensed: the file's shares are not read

    written = await _flush_one(ws, _new_file_record("c", "top"), [], unsettled="top")

    assert [r.external_record_id for r, _ in written] == ["c"], "no shares read is not 'nobody else opens it'"


async def test_a_new_record_shared_with_a_group_the_directory_wont_list_is_written_without_the_reporter(
    ws: Workspace,
) -> None:
    ws.world.add_group("sales@example.com", [BOB])
    ws.world.unlistable_groups["sales@example.com"] = 403
    await ws.sync()
    grants = [
        Permission(email=ALICE, type=PermissionType.READ, entity_type=EntityType.USER),
        Permission(external_id="sales@example.com", type=PermissionType.READ, entity_type=EntityType.GROUP),
    ]

    written = await _flush_one(ws, _new_file_record("g", "root-carol"), grants, unsettled="g")

    assert [r.external_record_id for r, _ in written] == ["g"], "an unknown group may still open it: kept"
    assert [p.external_id for p in written[0][1]] == ["sales@example.com"], "without Alice"


async def test_a_new_record_a_named_reader_finds_in_the_trash_is_not_written_for_an_unlisted_group(ws: Workspace) -> None:
    ws.world.add_group("sales@example.com", [BOB])
    ws.world.unlistable_groups["sales@example.com"] = 403
    ws.world.add_item("t", "t.txt", parent="root-bob", owner=BOB, perms=[reader(ALICE)])
    await ws.sync()
    ws.world.trash("t")
    grants = [
        Permission(email=ALICE, type=PermissionType.READ, entity_type=EntityType.USER),
        Permission(email=BOB, type=PermissionType.OWNER, entity_type=EntityType.USER),
        Permission(external_id="sales@example.com", type=PermissionType.READ, entity_type=EntityType.GROUP),
    ]

    written = await _flush_one(ws, _new_file_record("t", "root-bob"), grants, unsettled="t")

    assert written == [], "Bob's read finds it in the trash: the unlisted group is not taken as still opening it"


async def test_a_new_record_shared_with_an_audience_a_person_of_it_still_opens_is_written(ws: Workspace) -> None:
    ws.world.add_item("a", "a.txt", parent="root-bob", owner=BOB, perms=[discoverable("domain", domain="example.com")])
    await ws.sync()
    grants = [
        Permission(email=ALICE, type=PermissionType.READ, entity_type=EntityType.USER),
        Permission(external_id="domain-members:example.com", type=PermissionType.READ, entity_type=EntityType.GROUP),
    ]

    written = await _flush_one(ws, _new_file_record("a", "root-bob"), grants, unsettled="a")

    assert [r.external_record_id for r, _ in written] == ["a"], "a person of the domain still opens it: written"
    assert [p.external_id for p in written[0][1]] == ["domain-members:example.com"], "without Alice"


async def test_a_named_readers_not_found_does_not_drop_a_new_record_an_unlisted_group_may_open(ws: Workspace) -> None:
    ws.world.add_group("sales@example.com", [BOB])
    ws.world.unlistable_groups["sales@example.com"] = 403
    await ws.sync()
    grants = [
        Permission(email=ALICE, type=PermissionType.READ, entity_type=EntityType.USER),
        Permission(email=BOB, type=PermissionType.READ, entity_type=EntityType.USER),  # Bob's read: not found
        Permission(external_id="sales@example.com", type=PermissionType.READ, entity_type=EntityType.GROUP),
    ]

    written = await _flush_one(ws, _new_file_record("k", "root-carol"), grants, unsettled="k")

    assert [r.external_record_id for r, _ in written] == ["k"], "the group's share is undecided: kept, not dropped"
    assert ALICE not in {p.email for p in written[0][1]}


async def test_a_failed_read_does_not_stop_an_audience_that_opens_a_new_record_from_keeping_it(ws: Workspace) -> None:
    dave = "dave@example.com"
    ws.world.add_user(dave)
    ws.records.active_users.append(User(id="u-dave", email=dave, is_active=True))
    ws.world.add_item("a", "a.txt", parent="root-bob", owner=BOB, perms=[discoverable("domain", domain="example.com")])
    await ws.sync()
    ws.http.fail("GET", "/drive/v3/files/a", 500, "backendError", when=lambda r: r.identity == BOB)
    grants = [
        Permission(email=ALICE, type=PermissionType.READ, entity_type=EntityType.USER),
        Permission(email=BOB, type=PermissionType.OWNER, entity_type=EntityType.USER),
        Permission(external_id="domain-members:example.com", type=PermissionType.READ, entity_type=EntityType.GROUP),
    ]

    written = await _flush_one(ws, _new_file_record("a", "root-bob"), grants, unsettled="a")

    assert [r.external_record_id for r, _ in written] == ["a"], "Dave, of the domain, still opens it"


async def test_a_not_found_from_someone_an_audience_only_may_reach_does_not_drop_a_new_record(ws: Workspace) -> None:
    erin = "erin@labs.example.org"
    ws.world.add_user(erin)
    ws.records.active_users.append(User(id="u-erin", email=erin, is_active=True))
    await ws.sync()
    # Nobody synced is on partner.org; Erin is only someone a share with it may reach.
    ws.connector._audience_members["domain-members:partner.org"] = {erin}
    grants = [
        Permission(email=ALICE, type=PermissionType.READ, entity_type=EntityType.USER),
        Permission(external_id="domain-members:partner.org", type=PermissionType.READ, entity_type=EntityType.GROUP),
    ]

    written = await _flush_one(ws, _new_file_record("p", "root-bob"), grants, unsettled="p")

    assert [r.external_record_id for r, _ in written] == ["p"], "Erin's not found says nothing of the share's own people"


async def test_a_new_record_a_person_of_its_audience_finds_in_the_trash_is_not_written(ws: Workspace) -> None:
    ws.world.add_group("sales@example.com", [BOB])
    ws.world.unlistable_groups["sales@example.com"] = 403
    ws.world.add_item("t", "t.txt", parent="root-bob", owner=BOB, perms=[discoverable("domain", domain="example.com")])
    await ws.sync()
    ws.world.trash("t")
    grants = [
        Permission(email=ALICE, type=PermissionType.READ, entity_type=EntityType.USER),
        Permission(external_id="domain-members:example.com", type=PermissionType.READ, entity_type=EntityType.GROUP),
        Permission(external_id="sales@example.com", type=PermissionType.READ, entity_type=EntityType.GROUP),
    ]

    written = await _flush_one(ws, _new_file_record("t", "root-bob"), grants, unsettled="t")

    assert written == [], "Bob, of the domain, finds it in the trash: no for everyone, the unlisted group too"


async def test_the_trash_seen_by_someone_an_audience_only_may_reach_is_still_a_no(ws: Workspace) -> None:
    erin = "erin@labs.example.org"
    ws.world.add_user(erin)
    ws.records.active_users.append(User(id="u-erin", email=erin, is_active=True))
    ws.world.add_item("t", "t.txt", parent="root-bob", owner=BOB, perms=[reader(erin)])
    await ws.sync()
    ws.world.trash("t")
    ws.connector._audience_members["domain-members:partner.org"] = {erin}
    grants = [
        Permission(email=ALICE, type=PermissionType.READ, entity_type=EntityType.USER),
        Permission(external_id="domain-members:partner.org", type=PermissionType.READ, entity_type=EntityType.GROUP),
    ]

    written = await _flush_one(ws, _new_file_record("t", "root-bob"), grants, unsettled="t")

    assert written == [], "Erin finds it in the trash"


async def test_a_reader_who_lost_the_item_is_no_evidence_for_a_later_cut_in_the_run(ws: Workspace) -> None:
    from app.connectors.core.base.sync_point.checkpoint_hold import MAX_HELD_RUNS
    from app.connectors.sources.google.drive.utils.folder_filter_utils import (
        FolderFailureRuns,
    )

    await ws.sync()
    connector = ws.connector
    (await connector._load_empty_list_runs())["f"] = MAX_HELD_RUNS
    meta = {"id": "f", "owners": [{"emailAddress": "carol@example.com"}]}
    assert await connector._proven_grants_after_held_runs("f", meta, ALICE) is not None  # Alice's read, then
    alice = next(u for u in connector.synced_users if u.email == ALICE)
    await connector._apply_removed_change({"fileId": "f", "removed": True}, alice, {}, FolderFailureRuns(None), "k")

    proven = await connector._proven_grants_after_held_runs("f", meta, BOB)

    assert ALICE not in {p.email for p in proven[0]}, "her feed said she can no longer open it"


async def test_a_suspended_owner_gets_no_grant_from_a_cut_list(ws: Workspace) -> None:
    from app.connectors.core.base.sync_point.checkpoint_hold import MAX_HELD_RUNS

    carol = "carol@example.com"
    ws.world.add_user(carol, suspended=True)
    await ws.sync()
    connector = ws.connector
    (await connector._load_empty_list_runs())["f"] = MAX_HELD_RUNS
    meta = {"id": "f", "owners": [{"emailAddress": carol}]}

    proven = await connector._proven_grants_after_held_runs("f", meta, BOB)

    # The status pass takes a suspended user's grants off at the start of a run; this one would come back after it.
    assert {p.email for p in proven[0]} == {BOB}


async def test_a_cut_list_of_a_limited_folder_gives_a_reader_who_sees_its_name_only_no_grant(ws: Workspace) -> None:
    from app.connectors.core.base.sync_point.checkpoint_hold import MAX_HELD_RUNS

    carol = "carol@example.com"
    ws.world.add_user(carol)
    # A folder: "limited access isn't available for files"
    # (https://developers.google.com/workspace/drive/api/guides/limited-expansive-access).
    ws.world.folder("f", "Locked", parent="root-carol", owner=carol, perms=[reader(BOB)])
    await ws.sync()
    ws.world._mutate("f", lambda: ws.world._bump("f", inheritedPermissionsDisabled=True))
    ws.world.files["f"].meta["capabilities"]["canListChildren"] = False  # he sees its name, not its content
    _empty_list_for(ws, "f", BOB, carol)
    for _ in range(MAX_HELD_RUNS + 1):
        await ws.sync()

    assert BOB not in ws.records.perm_emails("f")


async def test_a_real_list_that_writes_a_new_item_clears_its_empty_list_count(ws: Workspace) -> None:
    from app.ee.permission_sync.google_drive_workspace import (
        EMPTY_LIST_RUNS_SYNC_POINT_KEY,
    )

    dana = "dana@example.com"  # not synced: Bob, its owner, is the only one who reads it
    ws.world.add_user(dana)
    ws.world.add_item("f", "x.txt", parent="root-bob", owner=BOB, perms=[reader(dana)])
    ws.world.files["f"].meta.setdefault("capabilities", {})["canShare"] = True  # its owner can share it
    _empty_list_for(ws, "f", BOB)
    await ws.sync()
    assert ws.incomplete, "an owner's empty list is not an answer: the item fails"

    _lists_read_again(ws)
    await ws.sync()

    assert (dana, "USER", "READ") in ws.grants("f")
    stored = await ws.connector.drive_delta_sync_point.read_sync_point(EMPTY_LIST_RUNS_SYNC_POINT_KEY) or {}
    assert "f" not in (stored.get("runs") or "{}"), "a real list ends the count, new item or not"


async def test_an_empty_list_after_a_real_one_in_the_same_run_counts_from_nothing(ws: Workspace) -> None:
    await ws.sync()
    connector = ws.connector
    meta = {"id": "f", "owners": [{"emailAddress": BOB}]}
    assert await connector._proven_grants_after_held_runs("f", meta, ALICE) is None
    await connector._forget_empty_list_runs("f")  # a reader's real list
    assert await connector._proven_grants_after_held_runs("f", meta, "carol@example.com") is None
    assert (await connector._load_empty_list_runs())["f"] == 1


async def test_an_empty_permission_list_for_a_new_my_drive_item_still_grants_its_reader(ws: Workspace) -> None:
    carol = "carol@example.com"  # not a synced user: Bob is the only one who reads it
    ws.world.add_user(carol)
    ws.world.add_item("f", "x.txt", parent=f"root-{carol.split('@')[0]}", owner=carol, perms=[reader(BOB)])
    ws.world.files["f"].perm_access = "empty"
    await ws.sync()
    assert (BOB, "USER", "READ") in ws.grants("f"), "nothing is stored to go stale, so the reader is not shut out"


async def test_an_empty_permission_list_for_a_shared_drive_item_still_lets_its_reader_in(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Team", {BOB: "reader"})
    ws.world.add_item("g", "x.txt", parent="sd-1")
    await ws.sync()
    # A reader of a shared drive item is answered with no entries. With no Manager to list it, Bob, a member,
    # reaches it from the drive, not through a grant of his own.
    assert reaches(ws, BOB, "g")
    assert not ws.incomplete


async def test_a_limited_item_whose_permission_list_comes_back_empty_stops_inheriting(ws: Workspace) -> None:
    carol = "carol@example.com"
    ws.world.add_user(carol)
    ws.world.add_drive("sd-1", "Team", {BOB: "reader"})
    ws.world.folder("dir", "Plans", parent="sd-1", perms=[reader(carol)])
    # A folder: "limited access isn't available for files"
    # (https://developers.google.com/workspace/drive/api/guides/limited-expansive-access).
    ws.world.folder("f", "Sub", parent="dir")
    ws.world.files["f"].perm_access = "all"
    await ws.sync()
    assert ws.records.records["f"].inherit_permissions is True

    ws.world._mutate("f", lambda: ws.world._bump("f", inheritedPermissionsDisabled=True))
    ws.world.files["f"].perm_access = None  # Bob, a shared drive reader, is answered with no entries
    await ws.sync()

    assert "f" in ws.records.stopped_inheriting, "known from its metadata: a limited item inherits nothing"
    assert ws.records.records["f"].inherit_permissions is False
    assert (carol, "USER", "READ") not in ws.grants("f"), "the folder's share no longer reaches it"


async def test_a_limited_shared_drive_item_answered_with_an_empty_list_keeps_its_own_audience_share(ws: Workspace) -> None:
    dana = "dana@example.com"
    ws.world.add_user(dana)
    # Dana, a Manager, lets the first run read the item's sharing; then she leaves and nobody can.
    ws.world.add_drive("sd-1", "Team", {BOB: "reader", dana: "organizer"})
    ws.world.folder("dir", "Plans", parent="sd-1", perms=[discoverable("anyone")])
    # A folder: "limited access isn't available for files"
    # (https://developers.google.com/workspace/drive/api/guides/limited-expansive-access).
    ws.world.folder("f", "Sub", parent="dir", perms=[discoverable("anyone")])
    await ws.sync()
    assert ("workspace-members", "GROUP", "READ") in ws.grants("f")

    del ws.world.drives["sd-1"]["members"][dana]
    ws.world._mutate("f", lambda: ws.world._bump("f", inheritedPermissionsDisabled=True))
    await ws.sync()

    assert "f" in ws.records.stopped_inheriting
    assert ("workspace-members", "GROUP", "READ") in ws.grants("f"), "its own share, though the folder has the same"


async def test_an_unreadable_item_that_is_not_limited_keeps_inheriting(ws: Workspace) -> None:
    ws.world.add_item("f", "x.txt", parent="root-alice", owner=ALICE, perms=[discoverable("anyone")])
    await ws.sync()
    ws.world.rename("f", "y.txt")
    ws.http.fail("GET", "/drive/v3/files/f/permissions", 500, "backendError")
    await ws.sync()
    assert "f" not in ws.records.stopped_inheriting


def _listed_without(ws: Workspace, group_email: str) -> None:
    """The directory's group listing leaves this group out, as a cut listing would; the group still exists."""
    real = next(h for m, p, h in ws.http._routes if m == "GET" and p.pattern.endswith("/groups$"))

    def listing(req: ApiRequest) -> object:
        page = real(req)
        if isinstance(page, dict):
            page = {**page, "groups": [g for g in page.get("groups", []) if g["email"] != group_email]}
        return page

    ws.http.route("GET", r"/admin/directory/v1/groups", listing)


async def test_a_group_whose_member_listing_answers_not_found_is_kept_while_the_directory_still_has_it(
    ws: Workspace,
) -> None:
    ws.world.add_group("eng@example.com", [BOB])
    await ws.sync()
    assert "eng@example.com" in ws.records.user_groups

    _listed_without(ws, "eng@example.com")
    ws.world.unlistable_groups["eng@example.com"] = 404
    await ws.sync()

    assert "eng@example.com" not in ws.records.deleted_groups, "groups.get still finds it: not deleted"


async def test_a_group_the_directory_no_longer_has_is_deleted(ws: Workspace) -> None:
    ws.world.add_group("eng@example.com", [BOB])
    await ws.sync()

    del ws.world.groups["eng@example.com"]
    await ws.sync()

    assert "eng@example.com" in ws.records.deleted_groups


LABS = "zed@labs.example.org"
XIA = "xia@labs.example.org"
YAN = "yan@labs.example.org"


def two_domains(ws: Workspace, *, reach_all: bool) -> None:
    """An account with a second verified domain, and a file each of Alice and Bob shares with their domain alone."""
    ws.world.other_domains = {"labs.example.org": []}
    for email in (LABS, XIA, YAN):
        ws.world.add_user(email)
    ws.world.domain_share_reaches_all = reach_all
    ws.world.add_item("f", "x.txt", parent="root-alice", owner=ALICE, perms=[discoverable("domain", domain="example.com")])
    ws.world.add_item("f2", "b.txt", parent="root-bob", owner=BOB, perms=[discoverable("domain", domain="example.com")])


def on_labs(email: str | None) -> bool:
    return (email or "").rpartition("@")[2] == "labs.example.org"


def _reach_state(ws: Workspace, domain: str) -> dict | None:
    return ws.sync_points.value(f"domain_share_reach_{domain}")


def reach(ws: Workspace, domain: str = "example.com", other: str = "labs.example.org") -> bool | None:
    """Google's stored answer to whether a share with `domain` reaches the people of `other`; None if it has none."""
    stored = _reach_state(ws, domain)
    return (json.loads(stored["state"])["answers"].get(other) or [None])[0] if stored else None


def yes_by(ws: Workspace, domain: str = "example.com", other: str = "labs.example.org") -> list[str]:
    """The people whose yes is waiting for a later run to agree."""
    stored = _reach_state(ws, domain)
    return (json.loads(stored["state"])["answers"].get(other) or [None, 0, []])[2] if stored else []


async def settle(ws: Workspace) -> None:
    """Three runs: one that finds the files to ask with, one that asks, and one whose other people confirm a yes."""
    for _ in range(3):
        await ws.sync()


def asked_by_labs(ws: Workspace, since: int = 0, ids: tuple[str, ...] = ("f", "f2")) -> list[str]:
    return [f for r in ws.http.requests[since:] if on_labs(r.identity)
            and (f := r.path.rsplit("/", 1)[-1]) in ids]


def reach_domains(ws: Workspace, domain: str = "example.com") -> list[str]:
    return _reach_state(ws, domain)["domains"]


def domain_members(ws: Workspace, domain: str) -> set[str]:
    return {m.email for m in ws.records.user_groups[f"domain-members:{domain}"][1]}


def age(ws: Workspace, domain: str = "example.com", *, days: int | None = None) -> None:
    """Make the stored answers due to be asked again: answered `days` ago, or at the epoch."""
    stored = _reach_state(ws, domain)
    state = json.loads(stored["state"])
    at = 0 if days is None else int(time.time() * 1000) - days * 24 * 60 * 60 * 1000
    state["answers"] = {other: [answer, at, *rest] for other, (answer, _, *rest) in state["answers"].items()}
    stored["state"] = json.dumps(state)


async def test_google_answers_that_a_share_with_a_domain_reaches_the_other_domains_and_its_group_holds_them(ws: Workspace) -> None:
    two_domains(ws, reach_all=True)
    await settle(ws)

    assert ("domain-members:example.com", "GROUP", "READ") in ws.grants("f")
    assert LABS in domain_members(ws, "example.com")
    assert reach(ws) is True and reach_domains(ws) == ["example.com", "labs.example.org"]


async def test_a_member_a_domain_share_reaches_from_another_domain_keeps_their_grant_below_a_folder_turning_limited(
    ws: Workspace,
) -> None:
    two_domains(ws, reach_all=True)
    ws.records.active_users = [*ws.records.active_users, User(id="u-labs", email=LABS, is_active=True)]
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", LABS: "reader"})
    ws.world.folder("dir", "Plans", parent="sd-1")
    ws.world.add_item("g", "g.txt", parent="dir", perms=[discoverable("domain", domain="example.com")])
    await settle(ws)
    assert reach(ws) is True and LABS in domain_members(ws, "example.com")
    _old_style_grant(ws, "g", LABS)

    ws.world._mutate("dir", lambda: ws.world._bump("dir", inheritedPermissionsDisabled=True))
    await ws.sync()

    # His own grant stood in for membership and goes; the share with example.com, which reaches him, stays.
    assert ("domain-members:example.com", "GROUP", "READ") in ws.grants("g")
    assert LABS in domain_members(ws, "example.com")


async def test_without_a_licence_key_a_due_reach_answer_is_not_asked_and_waits(ws: Workspace) -> None:
    two_domains(ws, reach_all=True)
    await settle(ws)
    age(ws)  # due to be asked again
    before = json.dumps(_reach_state(ws, "example.com"), sort_keys=True)
    ws.records.skips_permission_writes = AsyncMock(return_value=True)  # unlicensed
    since = len(ws.http.requests)

    await ws.sync()

    assert not [r.path for r in ws.http.requests[since:] if r.path.endswith("/permissions")], "no sharing read"
    assert json.dumps(_reach_state(ws, "example.com"), sort_keys=True) == before, "kept for a licensed run"
    assert LABS in domain_members(ws, "example.com"), "the stored yes still reaches labs"
    # What "can anyone else open it" asks: without the stored yes, labs would be a definite "nobody".
    assert LABS.lower() in ws.connector._audience_people("domain-members:example.com")[1]


async def test_a_licence_that_cannot_be_read_does_not_rewrite_the_domain_groups(ws: Workspace) -> None:
    two_domains(ws, reach_all=True)
    await settle(ws)
    assert LABS in domain_members(ws, "example.com")
    ws.records.skips_permission_writes = AsyncMock(side_effect=RuntimeError("licence unreadable"))

    # Not taken as "reaches its own domain only": the write fails, and the stored groups and in-run members stand.
    with pytest.raises(RuntimeError):
        await ws.connector._write_audience_groups()
    assert LABS in domain_members(ws, "example.com")
    assert LABS.lower() in ws.connector._audience_people("domain-members:example.com")[1]


async def test_google_answers_that_a_share_with_a_domain_reaches_its_own_people_only(ws: Workspace) -> None:
    two_domains(ws, reach_all=False)
    await settle(ws)

    assert LABS not in domain_members(ws, "example.com")
    assert LABS in domain_members(ws, "labs.example.org")
    assert reach(ws) is False


async def test_each_domain_is_asked_on_its_own(ws: Workspace) -> None:
    two_domains(ws, reach_all=True)
    # Shared with labs.example.org and a person, so it cannot ask about that domain.
    ws.world.add_item("g", "g.txt", parent="root-alice", owner=ALICE, perms=[
        discoverable("domain", domain="labs.example.org"), reader(BOB),
    ])
    await settle(ws)

    assert LABS in domain_members(ws, "example.com")
    assert ("domain-members:labs.example.org", "GROUP", "READ") in ws.grants("g")
    assert ALICE not in domain_members(ws, "labs.example.org"), "an answer for example.com says nothing of labs"
    assert reach(ws, "labs.example.org", "example.com") is None


async def test_an_alias_domain_share_grants_nobody_until_google_answers_for_it(ws: Workspace) -> None:
    ws.world.other_domains = {"labs.example.org": ["alias.example.net"]}
    ws.world.add_user(LABS)
    ws.world.add_item("a", "a.txt", parent="root-alice", owner=ALICE, perms=[
        discoverable("domain", domain="alias.example.net"), reader(BOB),
    ])
    await ws.sync()

    assert ("domain-members:alias.example.net", "GROUP", "READ") in ws.grants("a")
    assert domain_members(ws, "alias.example.net") == set(), "nobody's address is on the alias"


async def test_a_reach_answer_that_cannot_be_read_grants_the_named_domain_only(ws: Workspace) -> None:
    two_domains(ws, reach_all=True)
    await settle(ws)
    assert LABS in domain_members(ws, "example.com")

    read = ws.sync_points.get_sync_point

    async def unreadable(key: str, raise_on_error: bool = False) -> dict | None:
        if key.endswith("domain_share_reach_example.com"):
            raise RuntimeError("store unavailable")
        return await read(key, raise_on_error)

    ws.sync_points.get_sync_point = unreadable
    await ws.sync()
    assert LABS not in domain_members(ws, "example.com")
    assert ("domain-members:example.com", "GROUP", "READ") in ws.grants("f")


async def test_an_unknown_reach_grants_the_named_domain_only_and_is_asked_again(ws: Workspace) -> None:
    two_domains(ws, reach_all=True)
    ws.http.fail("GET", "/drive/v3/files/f", 403, "forbidden", when=lambda r: on_labs(r.identity))
    await settle(ws)

    assert LABS not in domain_members(ws, "example.com"), "a refusal is not an answer"
    assert reach(ws) is None

    ws.http.clear_faults()
    ws.world.rename("f", "y.txt")
    await settle(ws)
    assert LABS in domain_members(ws, "example.com")


async def test_a_file_with_another_route_to_the_other_domain_cannot_ask(ws: Workspace) -> None:
    two_domains(ws, reach_all=False)
    ws.world.perm_page_size = 100  # each list on one page, as the probe needs
    # Each of these lets Zed open the file whatever a domain share reaches, so none of them can ask.
    ws.world.share("f", {"type": "user", "role": "reader", "emailAddress": LABS})
    ws.world.share("f2", {"type": "user", "role": "reader", "emailAddress": LABS})
    ws.world.add_group("labs@example.com", [LABS])
    ws.world.add_item("g", "g.txt", parent="root-alice", owner=ALICE, perms=[
        discoverable("domain", domain="example.com"), {"type": "group", "role": "reader", "emailAddress": "labs@example.com"},
    ])
    ws.world.add_item("h", "h.txt", parent="root-alice", owner=ALICE, perms=[
        discoverable("domain", domain="example.com"), discoverable("anyone"),
    ])
    ws.world.add_item("k", "k.txt", parent="root-alice", owner=ALICE, perms=[
        discoverable("domain", domain="example.com"), discoverable("domain", domain="labs.example.org"),
    ])
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", LABS: "reader"})
    ws.world.add_item("d", "d.txt", parent="sd-1", perms=[discoverable("domain", domain="example.com")])
    await settle(ws)

    assert reach(ws) is None
    assert LABS not in domain_members(ws, "example.com")


async def test_a_stale_answer_is_asked_again_and_a_narrower_one_takes_the_other_domains_out(ws: Workspace) -> None:
    two_domains(ws, reach_all=True)
    await settle(ws)
    assert LABS in domain_members(ws, "example.com")

    ws.world.domain_share_reaches_all = False
    await ws.sync()
    assert LABS in domain_members(ws, "example.com"), "a fresh answer is not asked again"

    age(ws)
    await ws.sync()
    assert reach(ws) is False
    assert LABS not in domain_members(ws, "example.com")
    assert ("domain-members:example.com", "GROUP", "READ") in ws.grants("f"), "the file keeps its grant; the group narrows"


async def test_a_wider_answer_lets_the_other_domains_in_without_reading_the_files_again(ws: Workspace) -> None:
    two_domains(ws, reach_all=False)
    await settle(ws)
    assert LABS not in domain_members(ws, "example.com")

    ws.world.domain_share_reaches_all = True
    age(ws)
    await ws.sync()
    assert reach(ws) is None and LABS not in domain_members(ws, "example.com"), "a yes waits for a later run"
    await ws.sync()
    assert reach(ws) is True
    assert LABS in domain_members(ws, "example.com")


async def test_a_new_verified_domain_asks_again_and_reads_everything_again(ws: Workspace) -> None:
    two_domains(ws, reach_all=True)
    ws.world.add_item("n", "n.txt", parent="root-alice", owner=ALICE, perms=[
        discoverable("domain", domain="new.example.net"), reader(BOB),
    ])
    await settle(ws)
    assert reach(ws) is True
    assert {g[1] for g in ws.grants("n")} == {"USER"}, "not a verified domain yet: another organization's"

    ws.world.domain_share_reaches_all = False
    ws.world.other_domains["new.example.net"] = []
    await settle(ws)
    assert reach(ws) is False and reach_domains(ws) == ["example.com", "labs.example.org", "new.example.net"]
    assert LABS not in domain_members(ws, "example.com")
    assert ("domain-members:new.example.net", "GROUP", "READ") in ws.grants("n"), "read again though it did not change"


async def test_a_domain_no_longer_verified_grants_nobody(ws: Workspace) -> None:
    two_domains(ws, reach_all=True)
    ws.world.add_item("g", "g.txt", parent="root-alice", owner=ALICE, perms=[
        discoverable("domain", domain="labs.example.org"), reader(BOB),
    ])
    await ws.sync()
    assert ("domain-members:labs.example.org", "GROUP", "READ") in ws.grants("g")

    ws.world.other_domains = {}
    for email in (LABS, XIA, YAN):
        ws.world.users.pop(email)
    await ws.sync()
    assert domain_members(ws, "labs.example.org") == set()


async def test_a_failed_write_of_the_audience_groups_on_the_first_run_heals(ws: Workspace) -> None:
    ws.world.add_item("f", "x.txt", parent="root-alice", owner=ALICE, perms=[discoverable("anyone")])
    write = ws.records.on_new_user_groups

    async def refuse_audience(groups: list) -> None:
        if any(g.source_user_group_id == "workspace-members" for g, _ in groups):
            raise RuntimeError("memory pool refused")
        await write(groups)

    ws.records.on_new_user_groups = refuse_audience
    await ws.sync()
    assert ws.incomplete is True
    assert "f" not in ws.records.records or ("workspace-members", "GROUP", "READ") not in ws.grants("f")

    ws.records.on_new_user_groups = write
    await ws.sync()
    assert ("workspace-members", "GROUP", "READ") in ws.grants("f"), "the item was held and read again"


async def test_a_discoverable_share_in_another_organizations_shared_drive_grants_no_audience(ws: Workspace) -> None:
    ws.world.add_drive("sd-x", "Partner", {ALICE: "reader"})
    ws.world.drives["sd-x"]["foreign"] = True
    ws.world.add_item("x", "x.txt", parent="sd-x", perms=[discoverable("anyone"), reader(ALICE)])
    ws.world.files["x"].perm_access = "all"  # Alice sees the whole sharing list
    await ws.sync()

    assert "x" in ws.records.records
    assert not any(g[1] == "GROUP" for g in ws.grants("x"))


async def test_a_domain_whose_people_are_all_gone_is_written_empty(ws: Workspace) -> None:
    ws.world.add_user("zed@gone.example")
    await ws.sync()
    assert "domain-members:gone.example" in ws.records.user_groups
    ws.world.users.pop("zed@gone.example")
    await ws.sync()
    assert ws.records.user_groups["domain-members:gone.example"][1] == []


async def test_a_domain_share_whose_domains_cannot_be_read_fails_the_item_and_keeps_its_stored_grants(ws: Workspace) -> None:
    ws.world.add_item("f", "x.txt", parent="root-alice", owner=ALICE, perms=[discoverable("domain", domain="example.com")])
    ws.world.add_item("g", "y.txt", parent="root-alice", owner=ALICE, perms=[discoverable("anyone")])
    await ws.sync()
    assert ("domain-members:example.com", "GROUP", "READ") in ws.grants("f")

    # A refusal, not only an outage: a refused domain list must not read as a refused permission list.
    ws.http.fail("GET", "/admin/directory/v1/customer/[^/]+/domains", 403, "forbidden")
    ws.world.share("f", {"type": "user", "role": "reader", "emailAddress": BOB})
    ws.world.share("g", {"type": "user", "role": "reader", "emailAddress": BOB})
    await ws.sync()

    assert ws.incomplete is True
    assert ("domain-members:example.com", "GROUP", "READ") in ws.grants("f"), "the stored grants stay until a read succeeds"
    assert (BOB, "USER", "READ") not in ws.grants("f")
    assert (BOB, "USER", "READ") in ws.grants("g"), "an item without a domain share does not need the domains"

    ws.http.clear_faults()
    await ws.sync()
    assert {("domain-members:example.com", "GROUP", "READ"), (BOB, "USER", "READ")} <= ws.grants("f")


async def test_a_file_deleted_from_a_filtered_out_drive_is_removed_though_a_discoverable_share_names_the_audience(
    ws: Workspace,
) -> None:
    ws.world.add_drive("sd-2", "Finance", {ALICE: "organizer"})
    ws.world.add_item("f1", "fin.txt", parent="sd-2", perms=[
        {"type": "user", "role": "writer", "emailAddress": BOB}, discoverable("domain", domain="example.com"),
    ])
    ws.filters(drive_ids={"operator": "not_in", "type": "list", "value": ["sd-2"]})
    await ws.sync()
    assert ("domain-members:example.com", "GROUP", "READ") in ws.grants("f1")

    ws.world.delete("f1")
    await ws.sync()
    assert "f1" not in ws.records.records


async def test_a_reindex_on_a_fresh_instance_keeps_the_audience_grant(ws: Workspace) -> None:
    ws.world.add_item("f", "x.txt", parent="root-alice", owner=ALICE, perms=[discoverable("anyone")])
    await ws.sync()
    old = ws.connector
    ws.connector = None
    fresh = await ws.connector_()
    assert not fresh._audience_groups
    ws.world.share("f", {"type": "user", "role": "reader", "emailAddress": BOB})

    await fresh.reindex_records([ws.records.records["f"]])

    assert ("workspace-members", "GROUP", "READ") in ws.grants("f")
    assert (BOB, "USER", "READ") in ws.grants("f")
    await old.cleanup()


async def test_a_failed_audience_write_does_not_stop_the_sync_and_keeps_the_stored_groups(ws: Workspace) -> None:
    ws.world.add_item("f", "x.txt", parent="root-alice", owner=ALICE, perms=[discoverable("anyone")])
    await ws.sync()
    stored_members = list(ws.records.user_groups["workspace-members"][1])
    write = ws.records.on_new_user_groups

    async def refuse_audience(groups: list) -> None:
        if any(g.source_user_group_id == "workspace-members" for g, _ in groups):
            raise RuntimeError("memory pool refused")
        await write(groups)

    ws.records.on_new_user_groups = refuse_audience
    ws.world.add_item("g", "y.txt", parent="root-alice", owner=ALICE, perms=[discoverable("anyone")])
    ws.world.add_user("cara@example.com")  # the group changes, so it is written
    await ws.sync()

    assert ws.incomplete is True, "reported, and tried again next run"
    assert "g" in ws.records.records
    assert ("workspace-members", "GROUP", "READ") in ws.grants("g"), "the stored group is still granted"
    assert ws.records.user_groups["workspace-members"][1] == stored_members


async def test_one_owners_files_alone_do_not_widen_a_domain_share(ws: Workspace) -> None:
    two_domains(ws, reach_all=True)
    ws.world.add_item("f3", "c.txt", parent="root-alice", owner=ALICE, perms=[discoverable("domain", domain="example.com")])
    ws.world.files["f2"].perms = [reader(ALICE)]  # Bob's file can no longer ask
    await settle(ws)

    assert reach(ws) is None, "one owner can open each of their files to the person asked"
    assert LABS not in domain_members(ws, "example.com")


async def test_a_share_given_to_the_person_asked_while_asking_is_not_an_answer(ws: Workspace) -> None:
    two_domains(ws, reach_all=False)

    def share_with_the_person(req: object) -> bool:
        file_id = req.path.rsplit("/", 1)[-1]
        who = req.identity or ""
        if on_labs(who) and file_id in ("f", "f2") and not ws.world.can_open(file_id, who):
            ws.world.files[file_id].perms.append(reader(who))
        return False

    ws.http.fail("GET", "/drive/v3/files/f2?$|/drive/v3/files/f$", 500, None, when=share_with_the_person)
    await settle(ws)

    assert reach(ws) is None, "the owner reads the file again after the person, and it changed"
    assert yes_by(ws) == [], "not even a yes waiting for another run"
    assert LABS not in domain_members(ws, "example.com")


async def test_a_file_at_the_top_of_its_owners_drive_is_asked_with_first(ws: Workspace) -> None:
    two_domains(ws, reach_all=True)
    ws.world.folder("dir", "Team", parent="root-alice", owner=ALICE)
    ws.world.add_item("e", "e.txt", parent="dir", owner=ALICE, perms=[discoverable("domain", domain="example.com")])
    await settle(ws)

    asked = asked_by_labs(ws, ids=("f", "f2", "e"))
    assert asked[:2] == ["f", "f2"] or asked[:2] == ["f2", "f"], asked
    assert "e" not in asked, "two owners answered before it was needed"


async def test_the_person_asked_is_picked_at_random_and_a_yes_is_confirmed_by_someone_else(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.connectors.sources.google.drive.team.connector as drive_connector

    two_domains(ws, reach_all=True)
    offered: list[list[str]] = []

    def choice(people: list) -> object:
        offered.append(sorted(u.email for u in people))
        return people[-1]

    monkeypatch.setattr(drive_connector.secrets, "choice", choice)
    await settle(ws)

    assert offered[0] == [XIA, YAN, LABS], "everyone on the other domain who can answer"
    assert offered[-1] == [XIA, YAN], "the confirming run asks someone other than who said yes"
    assert reach(ws) is True


async def test_a_person_with_an_address_on_the_shared_domain_is_not_asked(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.connectors.sources.google.drive.team.connector as drive_connector

    two_domains(ws, reach_all=False)
    ws.world.aliases["zed@example.com"] = LABS  # Zed reaches example.com shares through the alias
    monkeypatch.setattr(drive_connector.secrets, "choice", lambda people: people[-1])
    await ws.sync()
    await ws.sync()

    assert reach(ws) is False, "Yan was asked, not Zed"
    assert YAN not in domain_members(ws, "example.com")


async def test_an_answer_for_one_domain_widens_a_share_to_that_domain_only(ws: Workspace) -> None:
    two_domains(ws, reach_all=False)
    ws.world.other_domains["third.example.net"] = []
    ws.world.add_user("tom@third.example.net")
    ws.world.domain_share_reaches = {("example.com", "labs.example.org")}
    await settle(ws)

    assert reach(ws) is True and reach(ws, other="third.example.net") is False
    assert LABS in domain_members(ws, "example.com")
    assert "tom@third.example.net" not in domain_members(ws, "example.com")


async def test_an_audience_group_whose_people_did_not_change_is_not_written_again(ws: Workspace) -> None:
    await ws.sync()
    written: list[str] = []
    write = ws.records.on_new_user_groups

    async def record(groups: list) -> None:
        written.extend(g.source_user_group_id for g, _ in groups)
        await write(groups)

    ws.records.on_new_user_groups = record
    await ws.sync()
    assert not [g for g in written if g.startswith(("workspace-members", "domain-members:"))]

    ws.world.users[BOB].suspended = True
    await ws.sync()
    assert {"workspace-members", "domain-members:example.com"} <= set(written)
    assert BOB not in domain_members(ws, "example.com")


async def test_a_group_written_part_way_is_written_again_when_the_answer_goes_back(ws: Workspace) -> None:
    two_domains(ws, reach_all=False)
    await settle(ws)
    assert LABS not in domain_members(ws, "example.com")
    write = ws.records.on_new_user_groups

    async def store_then_fail(groups: list) -> None:
        await write(groups)
        raise RuntimeError("connection lost after the write")

    ws.records.on_new_user_groups = store_then_fail
    ws.world.domain_share_reaches_all = True
    age(ws)
    await ws.sync()
    await ws.sync()  # the yes is confirmed, and the wider group stored before the write fails
    assert ws.incomplete is True and LABS in domain_members(ws, "example.com")

    ws.records.on_new_user_groups = write
    ws.world.domain_share_reaches_all = False
    age(ws)
    await ws.sync()
    assert reach(ws) is False
    assert LABS not in domain_members(ws, "example.com"), "the narrow group is written though it was before"


async def test_a_file_first_seen_this_run_is_not_asked_with(ws: Workspace) -> None:
    two_domains(ws, reach_all=True)
    await ws.sync()
    assert asked_by_labs(ws) == [], "a file is asked with only once a later run finds it unchanged"
    assert reach(ws) is None


async def test_a_file_that_changed_since_the_earlier_run_is_not_asked_with(ws: Workspace) -> None:
    two_domains(ws, reach_all=True)
    await ws.sync()


    def new_role() -> None:  # still the domain's alone
        ws.world.files["f"].perms = [discoverable("domain", domain="example.com", role="commenter")]

    ws.world._mutate("f", new_role)
    before = len(ws.http.requests)
    await ws.sync()
    # Seen changed at the start of this run, and read again later in it: still not asked with until a later run.
    assert "f" not in asked_by_labs(ws, before) and "f2" in asked_by_labs(ws, before)


async def test_a_yes_that_another_person_does_not_repeat_on_a_later_run_does_not_widen(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.connectors.sources.google.drive.team.connector as drive_connector

    two_domains(ws, reach_all=False)
    monkeypatch.setattr(drive_connector.secrets, "choice", lambda people: people[-1])
    await ws.sync()
    # Someone briefly shares both files by link while Zed is asked, and takes it away before the owner looks again.
    can_open = ws.world.can_open
    ws.world.can_open = lambda file_id, email: email == LABS and file_id in ("f", "f2") or can_open(file_id, email)
    await ws.sync()
    assert yes_by(ws) == [LABS] and LABS not in domain_members(ws, "example.com"), "one run's yes is not enough"

    ws.world.can_open = can_open
    await ws.sync()
    assert reach(ws) is False, "Yan, asked next, cannot open them"
    assert LABS not in domain_members(ws, "example.com")


async def test_audience_groups_are_all_written_again_after_a_day(ws: Workspace) -> None:
    await ws.sync()
    group, members = ws.records.user_groups["workspace-members"]
    ws.records.user_groups["workspace-members"] = (group, [m for m in members if m.email != BOB])  # removed in the store only
    await ws.sync()
    assert BOB not in {m.email for m in ws.records.user_groups["workspace-members"][1]}, "unchanged at the source: skipped"

    ws.sync_points.value("audience_group_digests")["written_at"] = 0
    await ws.sync()
    assert BOB in {m.email for m in ws.records.user_groups["workspace-members"][1]}


async def test_the_audience_people_asked_are_picked_at_random(ws: Workspace, monkeypatch: pytest.MonkeyPatch) -> None:
    import app.connectors.sources.google.drive.team.connector as drive_connector

    for email in ("a1@example.com", "a2@example.com", "a3@example.com", "a4@example.com"):
        ws.world.add_user(email)
        ws.records.active_users = [*ws.records.active_users, User(id=f"u-{email}", email=email, is_active=True)]
    _audience_file_in_an_unwalked_drive(ws, discoverable("anyone"))
    await ws.sync()
    pools: list[list[str]] = []
    chosen: set[str] = set()

    class Picker:
        def sample(self, pool: list, k: int) -> list:
            pools.append(sorted(u.email for u in pool))
            chosen.update(u.email for u in pool[-k:])
            return pool[-k:]

    monkeypatch.setattr(drive_connector.secrets, "SystemRandom", Picker)
    ws.world.files["g1"].perms = [p for p in ws.world.files["g1"].perms if p.get("type") != "anyone"]
    ws.world.unshare("g1", BOB)
    before = len(ws.http.requests)
    await ws.sync()

    assert pools and BOB not in pools[0] and len(pools[0]) > 3
    asked = {r.identity for r in ws.http.requests[before:] if r.path.endswith("/files/g1") and r.identity != BOB}
    assert len(chosen) == 3 and asked == chosen, "only the people picked are asked"
    assert "g1" not in ws.records.records


async def test_a_refusal_from_every_audience_person_asked_is_not_a_no(ws: Workspace) -> None:
    _audience_file_in_an_unwalked_drive(ws, discoverable("anyone"))
    await ws.sync()
    ws.world.unshare("g1", BOB)
    # Still shared with everyone, but the people asked are refused (their own settings), not told it is not there.
    ws.http.fail("GET", "/drive/v3/files/g1", 403, "insufficientFilePermissions", when=lambda r: r.identity != BOB)
    await ws.sync()
    assert "g1" in ws.records.records and ws.incomplete is True


def audience_members(ws: Workspace, group_id: str) -> set[str]:
    return {m.email for m in ws.records.user_groups[group_id][1]}


async def test_a_cut_user_listing_that_leaves_out_a_member_keeps_them_in_the_audience(ws: Workspace) -> None:
    ws.world.add_item("f", "x.txt", parent="root-alice", owner=ALICE, perms=[discoverable("anyone")])
    await ws.sync()
    assert BOB in audience_members(ws, "workspace-members")

    ws.world.cut_user_listing = {BOB}
    await ws.sync()
    assert ws.incomplete is True
    assert BOB in audience_members(ws, "workspace-members"), "left out of a cut listing is unknown, not gone"
    assert BOB in domain_members(ws, "example.com")
    assert ("workspace-members", "GROUP", "READ") in ws.grants("f")

    ws.world.cut_user_listing = None
    ws.world.users[BOB].suspended = True
    await ws.sync()
    assert BOB not in audience_members(ws, "workspace-members"), "the next complete listing writes the groups exactly"


async def test_a_cut_user_listing_that_shows_someone_suspended_takes_them_out_of_the_audience(ws: Workspace) -> None:
    await ws.sync()
    ws.world.cut_user_listing = {ALICE}
    ws.world.users[BOB].suspended = True
    await ws.sync()
    assert BOB not in audience_members(ws, "workspace-members") and BOB not in domain_members(ws, "example.com")
    assert ALICE in audience_members(ws, "workspace-members")


async def test_a_reach_answer_that_narrows_on_a_cut_listing_takes_the_other_domains_out(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.connectors.sources.google.drive.team.connector as drive_connector

    # Fixed picks, so someone the cut listing shows and who did not say yes is left to ask: random ones could leave
    # nobody, and a check that learns nothing gives no "no" (the group narrows all the same).
    monkeypatch.setattr(drive_connector.secrets, "choice", lambda people: people[-1])
    two_domains(ws, reach_all=True)
    await settle(ws)
    assert {LABS, XIA, YAN} <= domain_members(ws, "example.com")

    ws.world.domain_share_reaches_all = False
    age(ws)
    ws.world.cut_user_listing = {ADMIN, XIA}
    await ws.sync()
    assert reach(ws) is False
    assert not {LABS, XIA, YAN} & domain_members(ws, "example.com"), "Xia too, though the cut listing left her out"
    assert ALICE in domain_members(ws, "example.com")


def _probe_files(ws: Workspace, domain: str = "example.com") -> list[str]:
    return [c["file_id"] for c in json.loads(_reach_state(ws, domain)["state"])["candidates"]]


async def test_a_recheck_that_learns_nothing_keeps_a_yes_until_it_is_too_old(ws: Workspace) -> None:
    two_domains(ws, reach_all=True)
    await settle(ws)
    assert reach(ws) is True and LABS in domain_members(ws, "example.com")
    said_yes = yes_by(ws)

    # Every person asked times out: nothing is learned, so the yes and who said it stay, and it is asked again.
    ws.http.fail("GET", "/drive/v3/files/f2?$|/drive/v3/files/f$", 500, "backendError",
                 when=lambda r: on_labs(r.identity))
    age(ws, days=8)
    await ws.sync()
    assert reach(ws) is True and yes_by(ws) == said_yes
    assert LABS in domain_members(ws, "example.com"), "a timeout is not a no"

    age(ws, days=31)
    await ws.sync()
    assert reach(ws) is None and yes_by(ws) == []
    assert LABS not in domain_members(ws, "example.com"), "a yes that could not be asked again for a month narrows"
    assert ("domain-members:example.com", "GROUP", "READ") in ws.grants("f")

    ws.http.clear_faults()
    await ws.sync()
    await ws.sync()
    assert reach(ws) is True and LABS in domain_members(ws, "example.com")


async def test_probe_files_that_are_gone_make_room_for_new_ones(ws: Workspace) -> None:
    two_domains(ws, reach_all=True)
    for email in (CAROL, "dave@example.com"):  # people whose Drive is synced
        ws.world.add_user(email)
        ws.records.active_users = [*ws.records.active_users, User(id=f"u-{email}", email=email, is_active=True)]
    for file_id, owner in (("f3", ALICE), ("f4", BOB), ("f5", CAROL), ("f6", CAROL)):
        root = f"root-{owner.split('@')[0]}"
        ws.world.add_item(file_id, f"{file_id}.txt", parent=root, owner=owner, perms=[discoverable("domain", domain="example.com")])
    await settle(ws)
    assert reach(ws) is True and sorted(_probe_files(ws)) == ["f", "f2", "f3", "f4", "f5", "f6"]

    for file_id in ("f", "f2", "f3", "f4", "f5"):
        ws.world.delete(file_id)
    ws.world.trash("f6")
    ws.world.add_item("n", "n.txt", parent="root-dave", owner="dave@example.com", perms=[discoverable("domain", domain="example.com")])
    age(ws, days=8)
    await ws.sync()
    assert LABS in domain_members(ws, "example.com"), "no file left to ask with is not a no"
    assert _probe_files(ws) == ["n"], "files deleted or in the trash are dropped, and the new one is kept"

    before = len(ws.http.requests)
    await ws.sync()
    assert asked_by_labs(ws, before, ids=("n",)), "the weekly check asks with the new file"
    assert reach(ws) is True


async def test_unchanged_audience_groups_are_noted_as_kept_so_a_full_sync_keeps_their_members(ws: Workspace) -> None:
    ws.world.add_item("f", "x.txt", parent="root-alice", owner=ALICE, perms=[discoverable("anyone")])
    await ws.sync()
    ws.records.kept_user_groups.clear()

    await ws.sync()
    assert {"workspace-members", "domain-members:example.com"} <= set(ws.records.kept_user_groups)


async def test_a_reindex_on_a_fresh_instance_keeps_a_shared_drive_items_audience_grant(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer"})
    ws.world.add_item("d", "d.txt", parent="sd-1", perms=[{**reader(ALICE), "role": "writer"}, discoverable("domain", domain="example.com")])
    await ws.sync()
    assert ("domain-members:example.com", "GROUP", "READ") in ws.grants("d")
    old = ws.connector
    ws.connector = None
    fresh = await ws.connector_()
    ws.world.share("d", reader(BOB))

    ws.http.fail("GET", "/drive/v3/drives", 500, "backendError")
    await fresh.reindex_records([ws.records.records["d"]])
    assert ("domain-members:example.com", "GROUP", "READ") in ws.grants("d"), "an unlisted drive is not another organization's"
    assert (BOB, "USER", "READ") not in ws.grants("d"), "the stored grants stay until the item can be read"
    assert ws.sync_points.status_changes[-1][0] == [ws.records.records["d"].id], "left to be retried"

    ws.http.clear_faults()
    await fresh.reindex_records([ws.records.records["d"]])
    assert {("domain-members:example.com", "GROUP", "READ"), (BOB, "USER", "READ")} <= ws.grants("d")
    await old.cleanup()


async def test_a_reindex_on_a_fresh_instance_keeps_a_members_only_drive_to_its_members(ws: Workspace) -> None:
    ws.world.add_drive("sd-m", "Members", {ALICE: "organizer"}, MEMBERS_ONLY)
    ws.world.add_item("m", "m.txt", parent="sd-m", perms=[{**reader(ALICE), "role": "writer"}])
    await ws.sync()
    old = ws.connector
    ws.connector = None
    fresh = await ws.connector_()
    ws.world.share("m", reader(BOB))  # Bob is not a member: the drive's restriction keeps him out

    await fresh.reindex_records([ws.records.records["m"]])

    assert (BOB, "USER", "READ") not in ws.grants("m")
    assert (ALICE, "USER", "WRITE") in ws.grants("m")
    await old.cleanup()


async def test_an_unreadable_domain_list_keeps_a_domain_groups_stored_people_until_it_is_read(ws: Workspace) -> None:
    ws.world.other_domains = {"labs.example.org": ["alias.example.net"]}
    for email in (LABS, XIA, YAN):
        ws.world.add_user(email)
    ws.records.active_users = [*ws.records.active_users, *(User(id=f"u-{e}", email=e, is_active=True) for e in (LABS, XIA))]
    # Nobody's address is on the alias: its group holds only the people a share with it reaches.
    ws.world.domain_share_reaches = {("alias.example.net", "example.com")}
    ws.world.add_item("a1", "a1.txt", parent="root-zed", owner=LABS, perms=[discoverable("domain", domain="alias.example.net")])
    ws.world.add_item("a2", "a2.txt", parent="root-xia", owner=XIA, perms=[discoverable("domain", domain="alias.example.net")])
    await settle(ws)
    assert domain_members(ws, "alias.example.net") == {ADMIN, ALICE, BOB}

    ws.world.domains_unreadable = True
    ws.world.users[BOB].suspended = True
    ws.world.add_user("dave@example.com")
    await ws.sync()
    assert ws.incomplete is True
    assert domain_members(ws, "alias.example.net") == {ADMIN, ALICE}, "unknown is not empty; Bob, shown suspended, goes"

    ws.world.domains_unreadable = False
    await ws.sync()
    assert domain_members(ws, "alias.example.net") == {ADMIN, ALICE, "dave@example.com"}, "written exactly again"


async def test_a_removal_on_a_cut_listing_that_left_out_who_can_open_the_file_waits_for_a_complete_one(ws: Workspace) -> None:
    two_domains(ws, reach_all=False)
    ws.records.active_users = [*ws.records.active_users, User(id="u-zed", email=LABS, is_active=True)]
    ws.world.share("f", reader(LABS))
    await ws.sync()
    assert ("domain-members:example.com", "GROUP", "READ") in ws.grants("f") and (LABS, "USER", "READ") in ws.grants("f")

    # Only Zed is listed; the domain share stays, so Alice and everyone on example.com can still open the file.
    ws.world.cut_user_listing = {ADMIN, ALICE, BOB, XIA, YAN}
    ws.world.unshare("f", LABS)
    held = ws.user_checkpoint(LABS)
    await ws.sync()
    assert "f" in ws.records.records, "people the listing left out were not asked"
    assert ws.incomplete is True and ws.user_checkpoint(LABS) == held, "the change is read again"
    assert (LABS, "USER", "READ") not in ws.grants("f"), "Zed cannot open it: his own grant goes at once"
    assert ("domain-members:example.com", "GROUP", "READ") in ws.grants("f")

    ws.world.cut_user_listing = None
    await ws.sync()
    assert "f" in ws.records.records
    assert (LABS, "USER", "READ") not in ws.grants("f")
    assert ("domain-members:example.com", "GROUP", "READ") in ws.grants("f")
    assert ws.user_checkpoint(LABS) != held


async def test_a_removal_asks_the_people_of_a_domain_a_share_reaches_when_its_own_have_run_out(ws: Workspace) -> None:
    tom = "tom@third.example.net"
    two_domains(ws, reach_all=False)
    ws.world.other_domains["third.example.net"] = []
    ws.world.add_user(tom)
    ws.world.domain_share_reaches = {("example.com", "labs.example.org")}
    ws.world.add_item("g", "g.txt", parent="root-admin", owner=ADMIN, perms=[discoverable("domain", domain="example.com"), reader(tom)])
    ws.records.active_users = [*ws.records.active_users, *(User(id=f"u-{e}", email=e, is_active=True) for e in (tom, LABS, XIA))]
    await settle(ws)
    assert reach(ws) is True and {LABS, XIA} <= domain_members(ws, "example.com")

    # Nobody on example.com uses this deployment any more; the people of labs.example.org still open the file.
    ws.records.active_users = [u for u in ws.records.active_users if u.email in (tom, LABS, XIA)]
    ws.world.unshare("g", tom)
    await ws.sync()
    assert "g" in ws.records.records, "the people the share reaches were asked"
    assert (tom, "USER", "READ") not in ws.grants("g")


async def test_a_removal_nobody_answers_for_takes_the_reporters_own_grant_at_once(ws: Workspace) -> None:
    _audience_file_in_an_unwalked_drive(ws, discoverable("anyone"))
    await ws.sync()
    assert (BOB, "USER", "WRITE") in ws.grants("g1")
    ws.world.unshare("g1", BOB)
    ws.http.fail("GET", "/drive/v3/files/g1", 403, "insufficientFilePermissions", when=lambda r: r.identity != BOB)
    await ws.sync()
    assert "g1" in ws.records.records and ws.incomplete is True
    assert (BOB, "USER", "WRITE") not in ws.grants("g1"), "Bob cannot open it, whatever the others can"
    assert ("workspace-members", "GROUP", "READ") in ws.grants("g1"), "the audience's grant waits"

    ws.http.clear_faults()
    await ws.sync()
    assert "g1" in ws.records.records, "the audience still opens it"
    assert (BOB, "USER", "WRITE") not in ws.grants("g1")


async def test_a_shared_drive_removal_on_a_cut_listing_takes_the_reporters_grant_and_waits(ws: Workspace) -> None:
    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "writer"})
    ws.world.add_item("d", "d.txt", parent="sd-1", perms=[{**reader(BOB), "role": "writer"}])
    await ws.sync()
    assert BOB in {g[0] for g in ws.grants("d")}

    # The drive's feed, read by Bob on a run whose listing left out Alice, a member, reports the file removed.
    connector = await ws.connector_()
    connector._listing_cut = True
    connector.synced_users = [u for u in connector.synced_users if u.email == BOB]
    connector.synced_user_emails, connector._deployment_emails = {BOB}, None
    ws.world.delete("d")
    bob = connector.synced_users[0]
    with pytest.raises(RuntimeError, match="left out"):
        await connector._apply_shared_drive_removal("d", bob, "sd-1", await connector._build_user_drive_data_source(bob))
    assert "d" in ws.records.records, "Alice was not asked"
    assert BOB not in {g[0] for g in ws.grants("d")}, "Bob's own grant goes at once"

    await ws.sync()
    assert "d" not in ws.records.records, "the next complete listing settles it"


async def test_a_shared_drive_removal_keeps_a_file_a_member_group_nobody_can_list_may_still_open(ws: Workspace) -> None:
    ws.world.add_group("team@example.com", [CAROL])
    ws.world.add_drive("sd-1", "Team", {BOB: "writer", "team@example.com": "reader"})
    ws.world.add_item("d", "d.txt", parent="sd-1", perms=[{**reader(BOB), "role": "writer"}])
    await ws.sync()
    assert BOB in {g[0] for g in ws.grants("d")}

    # Bob leaves the drive, so its feed reports the file removed for him; team@'s members still open it, but the
    # directory will not list them.
    connector = await ws.connector_()
    ws.world.drives["sd-1"]["members"].pop(BOB)
    ws.world.files["d"].perms = []
    ws.world.unlistable_groups["team@example.com"] = 403
    connector._drive_member_emails, connector._group_members_cache = {}, {}
    bob = next(u for u in connector.synced_users if u.email == BOB)
    await connector._apply_shared_drive_removal("d", bob, "sd-1", await connector._build_user_drive_data_source(bob))

    assert "d" in ws.records.records, "members that cannot be listed are not nobody"
    assert BOB not in {g[0] for g in ws.grants("d")}, "Bob's own grant goes"


async def test_a_not_found_from_another_domain_on_a_cut_listing_still_counts_the_people_it_left_out(ws: Workspace) -> None:
    tom = "tom@third.example.net"
    two_domains(ws, reach_all=False)
    ws.world.other_domains["third.example.net"] = []
    ws.world.add_user(tom)
    ws.world.domain_share_reaches = {("example.com", "labs.example.org")}
    ws.world.add_item("g", "g.txt", parent="root-admin", owner=ADMIN, perms=[discoverable("domain", domain="example.com"), reader(tom)])
    ws.records.active_users = [*ws.records.active_users, *(User(id=f"u-{e}", email=e, is_active=True) for e in (tom, LABS, XIA))]
    await settle(ws)
    assert reach(ws) is True and {ALICE, BOB, LABS} <= domain_members(ws, "example.com")

    # The listing leaves out everyone on example.com, who can still open the file; the labs people asked say
    # "not found" (the reach changed, which the stored answer does not know yet).
    ws.world.cut_user_listing = {ADMIN, ALICE, BOB}
    ws.world.domain_share_reaches = set()
    ws.world.unshare("g", tom)
    await ws.sync()
    assert "g" in ws.records.records, "Alice and Bob were not asked"
    assert ws.incomplete is True and (tom, "USER", "READ") not in ws.grants("g")


def _grant_delete_fails_once(ws: Workspace) -> None:
    delete = ws.records.delete_permission_from_record
    failed: list[str] = []

    async def flaky(record_id: str, user_email: str, connector_id: str | None = None) -> None:
        if not failed:
            failed.append(user_email)
            raise RuntimeError("database unavailable while removing a grant")
        await delete(record_id, user_email, connector_id)

    ws.records.delete_permission_from_record = flaky


async def test_a_failed_removal_of_the_reporters_grant_on_a_kept_shared_drive_file_is_tried_again(ws: Workspace) -> None:
    ws.world.add_group("team@example.com", [CAROL])
    ws.world.add_drive("sd-1", "Team", {BOB: "writer", "team@example.com": "reader"})
    ws.world.add_item("d", "d.txt", parent="sd-1", perms=[{**reader(BOB), "role": "writer"}])
    await ws.sync()
    connector = await ws.connector_()
    ws.world.drives["sd-1"]["members"].pop(BOB)
    ws.world.files["d"].perms = []
    ws.world.unlistable_groups["team@example.com"] = 403
    connector._drive_member_emails, connector._group_members_cache = {}, {}
    bob = next(u for u in connector.synced_users if u.email == BOB)
    source = await connector._build_user_drive_data_source(bob)
    _grant_delete_fails_once(ws)

    # Raised, so the drive's checkpoint stays and the change is read again.
    with pytest.raises(RuntimeError, match="removing a grant"):
        await connector._apply_shared_drive_removal("d", bob, "sd-1", source)
    assert "d" in ws.records.records and BOB in {g[0] for g in ws.grants("d")}

    await connector._apply_shared_drive_removal("d", bob, "sd-1", source)
    assert "d" in ws.records.records
    assert BOB not in {g[0] for g in ws.grants("d")}


async def test_a_failed_removal_of_the_reporters_grant_on_an_undecided_my_drive_removal_holds_the_change(ws: Workspace) -> None:
    two_domains(ws, reach_all=False)
    ws.records.active_users = [*ws.records.active_users, User(id="u-zed", email=LABS, is_active=True)]
    ws.world.share("f", reader(LABS))
    await ws.sync()
    ws.world.cut_user_listing = {ADMIN, ALICE, BOB, XIA, YAN}
    ws.world.unshare("f", LABS)
    held = ws.user_checkpoint(LABS)
    _grant_delete_fails_once(ws)
    await ws.sync()
    assert ws.user_checkpoint(LABS) == held and (LABS, "USER", "READ") in ws.grants("f")

    ws.world.cut_user_listing = None
    await ws.sync()
    assert "f" in ws.records.records and (LABS, "USER", "READ") not in ws.grants("f")
    assert ws.user_checkpoint(LABS) != held


async def test_an_undecided_removal_holds_the_users_changes_only_up_to_the_limit_and_is_settled_later(ws: Workspace) -> None:
    from app.connectors.sources.google.drive.utils.folder_filter_utils import (
        MAX_UNRECOGNISED_403_RUNS,
    )

    _audience_file_in_an_unwalked_drive(ws, discoverable("anyone"))
    ws.world.add_drive("sd-9", "Bob's", {BOB: "organizer"})
    ws.world.add_item("s", "s.txt", parent="sd-9", perms=[])
    await ws.sync()
    held = ws.user_checkpoint(BOB)

    ws.world.unshare("g1", BOB)
    # Everyone else asked is refused (Drive off for them, say), for as long as it lasts.
    ws.http.fail("GET", "/drive/v3/files/g1", 403, "insufficientFilePermissions", when=lambda r: r.identity != BOB)
    ws.world.delete("s")  # a later change that only Bob's drive feed applies
    for _ in range(MAX_UNRECOGNISED_403_RUNS - 1):
        await ws.sync()
        assert ws.user_checkpoint(BOB) == held
        assert ("workspace-members", "GROUP", "READ") in ws.grants("g1"), "the record keeps its other grants"
    assert "s" in ws.records.records, "held: Bob's drives are not read yet"

    await ws.sync()
    assert ws.user_checkpoint(BOB) != held, "at the limit the checkpoint moves on"
    assert "s" not in ws.records.records, "so Bob's later changes apply"
    assert "g1" in ws.records.records and (BOB, "USER", "WRITE") not in ws.grants("g1")

    # Checked again on a later run: now a clean answer, nobody can open it.
    ws.http.clear_faults()
    ws.world.files["g1"].perms = [p for p in ws.world.files["g1"].perms if p.get("type") != "anyone"]
    await ws.sync()
    assert "g1" not in ws.records.records


async def test_an_undecided_shared_drive_removal_holds_the_drive_only_up_to_the_limit_and_is_settled_later(
    ws: Workspace,
) -> None:
    from app.connectors.sources.google.drive.utils.folder_filter_utils import (
        MAX_UNRECOGNISED_403_RUNS,
    )

    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "writer"})
    ws.world.add_item("d", "d.txt", parent="sd-1", perms=[])
    await ws.sync()

    def drive_token() -> str | None:
        uid = ws.world.users[BOB].user_id
        return (ws.sync_points.value(f"/{uid}_sd-1") or {}).get("pageToken")

    held = drive_token()
    ws.world.cut_user_listing = {ADMIN, ALICE}  # Alice, who was not asked, stays left out
    ws.world.delete("d")
    ws.world.add_item("e", "e.txt", parent="sd-1", perms=[])  # a later change in the drive
    for _ in range(MAX_UNRECOGNISED_403_RUNS - 1):
        await ws.sync()
        assert drive_token() == held and "d" in ws.records.records

    await ws.sync()
    assert drive_token() != held, "at the limit the drive's checkpoint moves on"
    assert "d" in ws.records.records and "e" in ws.records.records

    ws.world.cut_user_listing = None
    await ws.sync()
    assert "d" not in ws.records.records, "checked again with Alice listed: nobody can open it"


async def test_a_shared_drive_item_google_keeps_failing_holds_the_drive_only_up_to_the_limit(ws: Workspace) -> None:
    from app.connectors.sources.google.drive.utils.folder_filter_utils import (
        MAX_UNRECOGNISED_403_RUNS,
    )

    ws.world.add_drive("sd-1", "Team", {ALICE: "organizer", BOB: "writer"})
    for name in ("bad", "behind", "later"):
        ws.world.add_item(name, f"{name}.txt", parent="sd-1", perms=[])
    await ws.sync()

    def drive_token() -> str | None:
        uid = ws.world.users[BOB].user_id
        return (ws.sync_points.value(f"/{uid}_sd-1") or {}).get("pageToken")

    held = drive_token()
    ws.http.fail("GET", "/drive/v3/files/bad", 500, "backendError")
    ws.world.delete("bad")
    ws.world.delete("behind")
    await ws.sync()
    assert "behind" not in ws.records.records, "a removal behind it in the feed applies on the same run"
    for _ in range(MAX_UNRECOGNISED_403_RUNS - 2):
        await ws.sync()
        assert drive_token() == held and "bad" in ws.records.records

    await ws.sync()
    assert drive_token() != held, "at the limit the drive's checkpoint moves on"
    ws.world.delete("later")
    await ws.sync()
    assert "later" not in ws.records.records and "bad" in ws.records.records

    ws.http.clear_faults()
    await ws.sync()
    assert "bad" not in ws.records.records, "checked again on a later run, once Google answers"


async def _park_an_undecided_removal_of_g1(ws: Workspace) -> None:
    """g1, whose audience nobody asked can answer for, is kept past the limit and listed to be checked again."""
    from app.connectors.sources.google.drive.utils.folder_filter_utils import (
        MAX_UNRECOGNISED_403_RUNS,
    )

    _audience_file_in_an_unwalked_drive(ws, discoverable("anyone"))
    await ws.sync()
    ws.world.unshare("g1", BOB)
    ws.http.fail("GET", "/drive/v3/files/g1", 403, "insufficientFilePermissions", when=lambda r: r.identity != BOB)
    for _ in range(MAX_UNRECOGNISED_403_RUNS):
        await ws.sync()
    assert "g1" in ws.records.records


async def test_a_parked_removal_is_settled_after_a_returning_users_drive_is_read_again_in_full(ws: Workspace) -> None:
    await _park_an_undecided_removal_of_g1(ws)
    connector = await ws.connector_()
    connector._returning_emails = {BOB}
    await connector._restore_returning_users()  # deletes Bob's checkpoints: his next read is a full listing

    ws.http.clear_faults()
    ws.world.files["g1"].perms = [p for p in ws.world.files["g1"].perms if p.get("type") != "anyone"]
    await ws.sync()
    assert "g1" not in ws.records.records, "checked again at the start of the run, though it lists in full"


@pytest.mark.parametrize("reset", ["drive read again", "too many failed items"])
async def test_a_parked_shared_drive_removal_is_settled_after_the_drive_checkpoint_is_deleted(
    ws: Workspace, reset: str
) -> None:
    from app.connectors.core.base.sync_point.sync_point import (
        generate_record_sync_point_key,
    )
    from app.connectors.sources.google.drive.team.connector import MAX_FAILED_ITEMS
    from app.connectors.sources.google.drive.utils.folder_filter_utils import (
        MAX_UNRECOGNISED_403_RUNS,
    )
    from app.models.entities import RecordType

    ws.world.add_user(CAROL)  # in the account, not a user of this deployment
    ws.world.add_drive("sd-1", "Team", {BOB: "writer", CAROL: "reader"})
    ws.world.add_item("d", "d.txt", parent="sd-1", perms=[])
    await ws.sync()
    ws.world.cut_user_listing = {CAROL}  # Carol, who may still open it, is not asked
    ws.world.delete("d")
    for _ in range(MAX_UNRECOGNISED_403_RUNS):
        await ws.sync()
    assert "d" in ws.records.records

    connector = await ws.connector_()
    if reset == "drive read again":
        await connector._read_drive_again("sd-1", reseed=False)
    else:
        bob = next(u for u in connector.synced_users if u.email == BOB)
        key = generate_record_sync_point_key(RecordType.DRIVE.value, "drives", f"{bob.source_user_id}_sd-1")
        assert not await connector._keep_failed_items(key, {str(i) for i in range(MAX_FAILED_ITEMS + 1)})

    ws.world.cut_user_listing = None
    await ws.sync()
    assert "d" not in ws.records.records, "checked again with Carol listed: nobody can open it"


async def _park_undecided_removals(ws: Workspace, *file_ids: str) -> None:
    """Files shared with Bob and "anyone" in a drive no synced user is in, so no listing finds them: Bob loses them
    and nobody else asked can answer (a refusal), so each is kept past the limit and listed, in this order."""
    from app.connectors.sources.google.drive.utils.folder_filter_utils import (
        MAX_UNRECOGNISED_403_RUNS,
    )

    for name in ("a", "b", "c", "d", "e"):  # a listing that finds most records, so a full sync's cleanup runs
        ws.world.add_item(name, f"{name}.txt", parent="root-alice", owner=ALICE)
    _audience_file_in_an_unwalked_drive(ws, discoverable("anyone"))
    for file_id in file_ids:
        if file_id != "g1":
            ws.world.add_item(
                file_id, f"{file_id}.txt", parent="sd-3",
                perms=[{"type": "user", "role": "writer", "emailAddress": BOB}, discoverable("anyone")],
            )
            ws.world.files[file_id].perm_access = "all"
    await ws.sync()
    for file_id in file_ids:
        ws.world.unshare(file_id, BOB)
        # Everyone asked is refused (Drive off for them, say), Bob too, so the "anyone" share answers for nobody.
        ws.http.fail("GET", f"/drive/v3/files/{file_id}", 403, "insufficientFilePermissions")
        for _ in range(MAX_UNRECOGNISED_403_RUNS):
            await ws.sync()
    assert set(file_ids) <= set(ws.records.records)


def _undecided_parts(ws: Workspace) -> list[list[str]]:
    """Bob's My Drive undecided list, part by part (`UNDECIDED_PARTS`, `UNDECIDED_REMOVALS`)."""
    key = f"undecided_removals_{ws.world.users[BOB].user_id}"
    first = ws.sync_points.value(key) or {}
    parts = [first] + [ws.sync_points.value(f"{key}_part{n}") or {} for n in range(1, first.get("parts") or 1)]
    return [[e.partition(":")[0] for e in part.get("entries") or []] for part in parts]


def _read_everything_in_full_next_run(ws: Workspace) -> None:
    from app.connectors.sources.google.drive.team.connector import (
        DISCOVERABLE_SHARES_SYNC_POINT_KEY,
    )

    for key in [k for k in ws.sync_points.sync_points if k.endswith(DISCOVERABLE_SHARES_SYNC_POINT_KEY)]:
        del ws.sync_points.sync_points[key]


def _drop_the_audience_shares(ws: Workspace, *file_ids: str) -> None:
    ws.http.clear_faults()
    for file_id in file_ids:
        ws.world.files[file_id].perms = [p for p in ws.world.files[file_id].perms if p.get("type") != "anyone"]


async def test_an_undecided_list_past_the_cap_keeps_every_file_in_parts_and_settles_a_part_per_run(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.connectors.sources.google.drive.team.connector as drive_connector

    monkeypatch.setattr(drive_connector, "MAX_UNDECIDED_REMOVALS", 1)
    await _park_undecided_removals(ws, "g2", "g1")
    assert _undecided_parts(ws) == [["g2"], ["g1"]], "nothing is dropped past the cap"

    _drop_the_audience_shares(ws, "g1", "g2")
    await ws.sync()
    assert ("g1" in ws.records.records) != ("g2" in ws.records.records), "one part is checked again per run"
    await ws.sync()
    assert "g1" not in ws.records.records and "g2" not in ws.records.records
    assert _undecided_parts(ws) == [[], []]


async def test_an_undecided_audience_file_in_no_listing_is_never_swept_by_a_full_sync(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.connectors.sources.google.drive.team.connector as drive_connector

    monkeypatch.setattr(drive_connector, "MAX_UNDECIDED_REMOVALS", 1)
    await _park_undecided_removals(ws, "g2", "g1")
    _read_everything_in_full_next_run(ws)
    for _ in range(3):
        await ws.sync()
        assert {"g1", "g2"} <= set(ws.records.records), "its audience may still open it: kept while undecided"
        assert ("workspace-members", "GROUP", "READ") in ws.grants("g1")
    assert _undecided_parts(ws) == [["g2"], ["g1"]]
    assert ws.records.deleted == []


async def test_a_full_sync_whose_cleanup_removes_nothing_keeps_the_undecided_files_listed(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.connectors.sources.google.drive.team.connector as drive_connector

    monkeypatch.setattr(drive_connector, "MAX_UNDECIDED_REMOVALS", 1)
    await _park_undecided_removals(ws, "g2", "g1")
    _read_everything_in_full_next_run(ws)
    ws.records.fail_record_listing = True  # the cleanup returns 0 without removing anything
    await ws.sync()
    ws.records.fail_record_listing = False
    assert _undecided_parts(ws) == [["g2"], ["g1"]]

    _drop_the_audience_shares(ws, "g1", "g2")
    await ws.sync()
    await ws.sync()
    assert "g1" not in ws.records.records and "g2" not in ws.records.records, "settled by their recheck"


async def test_a_normal_full_syncs_cleanup_spares_a_file_on_an_undecided_list(ws: Workspace) -> None:
    await _park_undecided_removals(ws, "g1")
    _read_everything_in_full_next_run(ws)
    await ws.sync()
    assert "g1" in ws.records.records and _undecided_parts(ws) == [["g1"]]
    assert "a" in ws.records.records

    _drop_the_audience_shares(ws, "g1")
    await ws.sync()
    assert "g1" not in ws.records.records, "a clean answer settles it"


@pytest.mark.parametrize("bob", ["leaves the drive", "is no longer synced", "leaves the directory"])
async def test_a_parked_shared_drive_removal_is_settled_after_every_synced_member_leaves_the_drive(
    ws: Workspace, bob: str
) -> None:
    from app.connectors.sources.google.drive.utils.folder_filter_utils import (
        MAX_UNRECOGNISED_403_RUNS,
    )

    ws.world.add_user(CAROL)  # in the account, not a user of this deployment
    ws.world.add_drive("sd-1", "Team", {BOB: "writer", CAROL: "reader"})
    ws.world.add_item("d", "d.txt", parent="sd-1", perms=[])
    await ws.sync()
    ws.world.cut_user_listing = {CAROL}  # Carol, who may still open it, is not asked
    ws.world.delete("d")
    for _ in range(MAX_UNRECOGNISED_403_RUNS):
        await ws.sync()
    assert "d" in ws.records.records

    # No synced user walks the drive any more. One no longer synced cannot be asked, and is not.
    if bob == "leaves the drive":
        del ws.world.drives["sd-1"]["members"][BOB]
    elif bob == "leaves the directory":
        ws.world.users.pop(BOB)
        ws.records.active_users = [u for u in ws.records.active_users if u.email != BOB]
    else:
        ws.records.active_users = [u for u in ws.records.active_users if u.email != BOB]
        ws.http.fail("GET", "/drive/v3/files/d", 401, "authError", when=lambda r: r.identity == BOB)
    await ws.sync()
    assert "d" in ws.records.records, "still undecided: Carol is not asked"

    ws.world.cut_user_listing = None
    await ws.sync()
    assert "d" not in ws.records.records, "checked again without Bob's drive run: nobody can open it"


async def test_an_unreadable_undecided_index_makes_the_run_incomplete_and_removes_nothing(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.connectors.sources.google.drive.team.connector import (
        UNDECIDED_REMOVAL_KEYS_SYNC_POINT_KEY,
    )

    await _park_undecided_removals(ws, "g1")
    _read_everything_in_full_next_run(ws)
    ws.world.delete("e")  # a stale record a complete full sync would remove
    real_get = ws.sync_points.get_sync_point

    async def get_sync_point(key: str, raise_on_error: bool = False) -> dict | None:
        if key.endswith(UNDECIDED_REMOVAL_KEYS_SYNC_POINT_KEY):
            raise RuntimeError("store unavailable")
        return await real_get(key, raise_on_error)

    monkeypatch.setattr(ws.sync_points, "get_sync_point", get_sync_point)
    await ws.sync()
    assert ws.incomplete
    assert {"g1", "e"} <= set(ws.records.records) and ws.records.deleted == []


async def test_a_parked_removal_of_a_user_no_longer_synced_is_still_settled(ws: Workspace) -> None:
    await _park_undecided_removals(ws, "g1")
    ws.records.active_users = [u for u in ws.records.active_users if u.email != BOB]  # Bob's runs stop
    await ws.sync()
    assert "g1" in ws.records.records, "still undecided"

    _drop_the_audience_shares(ws, "g1")
    await ws.sync()
    assert "g1" not in ws.records.records, "checked again without Bob's run: nobody can open it"


async def test_a_parked_removal_of_a_user_who_left_the_directory_is_settled_by_everyone_else(ws: Workspace) -> None:
    await _park_undecided_removals(ws, "g1")
    ws.world.users.pop(BOB)  # Bob's account is deleted: nobody can ask as him, or by his id
    ws.records.active_users = [u for u in ws.records.active_users if u.email != BOB]
    _read_everything_in_full_next_run(ws)
    for _ in range(2):
        await ws.sync()
        assert "g1" in ws.records.records, "still undecided: spared by the full sync's cleanup"
        assert ("workspace-members", "GROUP", "READ") in ws.grants("g1")
    assert not any(email == BOB for email, _, _ in ws.grants("g1")), "Bob keeps no grant"

    _drop_the_audience_shares(ws, "g1")
    await ws.sync()
    assert "g1" not in ws.records.records, "settled by the people who may still open it: none can"


def _audience_file_bob_loses(ws: Workspace) -> None:
    """g1, shared with Bob and "anyone" in a drive no synced user is in, so no listing finds it, beside files a
    listing finds, so a full sync's cleanup runs."""
    for name in ("a", "b", "c", "d", "e"):
        ws.world.add_item(name, f"{name}.txt", parent="root-alice", owner=ALICE)
    _audience_file_in_an_unwalked_drive(ws, discoverable("anyone"))


async def test_a_parked_audience_file_its_user_opens_again_survives_a_full_sync(ws: Workspace) -> None:
    from app.connectors.sources.google.drive.utils.folder_filter_utils import (
        MAX_UNRECOGNISED_403_RUNS,
    )

    _audience_file_bob_loses(ws)
    await ws.sync()
    ws.world.unshare("g1", BOB)
    ws.http.fail("GET", "/drive/v3/files/g1", 403, "insufficientFilePermissions", when=lambda r: r.identity != BOB)
    for _ in range(MAX_UNRECOGNISED_403_RUNS):
        await ws.sync()
    assert _undecided_parts(ws) == [["g1"]]
    await ws.sync()  # Bob opens it again through the "anyone" share: the entry leaves the list
    assert _undecided_parts(ws) == [[]]

    ws.http.clear_faults()
    _read_everything_in_full_next_run(ws)
    await ws.sync()
    assert "g1" in ws.records.records, "its audience still opens it"
    assert ("workspace-members", "GROUP", "READ") in ws.grants("g1")


async def test_an_audience_file_kept_without_being_parked_survives_a_full_sync(ws: Workspace) -> None:
    _audience_file_bob_loses(ws)
    await ws.sync()
    ws.world.unshare("g1", BOB)
    await ws.sync()
    assert "g1" in ws.records.records and _undecided_parts(ws) == [[]], "kept at once: its audience opens it"

    _read_everything_in_full_next_run(ws)
    await ws.sync()
    assert "g1" in ws.records.records
    assert ("workspace-members", "GROUP", "READ") in ws.grants("g1")


async def test_an_audience_file_whose_share_is_gone_is_still_removed(ws: Workspace) -> None:
    _audience_file_bob_loses(ws)
    await ws.sync()
    ws.world.unshare("g1", BOB)
    ws.world.files["g1"].perms = [p for p in ws.world.files["g1"].perms if p.get("type") != "anyone"]
    await ws.sync()
    assert "g1" not in ws.records.records, "every person of its audience asked: not found"


async def test_a_full_sync_removes_an_unseen_audience_file_its_audience_can_no_longer_open(ws: Workspace) -> None:
    _audience_file_bob_loses(ws)
    await ws.sync()
    ws.world.unshare("g1", BOB)
    await ws.sync()
    assert "g1" in ws.records.records, "kept: its audience opens it"

    # The share goes without a change anyone's feed reports, and no listing finds the file.
    ws.world.files["g1"].perms = [p for p in ws.world.files["g1"].perms if p.get("type") != "anyone"]
    _read_everything_in_full_next_run(ws)
    await ws.sync()
    assert "g1" not in ws.records.records, "the people of its audience asked: not found"


def _undecided_file_ids(ws: Workspace) -> set[str]:
    """Every file on any undecided list, whoever's."""
    return {
        entry.partition(":")[0]
        for key, value in ws.sync_points.sync_points.items() if "/undecided_removals_" in key
        for entry in value.get("entries") or []
    }


async def _runner_full_sync(ws: Workspace, *, delete_sync_points: bool) -> set[str]:
    """A full sync the runner starts: it may delete every sync point first, and once the run ends unlinks the
    records it neither wrote nor noted kept. Returns those it unlinked."""
    if delete_sync_points:
        ws.sync_points.prepare_full_sync()
    else:
        _read_everything_in_full_next_run(ws)
    ws.records.begin_full_sync_run(CONNECTOR_ID)
    await ws.sync()
    assert not ws.incomplete
    return ws.records.unlink_missed_by_full_sync()


async def test_a_runner_full_sync_keeps_an_audience_file_no_listing_shows_linked(ws: Workspace) -> None:
    _audience_file_bob_loses(ws)
    await ws.sync()
    ws.world.unshare("g1", BOB)
    await ws.sync()
    assert "g1" in ws.records.records, "kept: its audience opens it"

    unlinked = await _runner_full_sync(ws, delete_sync_points=True)
    assert ws.records.records["g1"].id not in unlinked
    assert ("workspace-members", "GROUP", "READ") in ws.grants("g1")


@pytest.mark.parametrize("case", ["asked", "no_limit", "unlicensed", "nobody_answers", "in_a_members_drive"])
async def test_a_limited_connector_asks_who_opens_an_audience_file_no_listing_shows(ws: Workspace, case: str) -> None:
    """Nothing will read its sharing again, so without this the access limit could never lift."""
    _audience_file_bob_loses(ws)
    # Everyone the audience holds is synced, so everyone can be asked.
    ws.records.active_users = [*ws.records.active_users, User(id="u-admin", email=ADMIN, is_active=True)]
    await ws.sync()
    ws.world.unshare("g1", BOB)
    await ws.sync()
    ws.records.access_limit = None if case == "no_limit" else "CREATOR"
    if case == "unlicensed":
        ws.records.skips_permission_writes = AsyncMock(return_value=True)
    if case == "nobody_answers":
        ws.http.fail("GET", "/drive/v3/files/g1", 500, "backendError")
    connector = await ws.connector_()
    if case == "in_a_members_drive":
        ws.records.records["g1"].external_record_group_id = "sd"
        connector._synced_drive_ids, connector._drive_has_member_cache = {"sd"}, {"sd": True}
    connector.synced_users = connector.synced_users or ws.connector.synced_users
    ws.records.begin_full_sync_run(CONNECTOR_ID)

    await connector._keep_records_no_listing_may_show()

    kept = ws.records.records["g1"].id
    assert kept in ws.records.full_sync_seen, "linked whatever the answer"
    assert ws.records.settled_records == ({kept} if case == "asked" else set())
    assert ("workspace-members", "GROUP", "READ") in ws.grants("g1"), "its audience opens it"


async def _limited_full_sync_drops_the_audience(ws: Workspace) -> None:
    """The admin is in the directory and not synced, so the audience's grant gives way to the people who open g1."""
    ws.records.access_limit = "CREATOR"
    kept = ws.records.records["g1"].id
    unlinked = await _runner_full_sync(ws, delete_sync_points=True)
    assert "g1" in ws.records.records and kept not in unlinked, "people can still open it"
    assert kept in ws.records.settled_records
    assert ALICE in ws.records.perm_emails("g1") and "GROUP" not in {g[1] for g in ws.grants("g1")}


async def _audience_file_settled(ws: Workspace) -> None:
    _audience_file_bob_loses(ws)
    await ws.sync()
    ws.world.unshare("g1", BOB)
    await ws.sync()
    await _limited_full_sync_drops_the_audience(ws)


@pytest.mark.parametrize("limited", [True, False])
async def test_a_file_settled_by_asking_outlives_the_next_full_syncs(ws: Workspace, limited: bool) -> None:
    """No listing names it and no audience group is left on it: only the people granted it tell that it exists."""
    await _audience_file_settled(ws)
    ws.records.access_limit = "CREATOR" if limited else None
    for _ in range(2):
        unlinked = await _runner_full_sync(ws, delete_sync_points=True)
        assert "g1" in ws.records.records and ws.records.records["g1"].id not in unlinked
        assert ALICE in ws.records.perm_emails("g1")


async def test_an_ordinary_full_sync_keeps_a_file_settled_by_asking(ws: Workspace) -> None:
    await _audience_file_settled(ws)
    _read_everything_in_full_next_run(ws)
    await ws.sync()
    assert "g1" in ws.records.records


@pytest.mark.parametrize("limited", [True, False])
@pytest.mark.parametrize("gone", ["deleted", "unshared", "trashed"])
async def test_a_file_settled_by_asking_goes_when_nobody_can_open_it(ws: Workspace, gone: str, limited: bool) -> None:
    await _audience_file_settled(ws)
    if gone == "deleted":
        ws.world.delete("g1")
    elif gone == "trashed":
        ws.world.trash("g1")
    else:
        ws.world.files["g1"].perms = []
    ws.records.access_limit = "CREATOR" if limited else None
    await _runner_full_sync(ws, delete_sync_points=True)
    assert "g1" not in ws.records.records


@pytest.mark.parametrize(("status", "reason"), [(500, "backendError"), (403, "driveServiceDisabled")])
async def test_a_settled_file_nobody_answers_for_is_kept_and_holds_the_limit(ws: Workspace, status: int, reason: str) -> None:
    await _audience_file_settled(ws)
    before = ws.grants("g1")
    ws.records.settled_records.clear()
    ws.http.fail("GET", "/drive/v3/files/g1", status, reason)

    unlinked = await _runner_full_sync(ws, delete_sync_points=True)

    assert "g1" in ws.records.records and ws.records.records["g1"].id not in unlinked
    assert ws.grants("g1") == before
    assert ws.records.records["g1"].id not in ws.records.settled_records, "so its stored grants hold the access limit"


@pytest.mark.parametrize("limited", [True, False])
@pytest.mark.parametrize("other", ["opens", "refused", "rate_limited"])
async def test_one_holders_not_found_speaks_for_that_holder_alone(ws: Workspace, other: str, limited: bool) -> None:
    await _audience_file_settled(ws)
    before = ws.grants("g1")
    assert {ALICE, BOB} <= ws.records.perm_emails("g1")
    ws.http.fail("GET", "/drive/v3/files/g1", 404, "notFound", when=lambda r: r.identity == BOB)
    if other != "opens":
        reason = {"refused": "insufficientFilePermissions", "rate_limited": "userRateLimitExceeded"}[other]
        ws.http.fail("GET", "/drive/v3/files/g1", 403, reason, when=lambda r: r.identity != BOB)
    ws.records.access_limit = "CREATOR" if limited else None
    ws.records.settled_records.clear()

    unlinked = await _runner_full_sync(ws, delete_sync_points=True)

    record = ws.records.records["g1"]
    assert record.id not in unlinked
    assert ws.grants("g1") == {g for g in before if g[0] != BOB}, "whatever Drive says of anyone else"
    assert (record.id in ws.records.settled_records) is (limited and other == "opens")


async def test_a_holder_who_cannot_open_a_file_loses_it_while_a_groups_people_are_unknown(ws: Workspace) -> None:
    _file_shared_with_sales(ws, [TEN[0]])
    record = await _stored_with_only(ws, BOB)
    ws.connector._synced_group_members = AsyncMock(return_value=None)
    ws.connector._group_people = {SALES: None}
    ws.http.fail("GET", "/drive/v3/files/g1", 404, "notFound")

    assert await ws.connector._still_open_by_asking(record) is None, "the file stays, not confirmed"

    assert ws.grants("g1") == {(SALES, "GROUP", "READ")}


async def test_a_settled_file_is_kept_unasked_without_a_licence_and_settled_with_one(ws: Workspace) -> None:
    await _audience_file_settled(ws)
    before, record = ws.grants("g1"), ws.records.records["g1"]
    ws.http.fail("GET", "/drive/v3/files/g1", 404, "notFound", when=lambda r: r.identity == BOB)
    licensed = ws.records.skips_permission_writes
    ws.records.skips_permission_writes = AsyncMock(return_value=True)
    ws.records.settled_records.clear()
    ws.http.requests.clear()
    for _ in range(2):
        unlinked = await _runner_full_sync(ws, delete_sync_points=True)
        assert "g1" in ws.records.records and record.id not in unlinked
        assert ws.grants("g1") == before and record.id not in ws.records.settled_records
    assert not [r for r in ws.http.requests if r.path == "/drive/v3/files/g1"]

    ws.records.skips_permission_writes = licensed
    await _runner_full_sync(ws, delete_sync_points=True)
    assert ws.grants("g1") == {g for g in before if g[0] != BOB} and record.id in ws.records.settled_records


@pytest.mark.parametrize("listed", [True, False])
async def test_only_an_owners_listing_read_to_its_end_answers_for_their_file(ws: Workspace, listed: bool) -> None:
    _audience_file_bob_loses(ws)
    ws.world.add_item("mine", "mine.txt", parent="root-alice", owner=ALICE, perms=[reader(BOB)])
    await ws.sync()
    assert ALICE in ws.connector._listed_to_end
    ws.connector._listed_to_end = {ALICE} if listed else {BOB}
    assert await ws.connector._only_asking_shows(ws.records.records["mine"]) is not listed


@pytest.mark.parametrize(("status", "reason"), [(429, "rateLimitExceeded"), (403, "userRateLimitExceeded")])
async def test_a_rate_limit_ends_the_asking_for_the_run(ws: Workspace, status: int, reason: str) -> None:
    """The files left are neither asked about nor removed, the sync goes on, and a later full sync asks about them."""
    _audience_file_bob_loses(ws)
    many = [f"g{i}" for i in range(2, 30)]
    for name in many:
        ws.world.add_item(name, f"{name}.txt", parent="sd-3", perms=[{"type": "user", "role": "writer", "emailAddress": BOB}, discoverable("anyone")])
        ws.world.files[name].perm_access = "all"
    await ws.sync()
    for name in ("g1", *many):
        ws.world.unshare(name, BOB)
    await ws.sync()
    await _limited_full_sync_drops_the_audience(ws)
    before = {name: ws.grants(name) for name in ("g1", *many)}
    ws.records.settled_records.clear()
    asked = r"/drive/v3/files/g\d+"
    ws.http.fail("GET", asked, status, reason)
    ws.http.requests.clear()

    unlinked = await _runner_full_sync(ws, delete_sync_points=True)

    assert not unlinked & {ws.records.records[name].id for name in before}
    assert {name: ws.grants(name) for name in before} == before
    assert not {ws.records.records[name].id for name in before} & ws.records.settled_records
    assert len({r.path for r in ws.http.requests if re.fullmatch(asked, r.path)}) == 1, "no other file is asked about"

    ws.http.clear_faults()
    ws.world.delete("g2")
    await _runner_full_sync(ws, delete_sync_points=True)
    assert "g2" not in ws.records.records and set(before) - {"g2"} <= set(ws.records.records)
    assert ws.records.records["g3"].id in ws.records.settled_records


@pytest.mark.parametrize("page_size", [3, 500])
async def test_each_full_sync_starts_asking_at_another_file(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch, page_size: int
) -> None:
    """With three files answered before the rate limit, all eight are asked over a few syncs, not the same three."""
    from app.connectors.sources.google.drive.team import connector as connector_module

    monkeypatch.setattr(connector_module.drive_full_sync_reconciler, "RECONCILE_PAGE_SIZE", page_size)
    _audience_file_bob_loses(ws)
    files = [f"g{i}" for i in range(1, 9)]
    for name in files[1:]:
        ws.world.add_item(name, f"{name}.txt", parent="sd-3", perms=[{"type": "user", "role": "writer", "emailAddress": BOB}, discoverable("anyone")])
        ws.world.files[name].perm_access = "all"
    await ws.sync()
    for name in files:
        ws.world.unshare(name, BOB)
    await ws.sync()
    await _limited_full_sync_drops_the_audience(ws)
    ids = {ws.records.records[name].id for name in files}
    ws.records.settled_records.clear()

    answered: set[str] = set()

    def past_the_quota(request: Any) -> bool:  # noqa: ANN401
        if len(answered) < 3:
            answered.add(request.path)
        return request.path not in answered

    ws.http.fail("GET", r"/drive/v3/files/g\d+", 429, "rateLimitExceeded", when=past_the_quota)
    for start in (sorted(ids)[1], sorted(ids)[4], sorted(ids)[7]):
        monkeypatch.setattr(connector_module, "_random_record_id", lambda start=start: start, raising=False)
        answered.clear()
        unlinked = await _runner_full_sync(ws, delete_sync_points=True)
        assert len(answered) == 3 and not unlinked & ids
    assert ids <= ws.records.settled_records


@pytest.mark.parametrize("start", ["", "0", "r3", "r4", "zzzz"])
@pytest.mark.parametrize("page_size", [1, 2, 7, 8])
async def test_every_stored_record_is_paged_once_wherever_a_run_starts(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch, start: str, page_size: int
) -> None:
    from app.connectors.sources.google.drive.team import connector as connector_module

    monkeypatch.setattr(connector_module.drive_full_sync_reconciler, "RECONCILE_PAGE_SIZE", page_size)
    monkeypatch.setattr(connector_module, "_random_record_id", lambda: start)
    stored = [SimpleNamespace(id=f"r{i}") for i in range(7)]

    async def page(*_: object, limit: int, after_key: str | None, **__: object) -> list[Any]:
        return [r for r in stored if not after_key or r.id > after_key][:limit]

    connector = await ws.connector_()
    connector.data_entities_processor.get_records_by_status = page
    seen = [r.id async for p in connector._stored_pages_from_anywhere() for r in p]
    assert sorted(seen) == [r.id for r in stored]


async def test_a_run_whose_listing_stopped_removes_and_unlinks_nothing(ws: Workspace) -> None:
    await _audience_file_settled(ws)
    before = ws.grants("g1")
    ws.http.fail("GET", "/drive/v3/files", 500, "backendError", when=lambda r: r.identity == ALICE)
    assert await _runner_full_sync_with_failures(ws) == set()
    assert ws.incomplete and "a" in ws.records.records
    assert "g1" in ws.records.records and ws.grants("g1") == before


async def test_an_audience_file_everyone_is_refused_keeps_its_grants_and_holds_the_limit(ws: Workspace) -> None:
    """A refusal is no "gone": without grants the cleanup would take the file for deleted."""
    _audience_file_bob_loses(ws)
    await ws.sync()
    ws.world.unshare("g1", BOB)
    await ws.sync()
    ws.records.access_limit = "CREATOR"
    ws.http.fail("GET", "/drive/v3/files/g1", 403, "driveServiceDisabled")

    unlinked = await _runner_full_sync(ws, delete_sync_points=True)

    assert "g1" in ws.records.records and ws.records.records["g1"].id not in unlinked
    assert ("workspace-members", "GROUP", "READ") in ws.grants("g1")
    assert ws.records.records["g1"].id not in ws.records.settled_records


async def test_an_unseen_file_in_a_synced_owners_drive_is_removed_without_asking(ws: Workspace) -> None:
    """Its owner's listing is the answer, so a cleanup costs no call per file."""
    _audience_file_bob_loses(ws)
    ws.world.add_item("mine", "mine.txt", parent="root-alice", owner=ALICE, perms=[reader(BOB)])
    await ws.sync()
    ws.world.delete("mine")
    ws.http.requests.clear()
    await _runner_full_sync(ws, delete_sync_points=True)
    assert "mine" not in ws.records.records
    assert not [r for r in ws.http.requests if r.path == "/drive/v3/files/mine"]


async def test_a_file_settled_while_someone_listed_it_outlives_their_access(ws: Workspace) -> None:
    """A suspended owner's file Bob lists and cannot read the sharing of: the audience's grant gives way to those who
    open it, and once Bob loses it no listing names it."""
    owner = "olga@example.com"
    ws.world.add_user(owner)
    ws.records.active_users = [*ws.records.active_users, User(id="u-olga", email=owner, is_active=True)]
    for name in ("a", "b", "c", "d", "e"):
        ws.world.add_item(name, f"{name}.txt", parent="root-alice", owner=ALICE)
    ws.world.add_item("g1", "brief.txt", parent=f"root-{owner.split('@')[0]}", owner=owner, perms=[reader(BOB), discoverable("anyone")])
    ws.world.files["g1"].perm_access = "sharers"
    await ws.sync()
    assert ("workspace-members", "GROUP", "READ") in ws.grants("g1")
    ws.world.users[owner].suspended = True
    ws.records.active_users = [u for u in ws.records.active_users if u.email != owner]
    await _limited_full_sync_drops_the_audience(ws)

    ws.world.unshare("g1", BOB)
    for _ in range(2):
        unlinked = await _runner_full_sync(ws, delete_sync_points=True)
        assert "g1" in ws.records.records and ws.records.records["g1"].id not in unlinked
        assert ALICE in ws.records.perm_emails("g1")


def _file_shared_with_sales(ws: Workspace, people: list[str], *more: dict[str, Any], outside: tuple[str, ...] = ()) -> None:
    """A file in a shared drive no synced user is in, shared with Bob and a group of ``people`` and ``outside``, who are
    not in the directory."""
    for email in people:
        ws.world.add_user(email)
    ws.records.active_users = [*ws.records.active_users, *(User(id=f"u-{e}", email=e, is_active=True) for e in (*people, *outside))]
    ws.world.add_group(SALES, [*people, *outside])
    ws.world.add_drive("sd-3", "Contractors", {"ghost@example.com": "organizer"})
    ws.world.add_item("g1", "brief.txt", parent="sd-3", perms=[
        {"type": "user", "role": "writer", "emailAddress": BOB},
        {"type": "group", "role": "reader", "emailAddress": SALES}, *more,
    ])
    ws.world.files["g1"].perm_access = "all"


async def _stored_with_only(ws: Workspace, *people: str) -> Any:  # noqa: ANN401
    """Sync, then leave ``people`` the only ones with a grant of their own (listing the item gives each reader one)."""
    await ws.sync()
    record = ws.records.records["g1"]
    for email in ws.records.perm_emails("g1") - set(people):
        await ws.records.delete_permission_from_record(record.id, email)
    assert (SALES, "GROUP", "READ") in ws.grants("g1")
    return record


SALES = "sales@example.com"
TEN = [f"m{i}@example.com" for i in range(10)]


async def test_a_group_replaced_by_shares_to_most_of_its_people_loses_its_grant(ws: Workspace) -> None:
    """Nine of ten open the item, so a few of them asked would not have shown that the group no longer grants it."""
    _file_shared_with_sales(ws, TEN)
    record = await _stored_with_only(ws, BOB)
    ws.world.files["g1"].perms = [
        {"type": "user", "role": "writer", "emailAddress": BOB}, *(reader(e) for e in TEN[:9]),
    ]

    await ws.connector._settle_stored_grants(record)

    assert ws.grants("g1") == {(BOB, "USER", "WRITE"), *((e, "USER", "READ") for e in TEN[:9])}


async def test_a_group_everyone_in_opens_the_item_keeps_its_grant(ws: Workspace) -> None:
    others = "others@example.com"
    ws.world.add_group(others, TEN[2:])
    _file_shared_with_sales(ws, TEN, {"type": "group", "role": "reader", "emailAddress": others})
    record = await _stored_with_only(ws, BOB, TEN[0])

    await ws.connector._settle_stored_grants(record)

    assert ws.grants("g1") == {
        (BOB, "USER", "WRITE"), (TEN[0], "USER", "READ"), (SALES, "GROUP", "READ"), (others, "GROUP", "READ"),
    }, "nobody needs a grant of their own beside the group's"


@pytest.mark.parametrize("why", ["not_in_the_directory", "refused", "drive_is_off", "cannot_be_signed_in_as", "group_not_listed"])
async def test_a_group_with_a_person_who_cannot_be_asked_loses_its_grant(ws: Workspace, why: str) -> None:
    """The people of the group who open the item keep it, each by a grant of their own; the one not asked does not."""
    asked, other = TEN[0], TEN[1]
    outside = why == "not_in_the_directory"
    _file_shared_with_sales(ws, [asked] if outside else [asked, other], outside=(other,) if outside else ())
    record = await _stored_with_only(ws, BOB)
    if reason := {"refused": "insufficientFilePermissions", "drive_is_off": "driveServiceDisabled"}.get(why):
        ws.http.fail("GET", "/drive/v3/files/g1", 403, reason, when=lambda r: r.identity == other)
    if why == "cannot_be_signed_in_as":
        real = ws.connector._build_user_drive_data_source

        async def build(user: Any) -> Any:  # noqa: ANN401
            if user.email == other:
                raise RefreshError("invalid_grant: Invalid email or User ID", {
                    "error": "invalid_grant", "error_description": "Invalid email or User ID"})
            return await real(user)

        ws.connector._holder_sources = {}
        ws.connector._build_user_drive_data_source = build
    if why == "group_not_listed":
        ws.connector._synced_group_members = AsyncMock(return_value=None)
        ws.connector._group_people = {SALES: None}

    await ws.connector._settle_stored_grants(record)

    kept = {(BOB, "USER", "WRITE")}
    assert ws.grants("g1") == (kept if why == "group_not_listed" else kept | {(asked, "USER", "READ")})


async def test_a_group_whose_share_became_a_share_to_its_one_synced_person_loses_its_grant(ws: Workspace) -> None:
    """The other is a contractor with an account here, whom Drive cannot be asked as."""
    _file_shared_with_sales(ws, [TEN[0]], outside=("contractor@partner.org",))
    record = await _stored_with_only(ws, BOB)
    ws.world.files["g1"].perms = [{"type": "user", "role": "writer", "emailAddress": BOB}, reader(TEN[0])]

    await ws.connector._settle_stored_grants(record)

    assert ws.grants("g1") == {(BOB, "USER", "WRITE"), (TEN[0], "USER", "READ")}


@pytest.mark.parametrize(("status", "reason"), [(500, "backendError"), (403, "userRateLimitExceeded")])
async def test_a_check_that_fails_changes_nothing(ws: Workspace, status: int, reason: str) -> None:
    """An error at the source says nothing about the person: all stays, and the item is asked about again."""
    _file_shared_with_sales(ws, TEN)
    record = await _stored_with_only(ws, BOB)
    before = ws.grants("g1")
    ws.http.fail("GET", "/drive/v3/files/g1", status, reason, when=lambda r: r.identity == TEN[4])

    with pytest.raises(HttpError):
        await ws.connector._settle_stored_grants(record)

    assert ws.grants("g1") == before


@pytest.mark.parametrize("holder", ["outside", "inactive", "account", "account_opens", "cannot_open"])
async def test_a_persons_own_grant_stays_only_when_they_open_the_item(ws: Workspace, holder: str) -> None:
    email = {"outside": "ext@partner.org", "account": "ext@partner.org", "inactive": "left@example.com"}.get(holder, TEN[0])
    _file_shared_with_sales(ws, [TEN[0], TEN[1]])
    record = await _stored_with_only(ws, BOB)
    await ws.records.add_permission_to_record(record, [Permission(email=email, type=PermissionType.WRITE, entity_type=EntityType.USER)])
    ws.world.files["g1"].perms = [
        {"type": "user", "role": "writer", "emailAddress": BOB}, *([reader(email)] if holder == "account_opens" else []),
    ]
    if holder == "inactive":
        ws.records.inactive_users = [User(id="u-left", email=email, is_active=False)]
    if holder.startswith("account"):
        ws.records.account_grants = {("g1", email)}

    await ws.connector._settle_stored_grants(record)

    assert ws.grants("g1") == {(BOB, "USER", "WRITE")} | ({(email, "USER", "READ")} if holder == "account_opens" else set())


async def test_someone_who_only_inherits_the_item_is_not_taken_for_a_holder(ws: Workspace) -> None:
    _file_shared_with_sales(ws, [TEN[0]])
    record = await _stored_with_only(ws, BOB)
    record.inherit_permissions = True
    ws.records.inactive_users = [User(id="u-left", email="left@example.com", is_active=False)]
    ws.records.record_group_permissions[record.external_record_group_id] = [
        Permission(email="left@example.com", type=PermissionType.READ, entity_type=EntityType.USER)]

    await ws.connector._settle_stored_grants(record)

    assert ws.grants("g1") == {(BOB, "USER", "WRITE"), (SALES, "GROUP", "READ")}, "what it inherits is judged apart"


@pytest.mark.parametrize("own", ["opens", "refused", "not_found", "others_unasked"])
async def test_an_audience_keeps_its_grant_only_when_all_it_reaches_open_the_item(ws: Workspace, own: str) -> None:
    ws.world.other_domains = {"labs.example.org": []}
    ws.world.add_user(LABS)
    ws.records.active_users = [*ws.records.active_users, User(id="u-labs", email=LABS, is_active=True)]
    _audience_file_in_an_unwalked_drive(ws, discoverable("domain", domain="labs.example.org"))
    await ws.sync()
    record = ws.records.records["g1"]
    if own in ("not_found", "refused"):
        ws.world.files["g1"].perms = [{"type": "user", "role": "writer", "emailAddress": BOB}]
    if own == "refused":
        ws.http.fail("GET", "/drive/v3/files/g1", 403, "insufficientFilePermissions", when=lambda r: r.identity == LABS)
    ws.connector._audience_members = {
        "domain-members:labs.example.org": {"someone@else.example"} if own == "others_unasked" else set()}

    await ws.connector._settle_stored_grants(record)

    audience = {g for g in ws.grants("g1") if g[1] == "GROUP"}
    assert audience == ({("domain-members:labs.example.org", "GROUP", "READ")} if own == "opens" else set())
    # With the audience's grant kept she needs none of her own.
    assert (LABS in ws.records.perm_emails("g1")) is (own == "others_unasked")


@pytest.mark.parametrize("limited", [True, False])
async def test_a_limited_full_sync_settles_an_item_nobody_can_reread(ws: Workspace, limited: bool) -> None:
    """Carol, who could read the sharing, lost the folder. While the connector is limited everyone is asked."""
    _folder_of_a_suspended_owner_shared_with_a_group(ws)
    ws.world.groups[ENG]["members"].append("contractor@partner.org")
    ws.records.active_users.append(User(id="u-contractor", email="contractor@partner.org", is_active=True))
    await ws.sync()
    ws.world.unshare("dir", CAROL)
    ws.records.access_limit = "CREATOR" if limited else None
    ws.sync_points.sync_points.clear()
    ws.records.begin_full_sync_run(CONNECTOR_ID)
    await ws.sync()

    assert ((ENG, "GROUP", "READ") in ws.grants("doc")) is not limited, "the contractor could not be asked"
    assert {BOB, DANA} <= ws.records.perm_emails("doc"), "each opens it"
    assert CAROL not in ws.records.perm_emails("doc")
    assert (ws.records.records["doc"].id in ws.records.settled_records) is limited


async def _limited_full_sync_with_carol_first(ws: Workspace) -> None:
    """Carol reads the doc's sharing first; Bob lists the doc after her and cannot read it. A contractor in the group
    cannot be asked."""
    _folder_of_a_suspended_owner_shared_with_a_group(ws)
    ws.world.groups[ENG]["members"].append("contractor@partner.org")
    ws.records.active_users.append(User(id="u-contractor", email="contractor@partner.org", is_active=True))
    await ws.sync()
    ws.records.access_limit = "CREATOR"
    ws.sync_points.sync_points.clear()
    ws.records.begin_full_sync_run(CONNECTOR_ID)
    ws.records.metadata_updates.clear()
    users_to_sync = ws.connector._get_users_to_sync

    async def carol_first(users: list[Any]) -> list[Any]:
        return sorted(await users_to_sync(users), key=lambda u: u.email != CAROL)

    ws.connector._get_users_to_sync = carol_first
    await ws.sync()
    assert "doc" in {r.external_record_id for r in ws.records.metadata_updates}, "Bob wrote it without its sharing"


async def test_a_sharing_list_read_this_run_is_not_replaced_by_asking(ws: Workspace) -> None:
    """The group Drive just named keeps its grant though one of its people cannot be asked."""
    await _limited_full_sync_with_carol_first(ws)

    assert (ENG, "GROUP", "READ") in ws.grants("doc")
    assert {CAROL, BOB} <= ws.records.perm_emails("doc")


async def test_a_sharing_list_read_but_not_stored_does_not_count_as_read(ws: Workspace) -> None:
    store = ws.records.on_updated_record_permissions

    async def fails_for_the_doc(record: Any, permissions: list[Any]) -> None:  # noqa: ANN401
        if record.external_record_id == "doc":
            raise RuntimeError("database unavailable")
        await store(record, permissions)

    ws.records.on_updated_record_permissions = fails_for_the_doc
    await _limited_full_sync_with_carol_first(ws)

    assert ws.records.records["doc"].id not in ws.records.settled_records, "so its stored grants hold the access limit"
    assert not ws.connector.full_sync_coverage().complete


async def _runner_full_sync_with_failures(ws: Workspace) -> set[str]:
    """A full sync the runner starts from no sync points, ended as the runner ends it: a run that returns, or fails
    with IncompleteSyncError, has what it did not see unlinked when its coverage is complete; any other failure
    unlinks nothing. Returns the records it unlinked."""
    ws.sync_points.sync_points.clear()
    ws.records.begin_full_sync_run(CONNECTOR_ID)
    connector = await ws.connector_()
    try:
        await connector.run_sync()
        ws.incomplete = False
    except IncompleteSyncError:
        ws.incomplete = True
    except DriveSyncIncomplete:
        ws.incomplete = True
        ws.records.full_sync_seen = None
        return set()
    if not connector.full_sync_coverage().complete:
        ws.records.full_sync_seen = None
        return set()
    return ws.records.unlink_missed_by_full_sync()


async def test_a_full_sync_with_one_unreadable_item_still_unlinks_what_is_gone(ws: Workspace) -> None:
    ws.world.add_item("a1", "good.txt", parent="root-alice", owner=ALICE, perms=[reader(BOB)])
    ws.world.add_item("a2", "bad.txt", parent="root-alice", owner=ALICE, perms=[reader(BOB)])
    ws.world.add_item("a3", "gone.txt", parent="root-alice", owner=ALICE, perms=[reader(BOB)])
    await ws.sync()
    assert (BOB, "USER", "READ") in ws.grants("a3")
    ws.world.delete("a3")
    ws.world.files["a2"].meta["modifiedTime"] = "garbage"

    unlinked = await _runner_full_sync_with_failures(ws)

    assert ws.incomplete, "the item it could not read is reported and read again"
    assert ws.records.records["a3"].id in unlinked, "a file no listing shows any more loses its grants"
    assert ws.grants("a3") == set()
    assert ws.records.records["a2"].id not in unlinked, "the unreadable item keeps its stored grants"
    assert (BOB, "USER", "READ") in ws.grants("a2")


async def test_a_full_sync_whose_failed_item_cannot_be_looked_up_unlinks_nothing(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws.world.add_item("a2", "bad.txt", parent="root-alice", owner=ALICE, perms=[reader(BOB)])
    ws.world.add_item("a3", "gone.txt", parent="root-alice", owner=ALICE, perms=[reader(BOB)])
    await ws.sync()
    ws.world.delete("a3")
    ws.world.files["a2"].meta["modifiedTime"] = "garbage"
    lookup = ws.records.get_record_by_external_id

    async def a2_lookup_fails(connector_id: str, external_record_id: str, **kwargs: object) -> object:
        if external_record_id == "a2" and kwargs.get("raise_on_error"):
            raise RuntimeError("database unavailable")
        return await lookup(connector_id, external_record_id, **kwargs)

    monkeypatch.setattr(ws.records, "get_record_by_external_id", a2_lookup_fails)

    assert await _runner_full_sync_with_failures(ws) == set()
    assert (BOB, "USER", "READ") in ws.grants("a3"), "which records to keep is unknown, so nothing is unlinked"


async def test_a_runner_full_sync_keeps_a_file_on_an_undecided_list_linked(ws: Workspace) -> None:
    await _park_undecided_removals(ws, "g1")
    unlinked = await _runner_full_sync(ws, delete_sync_points=False)
    assert ws.records.records["g1"].id not in unlinked
    assert ("workspace-members", "GROUP", "READ") in ws.grants("g1")


async def test_a_runner_full_sync_that_deletes_every_sync_point_keeps_an_undecided_file_checked(
    ws: Workspace,
) -> None:
    await _park_undecided_removals(ws, "g1")
    assert _undecided_file_ids(ws) == {"g1"}

    unlinked = await _runner_full_sync(ws, delete_sync_points=True)
    assert "g1" in ws.records.records and ws.records.records["g1"].id not in unlinked
    assert ("workspace-members", "GROUP", "READ") in ws.grants("g1")
    assert _undecided_file_ids(ws) == {"g1"}, "listed again: no one answered for it"

    _drop_the_audience_shares(ws, "g1")
    await ws.sync()
    assert "g1" not in ws.records.records, "checked again: nobody can open it"


@pytest.mark.parametrize("fails", [False, True])
async def test_a_runner_full_sync_pages_the_stored_records_and_unlinks_nothing_when_a_page_fails(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    import app.connectors.sources.google.drive.utils.drive_full_sync_reconciler as reconciler

    monkeypatch.setattr(reconciler, "RECONCILE_PAGE_SIZE", 2)
    _audience_file_bob_loses(ws)
    await ws.sync()
    ws.world.unshare("g1", BOB)
    await ws.sync()
    ws.world.delete("e")  # gone with no change reported: a complete cleanup removes it
    pages: list[str | None] = []
    real_page = ws.records.get_records_by_status

    async def get_records_by_status(*args: object, **kwargs: object) -> list:
        if kwargs.get("is_placeholder") is False:
            pages.append(kwargs.get("after_key"))
            if fails and len(pages) == 3:
                raise RuntimeError("graph unavailable while listing records")
        return await real_page(*args, **kwargs)

    monkeypatch.setattr(ws.records, "get_records_by_status", get_records_by_status)
    _read_everything_in_full_next_run(ws)
    ws.records.begin_full_sync_run(CONNECTOR_ID)
    await ws.sync()
    assert len(pages) >= 3, "read in pages of two"
    if fails:
        assert ws.incomplete, "which unseen records may still exist is not known"
        ws.records.full_sync_seen = None  # the run failed: the runner unlinks nothing
        assert "e" in ws.records.records and ("workspace-members", "GROUP", "READ") in ws.grants("g1")
        return
    assert not ws.incomplete
    unlinked = ws.records.unlink_missed_by_full_sync()
    assert "e" not in ws.records.records
    assert ws.records.records["g1"].id not in unlinked and ("workspace-members", "GROUP", "READ") in ws.grants("g1")


async def test_a_kept_list_file_in_a_drive_a_synced_member_walks_is_settled_only_on_a_clean_answer(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.connectors.sources.google.drive.team.connector import UNDECIDED_KEPT_KEY

    _audience_file_bob_loses(ws)
    await ws.sync()
    ws.world.unshare("g1", BOB)
    await ws.sync()  # kept: its audience opens it
    connector = await ws.connector_()
    await connector._park_undecided_removal(UNDECIDED_KEPT_KEY, "g1:sd-3")  # as a full sync's cleanup lists it

    async def walked(drive_id: str) -> bool:
        return True  # a synced member walks the drive, yet cannot list the file

    monkeypatch.setattr(connector, "_drive_has_synced_member", walked)
    ws.http.fail("GET", "/drive/v3/files/g1", 403, "insufficientFilePermissions")
    await ws.sync()
    assert _undecided_file_ids(ws) == {"g1"}, "asked, and nobody answered: still listed"
    assert ("workspace-members", "GROUP", "READ") in ws.grants("g1")

    _drop_the_audience_shares(ws, "g1")
    await ws.sync()
    assert "g1" not in ws.records.records, "asked again: nobody can open it"
    assert _undecided_file_ids(ws) == set()


async def test_a_kept_list_file_whose_group_members_cannot_be_read_stays_listed(ws: Workspace) -> None:
    from app.connectors.sources.google.drive.team.connector import UNDECIDED_KEPT_KEY

    ws.world.add_user(CAROL)  # in the account, not a user of this deployment: nobody synced answers for the group
    ws.world.add_group("team@example.com", [CAROL])
    _audience_file_bob_loses(ws)
    ws.world.files["g1"].perms.append({"type": "group", "role": "reader", "emailAddress": "team@example.com"})
    await ws.sync()
    ws.world.unshare("g1", BOB)
    await ws.sync()
    connector = await ws.connector_()
    await connector._park_undecided_removal(UNDECIDED_KEPT_KEY, "g1:sd-3")

    ws.world.unlistable_groups["team@example.com"] = 403  # whether its people can open g1 is unknown
    await ws.sync()
    assert _undecided_file_ids(ws) == {"g1"}, "unknown is not kept for good: checked again"


async def _an_audience_file_only_its_audience_opens(ws: Workspace) -> None:
    """g1, in a drive no synced user is in, kept for its "anyone" share after Bob, its only synced holder, lost it;
    the synced users' own Drives are empty."""
    _audience_file_in_an_unwalked_drive(ws, discoverable("anyone"))
    await ws.sync()
    ws.world.unshare("g1", BOB)
    await ws.sync()
    assert "g1" in ws.records.records


async def test_a_runner_full_sync_that_lists_nothing_keeps_an_audience_file_linked(ws: Workspace) -> None:
    await _an_audience_file_only_its_audience_opens(ws)
    unlinked = await _runner_full_sync(ws, delete_sync_points=True)
    assert not (await ws.connector_())._sync_ledger.seen, "a complete listing that found nothing"
    assert ws.records.records["g1"].id not in unlinked
    assert ("workspace-members", "GROUP", "READ") in ws.grants("g1")


async def test_a_runner_full_sync_whose_sync_points_were_not_deleted_keeps_an_audience_file_linked(
    ws: Workspace,
) -> None:
    await _an_audience_file_only_its_audience_opens(ws)
    ws.world.add_item("a", "a.txt", parent="root-alice", owner=ALICE)  # a change the incremental run reads
    ws.records.begin_full_sync_run(CONNECTOR_ID)  # deleting the sync points failed: every feed reads on
    await ws.sync()
    assert not ws.incomplete
    unlinked = ws.records.unlink_missed_by_full_sync()
    assert ws.records.records["g1"].id not in unlinked
    assert ("workspace-members", "GROUP", "READ") in ws.grants("g1")


async def test_a_runner_full_sync_whose_cleanup_raises_unlinks_nothing(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.connectors.sources.google.drive.team.connector as drive_connector

    await _an_audience_file_only_its_audience_opens(ws)

    async def cleanup_fails(*_: object, **__: object) -> int:
        raise RuntimeError("cleanup failed")

    monkeypatch.setattr(drive_connector, "reconcile_unseen_records", cleanup_fails)
    ws.sync_points.sync_points.clear()
    ws.records.begin_full_sync_run(CONNECTOR_ID)
    with pytest.raises(RuntimeError):
        await ws.sync()
    # The run failed, so the runner ends it without unlinking (only a run that returns, or ends with
    # IncompleteSyncError, is unlinked after).
    ws.records.full_sync_seen = None
    assert ("workspace-members", "GROUP", "READ") in ws.grants("g1")


async def _park_a_file_of_alices_drive(ws: Workspace, on: str) -> None:
    """f5, in shared drive sd-5 where Alice, a synced user, is a member, whose record holds no edge for her, parked
    as undecided on the list the cleanup keeps or on Bob's own list."""
    from app.connectors.sources.google.drive.team.connector import UNDECIDED_KEPT_KEY

    ws.world.add_drive("sd-5", "Team", {ALICE: "reader"})
    ws.world.add_item("f5", "f5.txt", parent="sd-5", perms=[])
    await ws.sync()
    ws.records.permissions["f5"] = [p for p in ws.records.permissions.get("f5", []) if p.email != ALICE]
    assert (ALICE, "USER", "READ") not in ws.grants("f5")
    connector = await ws.connector_()
    bob = next(u for u in connector.synced_users if u.email == BOB)
    key = UNDECIDED_KEPT_KEY if on == "the kept list" else connector._undecided_key(bob)
    await connector._park_undecided_removal(key, "f5:sd-5")


PARKED_ON = ["the kept list", "a user's list"]


@pytest.mark.parametrize("on", PARKED_ON)
async def test_a_parked_shared_drive_file_a_member_can_open_is_kept(ws: Workspace, on: str) -> None:
    await _park_a_file_of_alices_drive(ws, on)
    await ws.sync()
    assert "f5" in ws.records.records, "Alice, a member of its drive, opens it"
    assert _undecided_file_ids(ws) == set(), "a clean answer: settled"


@pytest.mark.parametrize("on", PARKED_ON)
async def test_a_parked_shared_drive_file_nobody_can_open_is_removed(ws: Workspace, on: str) -> None:
    await _park_a_file_of_alices_drive(ws, on)
    ws.http.fail("GET", "/drive/v3/files/f5", 404, "notFound")
    await ws.sync()
    assert "f5" not in ws.records.records and _undecided_file_ids(ws) == set()


@pytest.mark.parametrize("on", PARKED_ON)
async def test_a_parked_shared_drive_file_its_members_refuse_stays_undecided(ws: Workspace, on: str) -> None:
    await _park_a_file_of_alices_drive(ws, on)
    # Drive turned off for Alice: whether she can open it is unknown.
    ws.http.fail("GET", "/drive/v3/files/f5", 403, "driveServiceDisabled", when=lambda r: r.identity != BOB)
    await ws.sync()
    assert "f5" in ws.records.records and _undecided_file_ids(ws) == {"f5"}


async def test_a_run_writes_its_grants_then_the_collaborators_memberships_then_reaps(ws: Workspace) -> None:
    """Drive writes a run's permissions (step 5), then the external collaborators' memberships (step 7), then reaps (step 8): no grant of
    the run is written after its reaper, so none can wait behind the reaper's second pass. (A reindex cannot either: it commits only while
    no sync of the connector runs or has started, unless_synced_since.)"""
    outsider = "outsider@other.org"
    ws.world.add_item("shared", "plan.txt", parent="root-alice", owner=ALICE, perms=[{"type": "user", "role": "reader", "emailAddress": outsider}])
    order: list[str] = []
    rec = ws.records
    for name, label in (("on_new_records", "grants"), ("on_updated_record_permissions", "grants"), ("on_external_app_users", "membership"),
                        ("reap_external_app_users", "reap")):
        real = getattr(rec, name)

        async def step(*a: object, _real: Any = real, _label: str = label, **k: object) -> Any:  # noqa: ANN401
            order.append(_label)
            return await _real(*a, **k)
        setattr(rec, name, step)
    await ws.sync()
    assert outsider in rec.external_app_users
    assert "grants" in order and order.index("membership") > max(i for i, s in enumerate(order) if s == "grants") and order[-1] == "reap"
