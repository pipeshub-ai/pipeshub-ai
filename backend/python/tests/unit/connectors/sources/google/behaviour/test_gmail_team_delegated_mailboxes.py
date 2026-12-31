"""Gmail mail delegation: a mailbox shared with delegates (a helpdesk@ account) is synced and granted to them."""

from unittest.mock import AsyncMock

import pytest
from test_gmail_team_sync_behaviour import (
    ALICE,
    BOB,
    CONNECTOR_ID,
    OUTSIDER,
    Harness,
    _body,
    _deleting_records_with_their_mailbox,
    ws,  # noqa: F401
)

from app.config.constants.arangodb import AccessRule, PermissionModel
from app.connectors.sources.google.common.gmail_sync_health import GmailSyncIncomplete
from app.models.entities import AppUser
from app.models.permission import EntityType, PermissionType

HELPDESK = "helpdesk@example.com"
MAILBOX = f"mailbox:{HELPDESK}"


def _helpdesk(ws: Harness, **delegates: str) -> None:  # noqa: F811
    """helpdesk@ is a Workspace account with no PipesHub account, delegated as given (address -> status)."""
    ws.directory.add_user(HELPDESK)
    ws.gmail.add_mailbox(HELPDESK).delegates.update(delegates)
    ws.gmail.deliver(HELPDESK, "h-1", sender=OUTSIDER, body="<p>Ticket 42</p>")


def _audience(ws: Harness) -> set[tuple[str, PermissionType]]:  # noqa: F811
    return {(p.email or p.external_id, p.type) for p in ws.records.record_group_permissions[MAILBOX]}


async def test_a_delegated_mailbox_is_synced_and_granted_to_its_accepted_delegates(ws: Harness) -> None:  # noqa: F811
    _helpdesk(ws, **{ALICE: "accepted", BOB: "pending", "x@elsewhere.com": "accepted"})

    await ws.sync()

    assert "h-1" in ws.mail_ids()  # synced though helpdesk@ has no PipesHub account
    assert _audience(ws) == {(HELPDESK, PermissionType.OWNER), (ALICE, PermissionType.READ)}
    # Each grant names the account: one with only the address reaches nobody once the address was another account's.
    assert {p.external_id for p in ws.records.record_group_permissions[MAILBOX]} == {
        ws.directory.users[HELPDESK].user_id, ws.directory.users[ALICE].user_id}


async def test_a_mailbox_nobody_is_delegated_and_without_a_pipeshub_account_is_not_synced(ws: Harness) -> None:  # noqa: F811
    _helpdesk(ws, **{BOB: "pending"})

    await ws.sync()

    assert "h-1" not in ws.mail_ids()
    assert _audience(ws) == {(HELPDESK, PermissionType.OWNER)}


async def test_a_mailbox_none_of_whose_delegates_uses_pipeshub_is_not_synced(ws: Harness) -> None:  # noqa: F811
    ws.directory.add_user("carol@example.com")  # in the Workspace, not in PipesHub
    _helpdesk(ws, **{"carol@example.com": "accepted"})

    await ws.sync()

    assert "h-1" not in ws.mail_ids()
    # Her grant is written all the same, so she can read the mailbox from the first sync after she joins.
    assert _audience(ws) == {(HELPDESK, PermissionType.OWNER), ("carol@example.com", PermissionType.READ)}


async def test_a_removed_delegate_loses_the_mailbox(ws: Harness) -> None:  # noqa: F811
    _helpdesk(ws, **{ALICE: "accepted", BOB: "accepted"})
    await ws.sync()
    del ws.gmail.mailboxes[HELPDESK].delegates[ALICE]

    await ws.sync()

    assert _audience(ws) == {(HELPDESK, PermissionType.OWNER), (BOB, PermissionType.READ)}


async def test_a_group_delegate_gets_a_group_grant(ws: Harness) -> None:  # noqa: F811
    ws.directory.add_group("support@example.com", [ALICE, BOB])
    _helpdesk(ws, **{"Support@example.com": "accepted"})

    await ws.sync()

    grants = ws.records.record_group_permissions[MAILBOX]
    assert [(p.external_id, p.entity_type) for p in grants if p.type == PermissionType.READ] == [
        ("support@example.com", EntityType.GROUP)
    ]
    assert "h-1" in ws.mail_ids()


