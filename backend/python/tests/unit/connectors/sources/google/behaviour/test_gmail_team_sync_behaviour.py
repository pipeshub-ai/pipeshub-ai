"""Google Workspace Gmail sync, driven over fake Gmail and Admin Directory APIs.

The connector signs real service-account JWTs (google-auth) to impersonate each user;
the fake token endpoint reads the impersonated subject from them, so every Gmail call
is answered from that user's mailbox only. Admin Directory comes from ``DriveWorld``.
Our databases are in-memory.
"""

import json
import logging
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any, Optional

import pytest
from drive_world import DriveWorld
from fastapi.responses import StreamingResponse
from gmail_world import GmailWorld
from google_behaviour_fakes import (
    FakeConfigService,
    FakeEntitiesProcessor,
    FakeGoogleHttp,
    FakeSyncPointStore,
)

from app.connectors.sources.google.common.gmail_sync_health import GmailSyncIncomplete
from app.connectors.sources.google.gmail.team.connector import GoogleGmailTeamConnector
from app.models.entities import RecordType
from app.models.permission import PermissionType

CONNECTOR_ID = "gmail-workspace-1"
ADMIN = "admin@example.com"
ALICE = "alice@example.com"
BOB = "bob@example.com"
OUTSIDER = "Vendor <vendor@elsewhere.com>"