def _link_a_drive_file(ws: Harness, owner: str, message_id: str) -> str:  # noqa: F811
    """A mail with one attached file (``<message>~1``) and a link to a file in the owner's Drive, whose record it names."""
    user = ws.directory.users[owner]
    ws.directory.add_item("plan", "plan.txt", parent=user.root_id, owner=owner)
    ws.gmail.deliver(owner, message_id, sender=OUTSIDER, attachments=[("notes.txt", "text/plain", b"notes")],
                     body="<a href='https://drive.google.com/file/d/plan/view?usp=drive_web'>plan</a>")
    return f"gdrive:{user.user_id}:plan"


def _own_access(ws: Harness, external_id: str) -> tuple[AccessRule, list[tuple[str, PermissionType]]]:  # noqa: F811
    return ws.records.records[external_id].access_rule, ws.access(external_id)


async def test_a_drive_file_linked_in_the_mail_stays_with_the_mailboxs_owner(ws: Harness) -> None:  # noqa: F811
    """Google gives a delegate the mail and its attached files, not the owner's Drive."""
    _helpdesk(ws, **{ALICE: "accepted"})
    plan = _link_a_drive_file(ws, HELPDESK, "h-2")

    await ws.sync()

    assert _own_access(ws, plan) == (AccessRule.PARENT_AND_GRANT, [(HELPDESK, PermissionType.OWNER)])
    assert ws.records.permissions[plan][0].external_id == ws.directory.users[HELPDESK].user_id
    assert _own_access(ws, "h-2") == _own_access(ws, "h-2~1") == (AccessRule.OPEN, [])
    # A group read as a whole would open the file all the same. Nobody else reads Bob's mailbox.
    assert ws.records.record_groups[MAILBOX].permission_model is None
    assert ws.records.record_groups[f"mailbox:{BOB}"].permission_model == PermissionModel.RECORD_GROUP_LEVEL


async def test_drive_files_stored_open_are_closed_before_the_first_delegate_is_let_in(ws: Harness) -> None:  # noqa: F811
    plan = _link_a_drive_file(ws, ALICE, "a-1")
    await ws.sync()
    ws.records.records[plan].access_rule, ws.records.permissions[plan] = AccessRule.OPEN, []    # as stored before
    ws.gmail.mailboxes[ALICE].delegates[BOB] = "accepted"
    ws.records.fail_writes_for.add(plan)

    with pytest.raises(GmailSyncIncomplete):
        await ws.sync()

    def readers() -> set[str]:
        return {p.email for p in ws.records.record_group_permissions[f"mailbox:{ALICE}"]}

    assert readers() == {ALICE}
    assert ws.records.record_groups[f"mailbox:{ALICE}"].permission_model is None    # who is stored there is not read
    ws.records.fail_writes_for.clear()

    await ws.sync()

    assert readers() == {ALICE, BOB}
    assert _own_access(ws, plan) == (AccessRule.PARENT_AND_GRANT, [(ALICE, PermissionType.OWNER)])
    assert _own_access(ws, "a-1~1") == (AccessRule.OPEN, [])


@pytest.mark.parametrize("skipped", [[True], [False, True]], ids=["from-the-start", "part-way"])
async def test_drive_files_are_closed_later_when_grants_could_not_be_written(
    ws: Harness, monkeypatch: pytest.MonkeyPatch, skipped: list[bool],  # noqa: F811
) -> None:
    """Skipped writes leave the files as stored: the mailbox does not count as done."""
    plan = _link_a_drive_file(ws, ALICE, "a-1")
    await ws.sync()
    ws.records.records[plan].access_rule, ws.records.permissions[plan] = AccessRule.OPEN, []
    alice, connector = ws.directory.users[ALICE], await ws.connector_()
    user = AppUser(app_name=connector.connector_name, connector_id=CONNECTOR_ID, source_user_id=alice.user_id,
                   email=ALICE, full_name="Alice")
    with monkeypatch.context() as skipping:
        skipping.setattr(ws.records, "skips_permission_writes", AsyncMock(side_effect=skipped))
        skipping.setattr(ws.records, "on_updated_record_permissions", AsyncMock())
        await connector._keep_drive_files_to_owner(user)
    assert _own_access(ws, plan) == (AccessRule.OPEN, [])

    await connector._keep_drive_files_to_owner(user)

    assert _own_access(ws, plan) == (AccessRule.PARENT_AND_GRANT, [(ALICE, PermissionType.OWNER)])


async def test_a_drive_file_stored_open_keeps_its_owner_when_the_mail_changes_folder(ws: Harness) -> None:  # noqa: F811
    plan = _link_a_drive_file(ws, ALICE, "a-1")
    await ws.sync()
    ws.records.records[plan].access_rule, ws.records.permissions[plan] = AccessRule.OPEN, []
    ws.gmail.add_labels(ALICE, "a-1", "SENT")

    await ws.sync()

    assert ws.records.records["a-1"].external_record_group_id == f"{ALICE}:SENT"
    assert _own_access(ws, plan) == (AccessRule.PARENT_AND_GRANT, [(ALICE, PermissionType.OWNER)])


@pytest.mark.parametrize(("status", "reason"), [(500, "backendError"), (403, "dailyLimitExceeded")])
async def test_unreadable_delegates_keep_the_stored_access_and_fail_the_run(
    ws: Harness, backoff_sleeps: list[float], status: int, reason: str,  # noqa: F811
) -> None:
    _helpdesk(ws, **{ALICE: "accepted"})
    await ws.sync()
    ws.http.fail("GET", f"/gmail/v1/users/{HELPDESK}/settings/delegates", status, reason)

    with pytest.raises(GmailSyncIncomplete):
        await ws.sync()

    assert _audience(ws) == {(HELPDESK, PermissionType.OWNER), (ALICE, PermissionType.READ)}
    assert not (await ws.connector_()).full_sync_coverage().complete  # a full sync removes nothing

    ws.http.clear_faults()
    ws.gmail.mailboxes[HELPDESK].delegates = {BOB: "accepted"}
    await ws.sync()

    assert _audience(ws) == {(HELPDESK, PermissionType.OWNER), (BOB, PermissionType.READ)}
    assert (await ws.connector_()).full_sync_coverage().complete


@pytest.mark.parametrize(("status", "reason"), [(400, "failedPrecondition"), (403, "forbidden")])
async def test_where_google_refuses_to_list_the_delegates_only_the_owner_reads(ws: Harness, status: int, reason: str) -> None:  # noqa: F811
    """An admin can turn mail delegation off. Google does not say what the API answers then: a refusal closes the
    mailbox to its delegates, and is no failure that every later run would repeat."""
    _helpdesk(ws, **{ALICE: "accepted"})
    await ws.sync()
    ws.http.fail("GET", f"/gmail/v1/users/{HELPDESK}/settings/delegates", status, reason)

    await ws.sync()

    assert _audience(ws) == {(HELPDESK, PermissionType.OWNER)}
    assert (await ws.connector_()).full_sync_coverage().complete


async def test_a_workspace_account_without_gmail_is_no_news(ws: Harness) -> None:  # noqa: F811
    """Delegates are asked for every account, so also for those that have no Gmail and nobody uses with PipesHub."""
    ws.directory.add_user("scanner@example.com")
    notices: list[dict[str, object]] = []

    async def notify(**notice: object) -> None:
        notices.append(notice)

    (await ws.connector_()).notify = notify

    await ws.sync()

    assert notices == []
    assert (await ws.connector_()).full_sync_coverage().complete


async def test_the_mailboxes_filter_leaves_a_mailbox_out_with_no_access(ws: Harness) -> None:  # noqa: F811
    _helpdesk(ws, **{ALICE: "accepted"})
    ws.gmail.deliver(BOB, "b-1", sender=OUTSIDER)
    ws.config["filters"] = {"sync": {"values": {"users": {"operator": "in", "type": "list", "value": [HELPDESK.upper()]}}}}

    await ws.sync()

    assert "h-1" in ws.mail_ids() and "b-1" not in ws.mail_ids()
    assert ws.records.record_group_permissions[f"mailbox:{BOB}"] == []
    assert not ws.http.calls("GET", f"/gmail/v1/users/{BOB}/settings/delegates")