class Harness:
    def __init__(self, http: FakeGoogleHttp, sync_points: FakeSyncPointStore, service_account_info: dict[str, Any]) -> None:
        self.http = http
        self.records = FakeEntitiesProcessor()
        self.sync_points = sync_points
        self.directory = DriveWorld(http)
        self.directory.admin_email = ADMIN
        self.gmail = GmailWorld(http)
        for email in (ADMIN, ALICE, BOB):
            self.directory.add_user(email)
            self.gmail.add_mailbox(email)
        self.records.active_users = [
            SimpleNamespace(email=email, id=f"user-{email.split('@')[0]}", is_active=True) for email in (ALICE, BOB)
        ]
        self.config: dict[str, Any] = {
            "auth": {"serviceAccountJson": json.dumps(service_account_info), "adminEmail": ADMIN},
        }
        self.config_service = FakeConfigService(CONNECTOR_ID, self.config)
        self.connector: Optional[GoogleGmailTeamConnector] = None

    async def connector_(self) -> GoogleGmailTeamConnector:
        if self.connector is None:
            self.connector = GoogleGmailTeamConnector(
                logging.getLogger("gmail-team-behaviour"),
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
        await (await self.connector_()).run_sync()

    def checkpoint(self, email: str) -> Optional[str]:
        value = self.sync_points.value(f"/{RecordType.MAIL.value}/user/{email}")
        return value.get("historyId") if value else None

    def mail_ids(self) -> set[str]:
        return {r.external_record_id for r in self.records.records.values() if r.record_type == RecordType.MAIL}

    def access(self, external_id: str) -> list[tuple[str, PermissionType]]:
        return [(p.email, p.type) for p in self.records.permissions[external_id]]


@pytest.fixture
async def ws(google_http: FakeGoogleHttp, sync_points: FakeSyncPointStore, service_account_info: dict[str, Any]) -> AsyncIterator[Harness]:
    harness = Harness(google_http, sync_points, service_account_info)
    yield harness
    if harness.connector is not None:
        await harness.connector.cleanup()
    assert not google_http.unrouted, google_http.unrouted


# --- directory ----------------------------------------------------------------


async def test_users_and_groups_are_read_to_the_last_page(ws: Harness) -> None:
    extra = [f"user{n}@example.com" for n in range(3)]
    for email in extra:
        ws.directory.add_user(email)
        ws.gmail.add_mailbox(email)
    ws.directory.add_group("team@example.com", [ALICE, BOB, *extra])
    ws.directory.add_group("empty-ish@example.com", [ALICE])
    ws.directory.add_group("third@example.com", [BOB])

    await ws.sync()

    assert set(ws.records.app_users) == {ADMIN, ALICE, BOB, *extra}
    assert set(ws.records.user_groups) == {"team@example.com", "empty-ish@example.com", "third@example.com"}
    assert {m.email for m in ws.records.user_groups["team@example.com"][1]} == {ALICE, BOB, *extra}


def _readable_mailboxes(ws: Harness, creator: str) -> set[str]:
    """The mailbox groups the creator's own email reads, plus those of the account their link points at."""
    link = ws.records.authenticator_links.get(CONNECTOR_ID)
    emails = {creator, *([link[1]] if link else [])}
    return {
        group for group, perms in ws.records.record_group_permissions.items()
        if group.startswith("mailbox:") and emails & {p.email for p in perms}
    }


async def test_a_listed_creator_is_never_linked_to_the_admin(ws: Harness) -> None:
    ws.records.authenticator_emails["admin-user"] = ALICE

    await ws.sync()

    assert ws.records.linked_authenticators == []
    assert ws.records.authenticator_links == {}
    assert _readable_mailboxes(ws, ALICE) == {f"mailbox:{ALICE}"}


async def test_an_unlisted_creator_is_linked_to_the_admin(ws: Harness) -> None:
    ws.records.authenticator_emails["admin-user"] = "vendor@elsewhere.com"

    await ws.sync()

    admin_id = ws.directory.users[ADMIN].user_id
    assert ws.records.linked_authenticators == [(CONNECTOR_ID, "admin-user", ADMIN, admin_id)]
    assert ws.records.app_users[ADMIN].source_user_id == admin_id
    assert _readable_mailboxes(ws, "vendor@elsewhere.com") == {f"mailbox:{ADMIN}"}


async def test_a_delegated_admins_listing_never_links_an_unlisted_creator(ws: Harness) -> None:
    # users.list answers a delegated admin with the users of its organizational units only.
    ws.directory.delegated_admin = True
    ws.records.authenticator_emails["admin-user"] = "vendor@elsewhere.com"

    await ws.sync()

    assert ws.records.linked_authenticators == []
    assert ws.records.authenticator_links == {}


@pytest.mark.parametrize("remembered", [True, False], ids=["marker", "control-without-marker"])
async def test_a_creator_once_listed_is_not_linked_after_their_account_goes(ws: Harness, remembered: bool) -> None:
    ws.records.authenticator_emails["admin-user"] = ALICE
    await ws.sync()
    ws.directory.users.pop(ALICE)
    ws.records.app_users.pop(ALICE)
    if not remembered:
        ws.records.listed_authenticators.clear()

    await ws.sync()

    admin_id = ws.directory.users[ADMIN].user_id
    expected = [] if remembered else [(CONNECTOR_ID, "admin-user", ADMIN, admin_id)]
    assert ws.records.linked_authenticators == expected


async def test_a_stale_link_goes_on_the_next_sync(ws: Harness) -> None:
    ws.records.authenticator_emails["admin-user"] = ALICE
    ws.records.authenticator_links[CONNECTOR_ID] = ("admin-user", ADMIN, ws.directory.users[ADMIN].user_id)

    await ws.sync()

    assert ws.records.authenticator_links == {}


async def test_an_alias_creator_is_not_linked(ws: Harness) -> None:
    ws.directory.aliases["alice.a@example.com"] = ALICE
    ws.records.authenticator_emails["admin-user"] = "Alice.A@example.com"

    await ws.sync()

    assert ws.records.linked_authenticators == []
    assert ws.records.authenticator_links == {}


async def test_an_admin_alias_creator_keeps_the_link(ws: Harness) -> None:
    ws.directory.aliases["root@example.com"] = ADMIN
    ws.records.authenticator_emails["admin-user"] = "root@example.com"

    await ws.sync()

    assert ws.records.authenticator_links[CONNECTOR_ID][1] == ADMIN


async def test_a_failed_member_read_keeps_the_stored_group_and_the_rest_sync(ws: Harness, backoff_sleeps: list[float]) -> None:
    ws.directory.add_group("team@example.com", [ALICE, BOB])
    ws.directory.add_group("other@example.com", [BOB])
    await ws.sync()
    ws.http.fail("GET", "/admin/directory/v1/groups/team@example.com/members", 500, "backendError")
    ws.directory.groups["other@example.com"]["members"] = [ALICE, BOB]

    await ws.sync()  # the run still completes; the rest syncs

    assert len(backoff_sleeps) == 3
    assert {m.email for m in ws.records.user_groups["team@example.com"][1]} == {ALICE, BOB}
    assert {m.email for m in ws.records.user_groups["other@example.com"][1]} == {ALICE, BOB}


async def test_a_group_whose_members_all_left_is_emptied(ws: Harness) -> None:
    ws.directory.add_group("team@example.com", [ALICE])
    await ws.sync()
    ws.directory.groups["team@example.com"]["members"] = []

    await ws.sync()

    assert ws.records.user_groups["team@example.com"][1] == []


# --- per-user mailboxes and access --------------------------------------------


async def test_each_mailbox_is_read_as_its_owner_and_only_its_owner_gets_access(ws: Harness) -> None:
    ws.gmail.deliver(ALICE, "a-sent", sender=f"Alice <{ALICE}>", to=BOB, subject="Plan")
    ws.gmail.deliver(BOB, "b-recv", sender=f"Alice <{ALICE}>", to=BOB, subject="Plan")
    ws.gmail.deliver(BOB, "b-other", sender=OUTSIDER, attachments=[("invoice.pdf", "application/pdf", b"%PDF")])
    ws.gmail.deliver(ADMIN, "admin-only", sender=OUTSIDER)

    await ws.sync()

    assert ws.mail_ids() == {"a-sent", "b-recv", "b-other"}
    assert ws.access("a-sent") == []
    assert ws.access("b-recv") == []
    assert ws.access("b-other~1") == []
    assert ws.records.records["a-sent"].inherit_permissions is True
    assert ws.records.records["b-other~1"].inherit_permissions is True
    mailbox = f"mailbox:{ALICE}"
    assert ws.records.record_groups[mailbox].inherit_permissions is False
    assert [(p.email, p.type) for p in ws.records.record_group_permissions[mailbox]] == [(ALICE, PermissionType.OWNER)]
    assert ws.records.record_groups[f"{ALICE}:SENT"].parent_external_group_id == mailbox
    assert ws.records.record_groups[f"{ALICE}:SENT"].inherit_permissions is True
    assert ws.records.record_group_permissions[f"{ALICE}:SENT"] == []
    assert ws.records.records["a-sent"].external_record_group_id == f"{ALICE}:SENT"
    assert ws.records.records["b-recv"].external_record_group_id == f"{BOB}:INBOX"
    assert {ALICE, BOB, ADMIN} <= ws.http.impersonated_subjects()
    assert all(req.identity == BOB for req in ws.http.requests if "/users/bob@example.com/" in req.path)


async def test_the_new_holder_of_a_reused_address_gets_its_own_mailbox_and_never_the_earlier_accounts(ws: Harness) -> None:
    """Alice's address passed to a new account. The new account's mail goes to groups keyed by its Directory id,
    granted to that id; the earlier account's mailbox, which nobody can read any more, is removed once the new
    account's mailbox was read in full."""
    ws.gmail.deliver(ALICE, "old-mail", sender=OUTSIDER)
    await ws.sync()
    new_id = ws.directory.users[ALICE].user_id
    ws.records.reuse_address(CONNECTOR_ID, ALICE, new_id)
    ws.records.record_group_permissions[f"mailbox:{ALICE}"] = []        # the processor stripped the earlier grants
    ws.gmail.add_mailbox(ALICE)                                           # the new account's own, new mailbox
    ws.gmail.deliver(ALICE, "new-mail", sender=OUTSIDER)

    await ws.sync()

    owned = f"mailbox:{ALICE}#{new_id}"
    assert [(p.email, p.external_id, p.type) for p in ws.records.record_group_permissions[owned]] == [
        (ALICE, new_id, PermissionType.OWNER)
    ]
    assert ws.records.records["new-mail"].external_record_group_id == f"{ALICE}#{new_id}:INBOX"
    assert ws.records.record_groups[f"{ALICE}#{new_id}:INBOX"].parent_external_group_id == owned
    assert ws.records.deleted_groups == []                                # read in full only now
    assert ws.records.record_group_permissions[f"mailbox:{ALICE}"] == []
    await ws.sync()
    assert ws.records.deleted_groups == [f"mailbox:{ALICE}"]
    assert owned in ws.records.record_groups
    await ws.sync()
    assert ws.records.deleted_groups == [f"mailbox:{ALICE}"]
    assert GoogleGmailTeamConnector._owner_email_from_group(f"{ALICE}#{new_id}:INBOX") == ALICE
    assert GoogleGmailTeamConnector._owner_email_from_group(owned) == ALICE


async def test_a_mailbox_of_a_middle_account_goes_even_when_the_saved_state_is_lost(ws: Harness) -> None:
    """Alice's address passed to a second account and then a third. Whatever the sync point says, every mailbox the
    connector stored for the address except the current holder's is removed."""
    ws.gmail.deliver(ALICE, "first-mail", sender=OUTSIDER)
    await ws.sync()
    ws.records.reuse_address(CONNECTOR_ID, ALICE, "second-account")
    ws.gmail.add_mailbox(ALICE)
    ws.gmail.deliver(ALICE, "second-mail", sender=OUTSIDER)
    await ws.sync()
    assert f"mailbox:{ALICE}#second-account" in ws.records.record_groups

    for key in [k for k in ws.sync_points.sync_points if k.endswith("mailboxes")]:
        del ws.sync_points.sync_points[key]                               # the saved mailbox state is lost
    third = ws.directory.users[ALICE].user_id
    ws.records.reuse_address(CONNECTOR_ID, ALICE, third)
    ws.gmail.add_mailbox(ALICE)
    ws.gmail.deliver(ALICE, "third-mail", sender=OUTSIDER)
    await ws.sync()
    await ws.sync()

    mailboxes = {g for g in ws.records.record_groups if g.startswith("mailbox:")}
    assert f"mailbox:{ALICE}#second-account" not in mailboxes
    assert f"mailbox:{ALICE}" not in mailboxes
    assert f"mailbox:{ALICE}#{third}" in mailboxes
    assert f"mailbox:{BOB}" in mailboxes                                  # never re-used: untouched


async def test_a_mailbox_that_could_not_be_removed_is_tried_again_next_run(ws: Harness) -> None:
    ws.gmail.deliver(ALICE, "old-mail", sender=OUTSIDER)
    await ws.sync()
    ws.records.reuse_address(CONNECTOR_ID, ALICE, ws.directory.users[ALICE].user_id)
    real_delete = ws.records.on_record_group_deleted
    attempts: list[str] = []

    async def refuse_once(external_group_id: str, connector_id: str, **kw: object) -> bool:
        attempts.append(external_group_id)
        return False if len(attempts) == 1 else await real_delete(external_group_id, connector_id, **kw)

    ws.records.on_record_group_deleted = refuse_once
    await ws.sync()
    assert attempts == []                                                 # the new key is not read in full yet
    with pytest.raises(GmailSyncIncomplete):
        await ws.sync()
    assert f"mailbox:{ALICE}" in ws.records.record_groups
    await ws.sync()

    assert attempts == [f"mailbox:{ALICE}", f"mailbox:{ALICE}"]
    assert f"mailbox:{ALICE}" not in ws.records.record_groups


async def test_the_holders_own_mail_in_the_address_group_moves_before_that_group_goes(ws: Harness) -> None:
    """The address changed hands before the connector saw it, so the present holder's mail sits in the address's own
    group. That group grants nobody at once and goes only after the holder's mailbox was read in full under its own
    key, so the holder's messages are moved to the new groups, not removed and read again."""
    ws.gmail.deliver(ALICE, "holder-mail", sender=OUTSIDER)
    await ws.sync()
    assert ws.records.records["holder-mail"].external_record_group_id == f"{ALICE}:INBOX"
    new_id = ws.directory.users[ALICE].user_id
    ws.records.reuse_address(CONNECTOR_ID, ALICE, new_id)                 # same Gmail mailbox: it is the holder's
    _deleting_records_with_their_mailbox(ws)

    await ws.sync()
    assert f"mailbox:{ALICE}" not in ws.records.deleted_groups
    assert ws.records.record_group_permissions[f"mailbox:{ALICE}"] == []  # its stored grant taken off at once
    assert ws.records.records["holder-mail"].external_record_group_id == f"{ALICE}#{new_id}:INBOX"
    await ws.sync()

    assert ws.records.deleted_groups == [f"mailbox:{ALICE}"]
    assert ws.records.records["holder-mail"].external_record_group_id == f"{ALICE}#{new_id}:INBOX"


def _deleting_records_with_their_mailbox(ws: Harness) -> None:
    """As the processor: removing a mailbox removes the records still in its labels."""
    real_delete = ws.records.on_record_group_deleted

    async def delete(external_group_id: str, connector_id: str, **kw: object) -> bool:
        owner = external_group_id.removeprefix("mailbox:")
        for key in [k for k, r in ws.records.records.items()
                    if (getattr(r, "external_record_group_id", "") or "").rpartition(":")[0] == owner]:
            del ws.records.records[key]
        return await real_delete(external_group_id, connector_id, **kw)

    ws.records.on_record_group_deleted = delete


async def test_a_holder_thread_that_failed_keeps_the_address_group_until_it_is_read(ws: Harness) -> None:
    """The holder's first read under its own key could not read a thread: the read is not complete, so the address's
    group (still holding that thread's message) stays until a run reads it."""
    ws.gmail.deliver(ALICE, "holder-mail", sender=OUTSIDER)
    await ws.sync()
    new_id = ws.directory.users[ALICE].user_id
    ws.records.reuse_address(CONNECTOR_ID, ALICE, new_id)
    _deleting_records_with_their_mailbox(ws)
    ws.http.fail("GET", "/gmail/v1/users/alice@example.com/threads/[^/]+", 500, "backendError")

    with pytest.raises(GmailSyncIncomplete):
        await ws.sync()
    ws.http.clear_faults()
    await ws.sync()
    assert f"mailbox:{ALICE}" not in ws.records.deleted_groups
    assert ws.records.records["holder-mail"].external_record_group_id == f"{ALICE}#{new_id}:INBOX"
    await ws.sync()

    assert ws.records.deleted_groups == [f"mailbox:{ALICE}"]
    assert ws.records.records["holder-mail"].external_record_group_id == f"{ALICE}#{new_id}:INBOX"


async def test_a_holder_whose_mailbox_is_not_read_has_the_address_group_removed_at_once(ws: Harness) -> None:
    """The new holder has no PipesHub account, so its mailbox is not read and nothing would move: the address's group,
    with the earlier account's mail, goes on the first run instead of being kept with no end."""
    ws.gmail.deliver(ALICE, "old-mail", sender=OUTSIDER)
    await ws.sync()
    ws.records.reuse_address(CONNECTOR_ID, ALICE, ws.directory.users[ALICE].user_id)
    ws.records.active_users = [u for u in ws.records.active_users if u.email != ALICE]

    await ws.sync()

    assert ws.records.deleted_groups == [f"mailbox:{ALICE}"]


async def test_an_unreadable_user_list_does_not_remove_the_address_group(ws: Harness) -> None:
    """Who has a PipesHub account decides whether the holder's mail still has to move. When that cannot be read the group
    with the holder's mail stays and grants nobody, and the run is not a success."""
    ws.gmail.deliver(ALICE, "holder-mail", sender=OUTSIDER)
    await ws.sync()
    ws.records.reuse_address(CONNECTOR_ID, ALICE, ws.directory.users[ALICE].user_id)
    _deleting_records_with_their_mailbox(ws)
    ws.records.fail_active_users = True

    with pytest.raises(GmailSyncIncomplete):
        await ws.sync()

    assert ws.records.deleted_groups == []
    assert "holder-mail" in ws.records.records
    assert ws.records.record_group_permissions[f"mailbox:{ALICE}"] == []


async def test_an_address_that_cannot_be_settled_does_not_stop_the_others_or_the_mail(ws: Harness) -> None:
    """Alice's and Bob's addresses had an earlier account each, whose mailbox is still stored."""
    for person in (ALICE, BOB):
        ws.records.reuse_address(CONNECTOR_ID, person, "earlier")
    await ws.sync()
    for person in (ALICE, BOB):
        ws.records.reuse_address(CONNECTOR_ID, person, ws.directory.users[person].user_id)
    ws.records.deleted_groups.clear()
    remove = ws.records.on_record_group_deleted

    async def fails_for_alice(external_group_id: str, connector_id: str, **kw: object) -> bool:
        if ALICE in external_group_id:
            raise RuntimeError("store down")
        return await remove(external_group_id, connector_id, **kw)
    ws.records.on_record_group_deleted = fails_for_alice
    ws.gmail.deliver(BOB, "bobs-mail", sender=OUTSIDER)

    with pytest.raises(GmailSyncIncomplete):
        await ws.sync()

    assert ws.records.deleted_groups == [f"mailbox:{BOB}#earlier"]
    assert "bobs-mail" in ws.records.records


@pytest.mark.parametrize("full", [False, True])
async def test_a_departed_users_mailbox_that_failed_is_tried_again_and_stops_nobody(ws: Harness, *, full: bool) -> None:
    """Also when the next run is a full sync, which starts by deleting sync points."""
    ws.gmail.deliver(ALICE, "alices-mail", sender=OUTSIDER)
    await ws.sync()
    assert ws.records.record_group_permissions[f"mailbox:{ALICE}"]
    del ws.directory.users[ALICE]
    write = ws.records.on_new_record_groups

    async def fails_for_alice(groups: list[Any], **kw: object) -> None:
        if any(ALICE in group.external_group_id for group, _ in groups):
            raise RuntimeError("store down")
        await write(groups, **kw)
    ws.records.on_new_record_groups = fails_for_alice
    ws.gmail.deliver(BOB, "bobs-mail", sender=OUTSIDER)

    with pytest.raises(GmailSyncIncomplete):
        await ws.sync()
    assert "bobs-mail" in ws.records.records

    ws.records.on_new_record_groups = write
    if full:
        ws.sync_points.prepare_full_sync()
    await ws.sync()
    assert ws.records.record_group_permissions[f"mailbox:{ALICE}"] == []


def _leave_out(ws: Harness, *emails: str) -> None:
    """The user listing stops early, without these people."""
    ws.directory.cut_user_listing, ws.directory.user_listing_stops_early = set(emails), True


def _mailbox_readers(ws: Harness, email: str) -> list[str]:
    return [p.email for p in ws.records.record_group_permissions[f"mailbox:{email}"]]


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("listing", ["stops_early", "delegated_admin", "row_without_address"])
async def test_a_listing_that_may_leave_people_out_takes_no_grant_off_who_is_still_there(
    ws: Harness, listing: str, *, full: bool,
) -> None:
    """Bob is remembered until a whole listing leaves him out, and whoever such a listing does show is remembered too."""
    carol = "carol@example.com"
    await ws.sync()
    if listing == "stops_early":
        _leave_out(ws, BOB)
    elif listing == "delegated_admin":
        ws.directory.delegated_admin, ws.directory.outside_admin_units = True, {BOB}
    else:
        ws.directory.directory_rows[BOB] = {"primaryEmail": ""}
    ws.directory.add_user(carol)
    ws.gmail.add_mailbox(carol)
    if full:
        ws.sync_points.prepare_full_sync()
    await ws.sync()
    assert _mailbox_readers(ws, BOB) == [BOB]
    assert ws.sync_points.value("mailboxes")["emails"] == sorted([ADMIN, ALICE, BOB, carol])

    ws.directory.cut_user_listing, ws.directory.delegated_admin, ws.directory.outside_admin_units = None, False, set()
    ws.directory.directory_rows.pop(BOB, None)
    del ws.directory.users[BOB]
    await ws.sync()
    assert _mailbox_readers(ws, BOB) == []
    assert ws.sync_points.value("mailboxes")["emails"] == sorted([ADMIN, ALICE, carol])


@pytest.mark.parametrize("answer", ["not_found", "not_found_address_taken", "refused", "failed", "no_stored_id"])
async def test_who_a_cut_listing_leaves_out_is_looked_up_by_account(
    ws: Harness, backoff_sleeps: list[float], answer: str,
) -> None:
    """Only "not found" for the account itself takes the grant off: the address may belong to another account by now."""
    await ws.sync()
    account = ws.directory.users[BOB].user_id
    _leave_out(ws, BOB)
    del ws.directory.users[BOB]
    if answer == "not_found_address_taken":
        ws.directory.add_user(BOB)
        assert ws.directory.users[BOB].user_id != account
    elif answer == "refused":
        ws.http.fail("GET", f"/admin/directory/v1/users/{account}", 403, "forbidden")
    elif answer == "failed":
        ws.http.fail("GET", f"/admin/directory/v1/users/{account}", 500, "backendError")
    elif answer == "no_stored_id":
        ws.sync_points.value("mailboxes")["accounts"] = []

    await ws.sync()

    gone = answer.startswith("not_found")
    assert _mailbox_readers(ws, BOB) == ([] if gone else [BOB])
    assert (BOB in ws.sync_points.value("mailboxes")["emails"]) is not gone


async def test_a_cut_listing_looks_up_a_few_accounts_a_run_and_the_rest_in_later_ones(
    ws: Harness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.connectors.sources.google.gmail.team.connector._MAX_ACCOUNTS_LOOKED_UP", 1)
    await ws.sync()
    _leave_out(ws, ALICE, BOB)
    del ws.directory.users[BOB]

    await ws.sync()
    assert (_mailbox_readers(ws, ALICE), _mailbox_readers(ws, BOB)) == ([ALICE], [BOB])     # Alice was looked up: still there

    await ws.sync()
    assert (_mailbox_readers(ws, ALICE), _mailbox_readers(ws, BOB)) == ([ALICE], [])


async def _run_full_sync(ws: Harness) -> None:
    """One full sync as the runner makes it: after a complete run, what it neither wrote nor kept loses its grants."""
    ws.sync_points.prepare_full_sync()
    before = dict(ws.records.record_groups)
    ws.records.kept_record_groups.clear()
    ws.records.begin_full_sync_run(CONNECTOR_ID)
    try:
        await ws.sync()
    finally:
        if ws.connector.full_sync_coverage().complete:
            for group_id, group in before.items():
                if ws.records.record_groups.get(group_id) is group and group_id not in ws.records.kept_record_groups:
                    ws.records.record_group_permissions[group_id] = []
            ws.records.unlink_missed_by_full_sync()
        ws.records.full_sync_seen = None


def _linked(ws: Harness, *mails: str) -> set[str]:
    return {m for m in mails if ws.records.permissions.get(m)}


@pytest.mark.parametrize("remembered", ["yes", "nobody", "others_by_an_earlier_version"])
@pytest.mark.parametrize("listing", ["stops_early", "delegated_admin", "row_without_address", "nobody_listed"])
async def test_a_full_sync_keeps_the_mailbox_of_who_its_listing_may_have_left_out(
    ws: Harness, listing: str, monkeypatch: pytest.MonkeyPatch, remembered: str,
) -> None:
    """Nobody but the listing leaves Bob out: Google still has the account. Also when the saved state names nobody, or
    is an earlier version's and lacks him."""
    monkeypatch.setattr("app.connectors.sources.google.gmail.team.connector._KEPT_RECORDS_PAGE", 2, raising=False)
    mails = [f"bobs-{n}" for n in range(5)]
    for mail in mails:
        ws.gmail.deliver(BOB, mail, sender=OUTSIDER)
    await ws.sync()
    for mail in mails:
        ws.records.permissions[mail] = [SimpleNamespace(email=BOB)]
    if remembered == "nobody":
        ws.sync_points.value("mailboxes")["emails"] = []
    elif remembered == "others_by_an_earlier_version":
        _saved_by_an_earlier_version(ws, ADMIN, ALICE)
    if listing == "stops_early":
        _leave_out(ws, BOB)
    elif listing == "row_without_address":
        ws.directory.directory_rows[BOB] = {"primaryEmail": ""}
    else:
        ws.directory.delegated_admin = True
        ws.directory.outside_admin_units = {BOB} if listing == "delegated_admin" else {ADMIN, ALICE, BOB}

    if remembered == "others_by_an_earlier_version":
        await ws.sync()             # a full sync coming first would drop that state, and with it what it lacks
    for _ in range(2):
        await _run_full_sync(ws)

    assert _mailbox_readers(ws, BOB) == [BOB]
    assert _linked(ws, *mails) == set(mails)
    assert {f"{BOB}:INBOX", f"{BOB}:SENT", f"{BOB}:OTHERS"} <= set(ws.records.kept_record_groups)


def _failing_mailbox_state(ws: Harness, monkeypatch: pytest.MonkeyPatch, when: Callable[[], bool]) -> None:
    save = ws.sync_points.update_sync_point

    async def update(key: str, data: dict[str, Any]) -> None:
        if key.endswith("mailboxes") and when():
            raise RuntimeError("store down")
        await save(key, data)
    monkeypatch.setattr(ws.sync_points, "update_sync_point", update)


async def _restart(ws: Harness) -> None:
    await ws.connector.cleanup()
    ws.connector = None


@pytest.mark.parametrize("restarted", [False, True])
async def test_a_full_sync_keeps_a_mailbox_whose_run_could_not_save_whom_it_listed(
    ws: Harness, monkeypatch: pytest.MonkeyPatch, *, restarted: bool,
) -> None:
    """Bob comes back to the Workspace, his earlier mail still stored. The run that writes his mailbox again fails to
    save whom it listed, and the next listing leaves him out."""
    for person, mail in ((ALICE, "alices"), (BOB, "bobs")):
        ws.gmail.deliver(person, mail, sender=OUTSIDER)
    await ws.sync()
    bob = ws.directory.users.pop(BOB)
    await ws.sync()
    assert (_mailbox_readers(ws, BOB), BOB in ws.sync_points.value("mailboxes")["emails"]) == ([], False)
    ws.directory.users[BOB] = bob
    with monkeypatch.context() as failing:
        _failing_mailbox_state(ws, failing, lambda: bool(_mailbox_readers(ws, BOB)))
        with pytest.raises(RuntimeError, match="store down"):
            await ws.sync()
    ws.records.permissions.update({"alices": [SimpleNamespace(email=ALICE)], "bobs": [SimpleNamespace(email=BOB)]})
    _leave_out(ws, ALICE, BOB)
    if restarted:
        await _restart(ws)

    await _run_full_sync(ws)

    assert (_mailbox_readers(ws, ALICE), _mailbox_readers(ws, BOB)) == ([ALICE], [BOB])
    assert _linked(ws, "alices", "bobs") == {"alices", "bobs"}


async def test_no_mailbox_is_written_before_its_owner_is_remembered(ws: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    bob = ws.directory.users.pop(BOB)
    await ws.sync()
    ws.directory.users[BOB] = bob
    with monkeypatch.context() as failing:
        _failing_mailbox_state(ws, failing, lambda: True)
        with pytest.raises(RuntimeError, match="store down"):
            await ws.sync()
    assert not [g for g in ws.records.record_groups if BOB in g]


async def test_remembering_a_new_mailbox_ahead_keeps_what_was_saved(ws: Harness) -> None:
    """Bob is left out while Carol is new: the first write of the run still names him, with his account, and where the
    look-ups go on."""
    carol = "carol@example.com"
    await ws.sync()
    state = ws.sync_points.value("mailboxes")
    state["lookedUpTo"] = ALICE
    accounts = set(state["accounts"])
    ws.directory.add_user(carol)
    ws.gmail.add_mailbox(carol)
    _leave_out(ws, BOB)
    ws.sync_points.writes.clear()

    await ws.sync()

    ahead = next(data for key, data in ws.sync_points.writes if key.endswith("mailboxes"))
    assert ahead["emails"] == sorted([ADMIN, ALICE, BOB, carol])
    assert set(ahead["accounts"]) == accounts | {f"{ws.directory.users[carol].user_id} {carol}"}
    assert (ahead["keepOnFullSync"], ahead["lookedUpTo"]) == (True, ALICE)


@pytest.mark.parametrize("listing", ["complete", "cut"])
async def test_somebody_remembered_whose_mailbox_was_never_written_gets_none_when_they_leave(ws: Harness, listing: str) -> None:
    write = ws.records.on_new_record_groups

    async def fails_for_bob(groups: list[Any], **kw: object) -> None:
        if any(BOB in group.external_group_id for group, _ in groups):
            raise RuntimeError("store down")
        await write(groups, **kw)
    ws.records.on_new_record_groups = fails_for_bob
    with pytest.raises(GmailSyncIncomplete):
        await ws.sync()
    ws.records.on_new_record_groups = write
    assert BOB in ws.sync_points.value("mailboxes")["emails"]
    if listing == "cut":
        _leave_out(ws, BOB)
        await _run_full_sync(ws)            # still there: remembered, with nothing stored to keep
        assert not [g for g in {*ws.records.record_groups, *ws.records.kept_record_groups} if BOB in g]
    del ws.directory.users[BOB]

    await ws.sync()

    assert not [g for g in ws.records.record_groups if BOB in g]
    assert BOB not in ws.sync_points.value("mailboxes")["emails"]


def _saved_by_an_earlier_version(ws: Harness, *emails: str) -> dict[str, Any]:
    """The whole state as v1.3.0 writes it: the addresses, without accounts or the mark that a full sync keeps it."""
    state = ws.sync_points.value("mailboxes")
    state.clear()
    state["emails"] = sorted(emails)
    return state


@pytest.mark.parametrize("address", ["bobs", "passed_to_another_account"])
async def test_who_left_before_an_earlier_version_saved_its_state_gets_no_grant_back(ws: Harness, address: str) -> None:
    """Their mail stays stored until a complete listing, and stays unreadable."""
    ws.gmail.deliver(BOB, "bobs", sender=OUTSIDER)
    await ws.sync()
    bob = ws.directory.users.pop(BOB)
    await ws.sync()
    assert _mailbox_readers(ws, BOB) == []
    holder = f"{BOB}#{bob.user_id}"
    if address == "passed_to_another_account":
        ws.directory.users[BOB] = bob
        ws.records.reuse_address(CONNECTOR_ID, BOB, bob.user_id)
        ws.gmail.add_mailbox(BOB)
        await ws.sync()
        assert (_mailbox_readers(ws, BOB), _mailbox_readers(ws, holder)) == ([], [BOB])
    _saved_by_an_earlier_version(ws, ADMIN, ALICE)
    _leave_out(ws, BOB)

    await ws.sync()
    for _ in range(2):
        await _run_full_sync(ws)

    assert BOB in ws.sync_points.value("mailboxes")["emails"]
    assert _mailbox_readers(ws, BOB) == []
    if address == "passed_to_another_account":
        assert [(p.email, p.external_id) for p in ws.records.record_group_permissions[f"mailbox:{holder}"]] == [(BOB, bob.user_id)]


async def test_who_left_unnoticed_by_an_earlier_version_loses_the_grant_on_a_complete_listing(ws: Harness) -> None:
    """Its state lacks Bob, whose mailbox still has his grant, and Alice, whose address now belongs to another account."""
    await ws.sync()
    alice = ws.directory.users[ALICE].user_id
    ws.records.reuse_address(CONNECTOR_ID, ALICE, alice)
    await ws.sync()
    _saved_by_an_earlier_version(ws, ADMIN)
    bob = ws.directory.users.pop(BOB)

    await ws.sync()

    assert _mailbox_readers(ws, BOB) == []
    assert _mailbox_readers(ws, ADMIN) == [ADMIN]
    assert [(p.email, p.external_id) for p in ws.records.record_group_permissions[f"mailbox:{ALICE}#{alice}"]] == [(ALICE, alice)]
    assert ws.sync_points.value("mailboxes")["emails"] == sorted([ADMIN, ALICE])
    ws.directory.users[BOB] = bob
    await ws.sync()
    assert _mailbox_readers(ws, BOB) == [BOB]


@pytest.mark.parametrize("remembered", [True, False])
@pytest.mark.parametrize("change", ["suspended", "another_primary_address"])
async def test_who_changed_is_treated_alike_whether_an_earlier_version_remembered_them(
    ws: Harness, change: str, *, remembered: bool,
) -> None:
    await ws.sync()
    _saved_by_an_earlier_version(ws, ADMIN, ALICE, *([BOB] if remembered else []))
    renamed = "robert@example.com"
    if change == "suspended":
        ws.directory.users[BOB].suspended = True
    else:
        account = ws.directory.users.pop(BOB)
        account.email = renamed
        ws.directory.users[renamed] = account
        ws.gmail.add_mailbox(renamed)

    await ws.sync()

    assert _mailbox_readers(ws, BOB) == []
    listed = BOB if change == "suspended" else renamed
    assert ws.sync_points.value("mailboxes")["emails"] == sorted([ADMIN, ALICE, listed])
    if change == "suspended":
        ws.directory.users[BOB].suspended = False
        await ws.sync()
    assert _mailbox_readers(ws, listed) == [listed]


async def test_a_complete_listing_ends_remembered_grants_though_the_stored_mailboxes_cannot_be_read(
    ws: Harness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Alice is remembered and Bob is not. Both leave: Alice loses her grant at once, Bob on the run that can read."""
    await ws.sync()
    _saved_by_an_earlier_version(ws, ADMIN, ALICE)
    del ws.directory.users[ALICE], ws.directory.users[BOB]

    async def fails(*_args: object, **_kwargs: object) -> list[Any]:
        raise RuntimeError("store down")
    with monkeypatch.context() as failing:
        failing.setattr(ws.records, "get_nodes_by_filters", fails)
        with pytest.raises(GmailSyncIncomplete):
            await ws.sync()
    assert (_mailbox_readers(ws, ALICE), _mailbox_readers(ws, BOB)) == ([], [BOB])
    assert not ws.sync_points.value("mailboxes")["keepOnFullSync"]

    await ws.sync()

    assert (_mailbox_readers(ws, ALICE), _mailbox_readers(ws, BOB)) == ([], [])
    state = ws.sync_points.value("mailboxes")
    assert (state["emails"], state["keepOnFullSync"]) == ([ADMIN], True)


async def test_a_remembered_address_with_capitals_loses_its_grant_on_leaving(ws: Harness) -> None:
    dana = "Dana.D@Example.com"
    ws.directory.add_user(dana)
    ws.gmail.add_mailbox(dana)
    await ws.sync()
    assert _mailbox_readers(ws, dana) == [dana]
    del ws.directory.users[dana]

    await ws.sync()

    assert _mailbox_readers(ws, dana) == []
    assert f"mailbox:{dana.lower()}" not in ws.records.record_groups


async def test_an_earlier_versions_state_stays_as_it_is_until_the_stored_mailboxes_are_read(
    ws: Harness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await ws.sync()
    _saved_by_an_earlier_version(ws, ADMIN, ALICE)
    _leave_out(ws, BOB)

    async def fails(*_args: object, **_kwargs: object) -> list[Any]:
        raise RuntimeError("store down")
    with monkeypatch.context() as failing:
        failing.setattr(ws.records, "get_nodes_by_filters", fails)
        with pytest.raises(GmailSyncIncomplete):
            await ws.sync()
        assert ws.sync_points.value("mailboxes") == {"emails": sorted([ADMIN, ALICE])}
        with pytest.raises(GmailSyncIncomplete):
            await _run_full_sync(ws)
        assert not ws.sync_points.value("mailboxes")
        assert _mailbox_readers(ws, BOB) == [BOB]

    await _run_full_sync(ws)

    assert BOB in ws.sync_points.value("mailboxes")["emails"]
    assert _mailbox_readers(ws, BOB) == [BOB]


async def test_a_full_sync_on_a_cut_listing_still_ends_the_access_google_confirms_as_gone(ws: Harness) -> None:
    """Bob's account is deleted and Alice's is only left out. Bob loses his grant and his mail its links in the same run."""
    for person, mail in ((ALICE, "alices"), (BOB, "bobs")):
        ws.gmail.deliver(person, mail, sender=OUTSIDER)
    await ws.sync()
    ws.records.permissions.update({"alices": [SimpleNamespace(email=ALICE)], "bobs": [SimpleNamespace(email=BOB)]})
    _leave_out(ws, ALICE, BOB)
    del ws.directory.users[BOB]

    await _run_full_sync(ws)

    assert (_mailbox_readers(ws, ALICE), _mailbox_readers(ws, BOB)) == ([ALICE], [])
    assert _linked(ws, "alices", "bobs") == {"alices"}
    await _run_full_sync(ws)            # Bob is remembered no more, so nothing of his is kept either
    assert not [g for g in ws.records.kept_record_groups if BOB in g]


@pytest.mark.parametrize("lookup", ["found", "failed"])
async def test_a_full_sync_whose_listing_is_empty_still_looks_up_the_accounts_it_knows(
    ws: Harness, backoff_sleeps: list[float], lookup: str,
) -> None:
    """Bob's account is deleted. He loses his grant and his mail its links when the look-up says so; a look-up that fails
    like the listing keeps everyone."""
    for person, mail in ((ALICE, "alices"), (BOB, "bobs")):
        ws.gmail.deliver(person, mail, sender=OUTSIDER)
    await ws.sync()
    ws.records.permissions.update({"alices": [SimpleNamespace(email=ALICE)], "bobs": [SimpleNamespace(email=BOB)]})
    bob = ws.directory.users.pop(BOB).user_id
    _leave_out(ws, ADMIN, ALICE, BOB)
    if lookup == "failed":
        for account in (ws.directory.users[ALICE].user_id, bob):
            ws.http.fail("GET", f"/admin/directory/v1/users/{account}", 500, "backendError")

    await _run_full_sync(ws)

    assert ws.connector.synced_users == []
    left = [] if lookup == "found" else [BOB]
    assert (_mailbox_readers(ws, ALICE), _mailbox_readers(ws, BOB)) == ([ALICE], left)
    assert _linked(ws, "alices", "bobs") == {"alices", *(["bobs"] if left else [])}


async def test_a_full_sync_that_cannot_read_what_to_keep_unlinks_nothing(ws: Harness) -> None:
    await ws.sync()
    _leave_out(ws, BOB)

    async def fails(*_args: object, **_kwargs: object) -> list[Any]:
        raise RuntimeError("store down")
    ws.records.get_records_in_record_group = fails

    with pytest.raises(GmailSyncIncomplete):
        await _run_full_sync(ws)

    assert not ws.connector.full_sync_coverage().complete
    assert _mailbox_readers(ws, BOB) == [BOB]


async def test_an_address_whose_holder_cannot_be_read_does_not_stop_the_others(ws: Harness) -> None:
    await ws.sync()
    connector = await ws.connector_()
    for person in (ALICE, BOB):
        ws.records.reuse_address(CONNECTOR_ID, person, "earlier")
    await ws.sync()
    for person in (ALICE, BOB):
        ws.records.reuse_address(CONNECTOR_ID, person, ws.directory.users[person].user_id)
    ws.records.deleted_groups.clear()
    key = connector._mailbox_record_group_id

    async def fails_for_alice(email: str) -> str:
        if email == ALICE:
            raise RuntimeError("state unreadable")
        return await key(email)
    connector._mailbox_record_group_id = fails_for_alice

    with pytest.raises(GmailSyncIncomplete):
        await ws.sync()

    assert f"mailbox:{BOB}#earlier" in ws.records.deleted_groups
    assert not [g for g in ws.records.deleted_groups if ALICE in g]


async def test_while_grants_are_not_written_the_address_group_goes_at_once(ws: Harness) -> None:
    """Without a licence, taking the grants off the address's own group would be skipped, so it does not wait."""
    ws.gmail.deliver(ALICE, "old-mail", sender=OUTSIDER)
    await ws.sync()
    ws.records.reuse_address(CONNECTOR_ID, ALICE, ws.directory.users[ALICE].user_id)

    async def skips(_connector_id: str) -> bool:
        return True
    ws.records.skips_permission_writes = skips

    await ws.sync()

    assert ws.records.deleted_groups == [f"mailbox:{ALICE}"]


@pytest.mark.parametrize("delegated_admin", [False, True])
async def test_a_listing_that_hands_an_address_on_keys_the_new_accounts_mailbox_before_granting_it(
    ws: Harness, delegated_admin: bool,
) -> None:
    """Inside a full sync run the listing's change of hands is judged once the listing is done. It is judged before the
    mailbox keys are read, so the new account's owner grant never lands on the group that holds the earlier account's
    mail, even when that group cannot be removed this run. Also for a delegated admin's listing, which is cut: the grant
    write judges it all the same, so the keys must be read after that judgement, not before it."""
    from app.connectors.core.base.data_processor.source_accounts import (
        _bucket,
        source_accounts_key,
    )
    from app.connectors.core.sync.full_sync_coverage import FullSyncSeen
    from app.connectors.core.sync.run_context import reset_run_sync_id, set_run_sync_id

    first = "aaron@example.com"         # listed before everyone: no other mailbox's grant write judges the address first
    ws.directory.add_user(first)
    ws.gmail.add_mailbox(first)
    ws.gmail.deliver(first, "old-mail", sender=OUTSIDER)
    await ws.sync()
    new_id = ws.directory.users[first].user_id
    accounts = ws.records.source_accounts(CONNECTOR_ID)
    accounts.config_service.values[source_accounts_key(CONNECTOR_ID, _bucket(first))] = {
        "linked": {first: "directory-id-of-the-earlier-account"}}
    accounts.config_service.values[source_accounts_key(CONNECTOR_ID)] = {"seeded": True, "version": "v1"}
    accounts._read.clear()
    accounts.loaded, accounts.loaded_at = False, 0.0
    ws.records.record_group_permissions[f"mailbox:{first}"] = []          # the earlier account's grant
    ws.gmail.add_mailbox(first)                                             # the new account's own, new mailbox

    ws.directory.delegated_admin = delegated_admin
    ws.records._full_sync_run = lambda _connector_id: FullSyncSeen()
    linked, grouped = ws.records.on_new_app_users, ws.records.on_new_record_groups

    async def check_then_link(users: list[Any]) -> None:
        assert await accounts.before_link(users)      # as the processor: the check runs before anyone is linked
        await linked(users)

    async def settle_then_write(groups: list[Any], **kwargs: object) -> None:
        await accounts.settle()                       # as the processor's grant fence, before any grant is written
        await grouped(groups, **kwargs)

    async def refuse(external_group_id: str, connector_id: str, **_: object) -> bool:
        return False

    ws.records.on_new_app_users = check_then_link
    ws.records.on_new_record_groups = settle_then_write
    ws.records.on_record_group_deleted = refuse
    token = set_run_sync_id("full-1")
    try:
        with pytest.raises(GmailSyncIncomplete):      # the earlier account's mailbox could not be removed
            await ws.sync()
    finally:
        reset_run_sync_id(token)

    assert accounts.holder_ids(first) == {new_id}
    assert all(p.email != first for p in ws.records.record_group_permissions.get(f"mailbox:{first}", []))
    assert [(p.email, p.external_id, p.type) for p in ws.records.record_group_permissions[f"mailbox:{first}#{new_id}"]] == [
        (first, new_id, PermissionType.OWNER)
    ]


async def test_a_user_the_service_account_may_not_impersonate_does_not_stop_the_others(ws: Harness) -> None:
    ws.gmail.deliver(ALICE, "a-1", sender=OUTSIDER)
    ws.gmail.deliver(BOB, "b-1", sender=OUTSIDER)
    ws.http.refused_subjects.add(BOB)

    # Alice's mailbox syncs; the run itself does not claim success while Bob's could not be read.
    with pytest.raises(GmailSyncIncomplete):
        await ws.sync()

    assert ws.mail_ids() == {"a-1"}
    assert ws.checkpoint(ALICE) is not None
    assert ws.checkpoint(BOB) is None


async def test_full_sync_reads_every_thread_page_per_user(ws: Harness) -> None:
    for n in range(5):
        ws.gmail.deliver(ALICE, f"a{n}", sender=OUTSIDER, date_ms=1_700_000_000_000 + n)

    await ws.sync()

    assert ws.mail_ids() == {f"a{n}" for n in range(5)}
    assert len(ws.http.calls("GET", "/gmail/v1/users/alice@example.com/threads")) == 3


async def test_a_full_sync_that_fails_partway_is_completed_on_the_next_run(ws: Harness) -> None:
    for n in range(5):
        ws.gmail.deliver(ALICE, f"a{n}", sender=OUTSIDER, date_ms=1_700_000_000_000 + n)
    ws.http.fail("GET", "/gmail/v1/users/alice@example.com/threads", 500, "backendError", when=lambda r: r.query.get("pageToken") == "4")

    with pytest.raises(GmailSyncIncomplete):
        await ws.sync()
    ws.http.clear_faults()
    await ws.sync()

    assert ws.mail_ids() == {f"a{n}" for n in range(5)}


# --- change tracking ----------------------------------------------------------


async def test_incremental_sync_applies_new_trashed_and_deleted_mail_per_user(ws: Harness) -> None:
    ws.gmail.deliver(ALICE, "a-keep", sender=OUTSIDER)
    ws.gmail.deliver(ALICE, "a-trash", sender=OUTSIDER, attachments=[("x.txt", "text/plain", b"x")])
    ws.gmail.deliver(BOB, "b-delete", sender=OUTSIDER)
    await ws.sync()
    alice_before = ws.checkpoint(ALICE)

    ws.gmail.trash(ALICE, "a-trash")
    ws.gmail.delete(BOB, "b-delete")
    ws.gmail.deliver(ALICE, "a-reply", thread_id="a-keep", sender=f"Alice <{ALICE}>", date_ms=1_800_000_000_000)
    ws.gmail.deliver(BOB, "b-new", sender=OUTSIDER)
    await ws.sync()

    assert ws.mail_ids() == {"a-keep", "a-reply", "b-new"}
    assert "a-trash~1" not in ws.records.records
    assert ws.access("b-new") == []
    assert (ws.records.records["a-keep"].id, ws.records.records["a-reply"].id) in {(f, t) for f, t, _ in ws.records.relations}
    assert int(ws.checkpoint(ALICE)) > int(alice_before)


async def test_an_expired_history_id_falls_back_to_a_full_sync(ws: Harness) -> None:
    ws.gmail.deliver(ALICE, "early", sender=OUTSIDER)
    await ws.sync()
    ws.gmail.deliver(ALICE, "in-the-gap", sender=OUTSIDER)
    ws.gmail.expire_history_before_now(ALICE)

    await ws.sync()

    assert ws.mail_ids() == {"early", "in-the-gap"}
    assert ws.checkpoint(ALICE) == str(ws.gmail.current_history_id(ALICE))


async def test_a_failed_history_read_keeps_the_history_id_and_recovers_next_run(ws: Harness, backoff_sleeps: list[float]) -> None:
    await ws.sync()
    checkpoint = ws.checkpoint(ALICE)
    ws.gmail.deliver(ALICE, "during-outage", sender=OUTSIDER)
    ws.gmail.deliver(BOB, "bob-unaffected", sender=OUTSIDER)
    ws.http.fail("GET", "/gmail/v1/users/alice@example.com/history", 500, "backendError")

    with pytest.raises(GmailSyncIncomplete):
        await ws.sync()
    assert len(backoff_sleeps) >= 3
    assert ws.checkpoint(ALICE) == checkpoint
    assert "during-outage" not in ws.mail_ids()
    assert "bob-unaffected" in ws.mail_ids()

    ws.http.clear_faults()
    await ws.sync()
    assert "during-outage" in ws.mail_ids()


async def test_history_quota_errors_are_retried_with_backoff(ws: Harness, backoff_sleeps: list[float]) -> None:
    await ws.sync()
    ws.gmail.deliver(ALICE, "a-new", sender=OUTSIDER)
    ws.http.fail("GET", "/gmail/v1/users/alice@example.com/history", 429, "rateLimitExceeded", times=2)

    await ws.sync()

    assert "a-new" in ws.mail_ids()
    assert len(backoff_sleeps) == 2


async def test_a_database_failure_saving_new_mail_keeps_the_history_id(ws: Harness) -> None:
    await ws.sync()
    checkpoint = ws.checkpoint(ALICE)
    ws.gmail.deliver(ALICE, "unsaved", sender=OUTSIDER)
    ws.records.fail_writes_for.add("unsaved")

    with pytest.raises(GmailSyncIncomplete):
        await ws.sync()

    assert ws.checkpoint(ALICE) == checkpoint


# --- streaming ----------------------------------------------------------------


async def _body(response: StreamingResponse) -> bytes:
    return b"".join([c if isinstance(c, bytes) else c.encode() async for c in response.body_iterator])


async def test_streaming_reads_as_a_user_who_has_the_mail(ws: Harness) -> None:
    ws.gmail.deliver(BOB, "b-1", sender=OUTSIDER, body="<p>Contract terms</p>", attachments=[("terms.txt", "text/plain", b"terms")])
    await ws.sync()
    connector = await ws.connector_()
    ws.http.requests.clear()

    mail_body = await _body(await connector.stream_record(ws.records.records["b-1"]))
    attachment = await _body(await connector.stream_record(ws.records.records["b-1~1"]))

    assert b"Contract terms" in mail_body
    assert attachment == b"terms"
    assert {r.identity for r in ws.http.requests} == {BOB}


async def test_streaming_a_plain_text_mail_keeps_its_whole_text(ws: Harness) -> None:
    ws.gmail.deliver(BOB, "b-1", sender=OUTSIDER, body_mime="text/plain",
                     body="Ask Dana <dana@example.com> & co.\r\nDate: Friday\r\n\r\nSee <https://example.com/a>\r\n")
    await ws.sync()
    connector = await ws.connector_()

    response = await connector.stream_record(ws.records.records["b-1"])

    assert response.media_type == "text/html"
    assert (await _body(response)).decode() == (
        "<p>Ask Dana &lt;dana@example.com&gt; &amp; co.<br/>Date: Friday</p>"
        "<p>See &lt;https://example.com/a&gt;<br/></p>"
    )


async def test_streaming_for_an_unknown_user_is_refused(ws: Harness) -> None:
    ws.gmail.deliver(BOB, "b-1", sender=OUTSIDER)
    await ws.sync()
    connector = await ws.connector_()

    with pytest.raises(Exception) as raised:
        await connector.stream_record(ws.records.records["b-1"], user_id="no-such-user")

    assert getattr(raised.value, "status_code", None) == 403


async def test_reindex_checks_mail_as_its_owner_and_republishes_it(ws: Harness) -> None:
    ws.gmail.deliver(BOB, "b-1", sender=OUTSIDER)
    await ws.sync()
    connector = await ws.connector_()

    await connector.reindex_records([ws.records.records["b-1"]])

    assert [r.external_record_id for r in ws.records.reindexed] == ["b-1"]