@pytest.mark.parametrize("full", [False, True])
async def test_the_mailboxes_filter_closes_a_mailbox_whose_owner_a_cut_listing_leaves_out(ws: Harness, *, full: bool) -> None:  # noqa: F811
    _helpdesk(ws, **{ALICE: "accepted"})
    await ws.sync()
    assert ALICE in {p.email for p in ws.records.record_group_permissions[f"mailbox:{HELPDESK}"]}

    ws.config["filters"] = {"sync": {"values": {"users": {"operator": "in", "type": "list", "value": [BOB]}}}}
    ws.directory.cut_user_listing, ws.directory.user_listing_stops_early = {HELPDESK}, True
    if full:
        ws.sync_points.prepare_full_sync()
    await ws.sync()

    assert ws.records.record_group_permissions[f"mailbox:{HELPDESK}"] == []
    assert HELPDESK in ws.sync_points.value("mailboxes")["emails"]


async def test_the_mailboxes_filter_lists_the_directory_and_finds_by_the_start_of_address_or_name(ws: Harness) -> None:  # noqa: F811
    ws.directory.add_user(HELPDESK, "IT Support")
    ws.directory.add_user("jstout@example.com", "Jessica Stout")
    ws.directory.add_user("jessica.may@example.com", "Jessica May")
    connector = await ws.connector_()

    async def found(search: str) -> list[str]:
        answer = await connector.get_filter_options("users", search=search)
        assert answer.success
        return [option.id for option in answer.options]

    assert await found("help") == await found("Supp") == [HELPDESK]
    assert await found("jess") == ["jessica.may@example.com", "jstout@example.com"]
    assert await found("jessica st") == await found("Stout Jess") == ["jstout@example.com"]
    assert await found("nobody") == []
    for n in range(100):    # a page of people with the same first name, all before the one searched for
        ws.directory.add_user(f"a{n}@example.com", "Jessica Adams")
    assert await found("jessica st") == ["jstout@example.com"]
    listed, page = [], await connector.get_filter_options("users", limit=2)
    while page.has_more:
        listed += page.options
        page = await connector.get_filter_options("users", limit=2, cursor=page.cursor)
    assert [option.id for option in listed + page.options] == sorted(ws.directory.users)


async def test_a_delegate_opens_the_mail_from_the_owners_mailbox(ws: Harness) -> None:  # noqa: F811
    _helpdesk(ws, **{ALICE: "accepted"})
    await ws.sync()
    connector = await ws.connector_()
    ws.http.requests.clear()

    body = await _body(await connector.stream_record(ws.records.records["h-1"], user_id="user-alice"))

    assert b"Ticket 42" in body
    assert {r.identity for r in ws.http.requests if "/gmail/" in r.path} == {HELPDESK}


async def test_mail_of_a_reused_delegated_address_moves_before_the_address_group_goes(ws: Harness) -> None:  # noqa: F811
    """helpdesk@ has no PipesHub account, but its mailbox is read for its delegate, so its mail still has to move."""
    _helpdesk(ws, **{ALICE: "accepted"})
    plan = _link_a_drive_file(ws, HELPDESK, "h-2")
    await ws.sync()
    new_id = ws.directory.users[HELPDESK].user_id
    ws.records.reuse_address(CONNECTOR_ID, HELPDESK, new_id)
    _deleting_records_with_their_mailbox(ws)

    await ws.sync()
    assert ws.records.deleted_groups == [] and ws.records.record_group_permissions[MAILBOX] == []
    await ws.sync()

    assert ws.records.deleted_groups == [MAILBOX]
    assert ws.records.records["h-1"].external_record_group_id == f"{HELPDESK}#{new_id}:INBOX"
    assert {p.email for p in ws.records.record_group_permissions[f"{MAILBOX}#{new_id}"]} == {HELPDESK, ALICE}
    assert _own_access(ws, plan) == (AccessRule.PARENT_AND_GRANT, [(HELPDESK, PermissionType.OWNER)])
