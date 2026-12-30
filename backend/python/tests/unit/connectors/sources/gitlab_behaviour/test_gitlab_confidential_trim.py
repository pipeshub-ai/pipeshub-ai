"""A confidential issue that may only gain grants (it names the token's own account, or a dormant holder) still loses
the grants of the members who left, one by one, and nothing else: not a current member's, not the grant the token's
id may own, not one an unread member list cannot vouch for. Trimming obeys the removal ceiling, tells the owner when
it is slow, costs no GitLab call, and fails closed on any lookup that fails."""

from __future__ import annotations

from collections import Counter
from types import SimpleNamespace

import pytest
from gitlab_server_fake import DEVELOPER, GUEST, REPORTER
from gitlab_store_fakes import user_key
from gitlab_world import ALICE, API, BOB, BOT, CAROL, DAVE, WEB, build_acme

from app.connectors.sources.gitlab import token_ids
from app.connectors.sources.gitlab.connector import GitLabSyncIncompleteError
from app.models.permission import EntityType, Permission, PermissionType

MEMBERS = r"^/api/v4/projects/(acme/web|acme%2Fweb|11)/members/all$"
ERIN, FRED = 6, 7
OWNER_STUB = Permission(email="owner@example.com", type=PermissionType.OWNER, entity_type=EntityType.USER)


def scope_to_web(harness) -> None:
    harness.set_sync_filter("project_ids", "in", ["acme/web"], "select")


def grants(db, key: str) -> set[str]:
    return {str(p.email or f"group:{p.external_id}").lower() for p in db.record_permissions.get(key, [])}


async def runs(harness, count: int) -> list:
    out = []
    for _ in range(count):
        try:
            out.append(await harness.sync())
        except GitLabSyncIncompleteError:
            out.append(harness.connectors[-1])
    return out


def issue_key(iid: int) -> str:
    return str(WEB * 1000 + iid)


def add_people(gitlab) -> None:
    gitlab.add_user(ERIN, "erin", email="erin@example.com")
    gitlab.add_user(FRED, "fred")  # no public address: a pseudo-group
    gitlab.projects[WEB].members[ERIN] = GUEST
    gitlab.projects[WEB].members[FRED] = REPORTER
    gitlab.projects[WEB].members[CAROL] = REPORTER


@pytest.fixture(params=["on_users", "on_accounts"])
def grant_node(request: pytest.FixtureRequest, db) -> None:
    """Where a grant that names a GitLab account is stored: on its user, or on the account's own node."""
    db.accounts_in_graph = request.param == "on_accounts"


async def token_ticket(harness, gitlab, db, assignees: list[int], *, scoped: bool, iid: int = 7) -> str:
    build_acme(gitlab)
    add_people(gitlab)
    if scoped:
        scope_to_web(harness)
    gitlab.add_issue(WEB, iid, "Scanner finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT,
                     assignees=assignees)
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=CAROL)
    await harness.sync()
    key = issue_key(iid)
    db.record_permissions[key].append(OWNER_STUB)  # the grant an earlier version gave the token's id
    return key


# ---- several leavers on one add-only ticket
@pytest.mark.usefixtures("grant_node")
@pytest.mark.parametrize("scoped", [True, False], ids=["filtered", "unfiltered"])
async def test_several_leavers_on_a_token_ticket_go_and_everyone_else_stays(harness, gitlab, db, scoped) -> None:
    key = await token_ticket(harness, gitlab, db, [BOB, ERIN, FRED, CAROL, DAVE], scoped=scoped)
    before = grants(db, key)
    assert {"bob@example.com", "erin@example.com", f"group:{FRED}", "carol@example.com", f"group:{DAVE}"} <= before
    del gitlab.projects[WEB].members[BOB]
    del gitlab.projects[WEB].members[ERIN]
    del gitlab.projects[WEB].members[FRED]
    await runs(harness, 3)
    after = grants(db, key)
    assert not {"bob@example.com", "erin@example.com", f"group:{FRED}"} & after, after
    assert {"carol@example.com", f"group:{DAVE}", "owner@example.com"} <= after, (before, after)


# ---- the leaver is the author; a dormant assignee
@pytest.mark.usefixtures("grant_node")
@pytest.mark.parametrize("scoped", [True, False], ids=["filtered", "unfiltered"])
async def test_a_leaving_author_loses_the_ticket_a_dormant_assignee_keeps(harness, gitlab, db, scoped) -> None:
    build_acme(gitlab)
    add_people(gitlab)
    if scoped:
        scope_to_web(harness)
    gitlab.add_issue(WEB, 3, "Erin's note", "2026-09-03T10:00:00Z", confidential=True, author=ERIN,
                     assignees=[CAROL, DAVE])
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=CAROL)
    await harness.sync()
    key = issue_key(3)
    assert {"erin@example.com", "carol@example.com", f"group:{DAVE}"} <= grants(db, key)
    gitlab.users[CAROL].state = "deactivated"
    del gitlab.projects[WEB].members[ERIN]
    await runs(harness, 3)
    after = grants(db, key)
    assert "erin@example.com" not in after and not db.can_read("erin@example.com", key), after
    assert {"carol@example.com", f"group:{DAVE}"} <= after, after


# ---- a ticket made add-only by a co-holder the lookup cannot reach
async def test_a_leaver_beside_a_holder_the_lookup_cannot_reach_loses_the_ticket(harness, gitlab, db) -> None:
    build_acme(gitlab)
    add_people(gitlab)  # unfiltered: no member is withdrawn, so only the re-check can take carol's grant
    gitlab.add_issue(WEB, 3, "Bob's note", "2026-09-03T10:00:00Z", confidential=True, author=BOB, assignees=[CAROL])
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=CAROL)
    await harness.sync()
    key = issue_key(3)
    assert {"bob@example.com", "carol@example.com"} <= grants(db, key)
    db.unreachable_addresses.add("bob@example.com")
    del gitlab.projects[WEB].members[CAROL]

    await runs(harness, 2)

    after = grants(db, key)
    assert "carol@example.com" not in after, after
    assert "bob@example.com" in after, after


# ---- a leaver who rejoins
@pytest.mark.usefixtures("grant_node")
async def test_a_leaver_who_rejoins_gets_the_token_ticket_back_without_an_edit(harness, gitlab, db) -> None:
    key = await token_ticket(harness, gitlab, db, [BOB], scoped=False)
    del gitlab.projects[WEB].members[BOB]
    await runs(harness, 2)
    assert "bob@example.com" not in grants(db, key)
    gitlab.projects[WEB].members[BOB] = GUEST
    await runs(harness, 1)
    assert {"bob@example.com", "owner@example.com"} <= grants(db, key), grants(db, key)


# ---- the token's own account
def guest_token(gitlab, email: str | None) -> None:
    """The token signs in as ops-bot, a guest of the project and of nothing above it, whose address GitLab shows as ``email``."""
    gitlab.token_for(BOT)
    gitlab.users[BOT].public_email = email
    del gitlab.groups["acme"].members[BOT]
    gitlab.projects[WEB].members[BOT] = GUEST


async def test_the_token_account_reads_the_confidential_issue_it_wrote(harness, gitlab, db) -> None:
    """A guest connects GitLab with their own token: GitLab shows them the confidential issue they wrote."""
    build_acme(gitlab)
    guest_token(gitlab, "bot@example.com")
    gitlab.add_issue(WEB, 7, "Finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT)
    gitlab.add_issue(WEB, 8, "Not theirs", "2026-09-08T10:00:00Z", confidential=True, author=ALICE)
    await runs(harness, 1)
    assert "bot@example.com" in grants(db, issue_key(7)), grants(db, issue_key(7))
    assert "bot@example.com" not in grants(db, issue_key(8))


async def test_a_stored_ticket_gives_the_token_account_its_grant_back_without_an_edit(harness, gitlab, db) -> None:
    build_acme(gitlab)
    guest_token(gitlab, "bot@example.com")
    gitlab.add_issue(WEB, 7, "Finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT)
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=ALICE)
    await runs(harness, 1)
    key = issue_key(7)
    db.record_permissions[key] = [p for p in db.record_permissions[key] if p.email != "bot@example.com"]
    await runs(harness, 1)
    assert "bot@example.com" in grants(db, key), grants(db, key)


@pytest.mark.parametrize("shown", ["bot@example.com", None], ids=["another_address", "no_address"])
async def test_a_token_account_linked_to_somebody_else_gives_them_nothing(harness, gitlab, db, monkeypatch, shown) -> None:
    """The account was once linked to the connector's creator: the lookup answers them, not whom the token belongs to."""
    build_acme(gitlab)
    guest_token(gitlab, shown)
    gitlab.add_issue(WEB, 7, "Finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT)
    real = db.get_user_by_source_id
    asked = []

    async def link_is_the_stub(source_user_id, connector_id, **kw) -> object:
        if str(source_user_id) == str(BOT):
            asked.append(source_user_id)
            return SimpleNamespace(id=user_key("alice@example.com"), email="alice@example.com")
        return await real(source_user_id, connector_id, **kw)

    monkeypatch.setattr(db, "get_user_by_source_id", link_is_the_stub)
    await runs(harness, 2)
    assert issue_key(7) in db.records and (asked or not shown)
    assert "alice@example.com" not in grants(db, issue_key(7)), grants(db, issue_key(7))


@pytest.mark.usefixtures("grant_node")
async def test_the_token_accounts_grant_is_withheld_while_the_members_are_unread(harness, gitlab, db) -> None:
    """As every other author's is; the grant an earlier version gave the token's id stays, as nothing could give it back."""
    build_acme(gitlab)
    guest_token(gitlab, "bot@example.com")
    gitlab.add_issue(WEB, 7, "Finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT)
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=ALICE)
    await runs(harness, 1)
    key = issue_key(7)
    db.record_permissions[key].append(OWNER_STUB)
    gitlab.fail("GET", MEMBERS, 503)
    await runs(harness, 1)
    assert "bot@example.com" not in grants(db, key) and "owner@example.com" in grants(db, key), grants(db, key)
    gitlab.clear_faults()
    await runs(harness, 1)
    assert "bot@example.com" in grants(db, key), grants(db, key)


@pytest.mark.usefixtures("grant_node")
async def test_a_token_account_that_gave_up_the_token_and_left_loses_its_own_issue(harness, gitlab, db) -> None:
    build_acme(gitlab)
    guest_token(gitlab, "bot@example.com")
    gitlab.add_issue(WEB, 7, "Finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT)
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=ALICE)
    await runs(harness, 1)
    assert "bot@example.com" in grants(db, issue_key(7))
    gitlab.token_for(ALICE)
    del gitlab.projects[WEB].members[BOT]
    await runs(harness, 3)
    assert "bot@example.com" not in grants(db, issue_key(7)), grants(db, issue_key(7))


@pytest.mark.usefixtures("grant_node")
@pytest.mark.parametrize("listed", [True, False], ids=["member", "no_member"])
async def test_the_token_account_reads_its_issue_while_gitlab_shows_its_address(harness, gitlab, db, listed) -> None:
    """An admin's token reads the project without a membership too, and so does its owner. With no address shown, nothing
    says any more that the user linked to the account is the token's owner."""
    build_acme(gitlab)
    gitlab.add_user(OWNER_GL, "owner", email="owner@example.com")  # the creator has an account of their own
    gitlab.projects[WEB].members[OWNER_GL] = REPORTER
    guest_token(gitlab, "bot@example.com")
    gitlab.users[BOT].is_admin = True
    gitlab.add_issue(WEB, 7, "Finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT)
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=ALICE)
    await runs(harness, 1)
    key = issue_key(7)
    if not listed:
        del gitlab.projects[WEB].members[BOT]
    await runs(harness, 2)
    assert "bot@example.com" in grants(db, key), grants(db, key)
    gitlab.users[BOT].public_email = None
    await runs(harness, 1)
    assert "bot@example.com" not in grants(db, key), grants(db, key)


@pytest.mark.usefixtures("grant_node")
@pytest.mark.parametrize("visibility", ["private", "internal"])
@pytest.mark.parametrize("lookup", ["answers", "fails"])
async def test_a_token_account_that_left_the_project_loses_its_issue(harness, gitlab, db, visibility, lookup) -> None:
    """The token stays in use and still reaches the project, which is named in the filter; only an admin's or an auditor's
    reads it without a membership. Whose user the account is linked to does not matter any more."""
    build_acme(gitlab)
    guest_token(gitlab, "bot@example.com")
    if lookup == "fails":  # the creator has an account of their own: a project with a member it cannot look up is left as it is
        gitlab.add_user(OWNER_GL, "owner", email="owner@example.com")
        gitlab.projects[WEB].members[OWNER_GL] = REPORTER
    gitlab.projects[WEB].visibility = visibility
    gitlab.projects[API].members[BOT] = GUEST  # so that the token still lists a project
    scope_to_web(harness)
    gitlab.add_issue(WEB, 7, "Finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT)
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=ALICE)
    await runs(harness, 1)
    key = issue_key(7)
    assert "bot@example.com" in grants(db, key)
    del gitlab.projects[WEB].members[BOT]
    real = db.get_user_by_source_id

    async def bot_fails(source_user_id, connector_id, **kw) -> object:
        if str(source_user_id) == str(BOT):
            raise ConnectionError("graph unavailable")
        return await real(source_user_id, connector_id, **kw)

    if lookup == "fails":
        db.get_user_by_source_id = bot_fails
    await runs(harness, 2)
    db.get_user_by_source_id = real
    assert "bot@example.com" not in grants(db, key), grants(db, key)
    gitlab.add_issue(WEB, 7, "Edited", "2026-10-02T10:00:00Z", confidential=True, author=BOT)
    await runs(harness, 1)
    assert "bot@example.com" not in grants(db, key), "an edit gives it nothing back"


async def test_the_token_accounts_former_address_loses_its_issue(harness, gitlab, db) -> None:
    """The issue is not edited, so only the re-check of the stored grants can take the old address's."""
    build_acme(gitlab)
    guest_token(gitlab, "bot@example.com")
    gitlab.add_issue(WEB, 7, "Finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT)
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=ALICE)
    await runs(harness, 1)
    key = issue_key(7)
    db.record_permissions[key].append(OWNER_STUB)
    gitlab.users[BOT].public_email = "bot.new@example.com"
    await runs(harness, 2)
    assert grants(db, key) == {"bot.new@example.com", "owner@example.com"}, grants(db, key)


# ---- an address another GitLab account had before: a grant to it reaches nobody unless it names the account
async def test_the_token_account_at_a_reused_address_reads_its_own_issue(harness, gitlab, db) -> None:
    build_acme(gitlab)
    guest_token(gitlab, "bot@example.com")
    db.reused_addresses["bot@example.com"] = str(BOT)
    gitlab.add_issue(WEB, 7, "Finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT)
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=ALICE)
    await runs(harness, 1)
    key = issue_key(7)
    assert "bot@example.com" in grants(db, key), "as the issue was listed"
    db.record_permissions[key] = []
    await runs(harness, 1)
    assert "bot@example.com" in grants(db, key), "given back to a stored issue"
    gitlab.fail("GET", MEMBERS, 503)
    await runs(harness, 1)
    assert "bot@example.com" not in grants(db, key), "withheld while the members are unread"


async def test_a_leaver_at_a_reused_address_loses_the_token_ticket(harness, gitlab, db) -> None:
    key = await token_ticket(harness, gitlab, db, [BOB], scoped=False)
    assert "bob@example.com" in grants(db, key)
    db.reused_addresses["bob@example.com"] = str(BOB)
    del gitlab.projects[WEB].members[BOB]
    await runs(harness, 2)
    assert "bob@example.com" not in grants(db, key), grants(db, key)


# ---- token rotation between runs
async def test_a_rotated_token_neither_strips_current_members_nor_keeps_the_leaver(harness, gitlab, db) -> None:
    key = await token_ticket(harness, gitlab, db, [BOB, CAROL], scoped=False)
    gitlab.token_for(ALICE)  # another account's token: ops-bot's id is now a remembered one
    del gitlab.projects[WEB].members[BOB]
    await runs(harness, 3)
    after = grants(db, key)
    assert "bob@example.com" not in after, after
    assert "carol@example.com" in after, after


# ---- a leaver's store lookup fails
async def test_a_failed_leaver_lookup_keeps_the_ticket_and_is_reported_then_retried(harness, gitlab, db) -> None:
    key = await token_ticket(harness, gitlab, db, [BOB, CAROL], scoped=False)
    other = await _second_token_ticket(harness, gitlab, db, [ERIN])
    real = db.get_user_by_source_id

    async def bob_fails(source_user_id, connector_id, **kw) -> object:
        if str(source_user_id) == str(BOB):
            raise ConnectionError("graph unavailable")
        return await real(source_user_id, connector_id, **kw)

    db.get_user_by_source_id = bob_fails
    del gitlab.projects[WEB].members[BOB]
    del gitlab.projects[WEB].members[ERIN]
    connector = (await runs(harness, 1))[0]
    assert "bob@example.com" in grants(db, key), "kept whole while bob's principal is unknown"
    assert "erin@example.com" not in grants(db, other), "the other ticket is still trimmed"
    assert any("could not be worked out" in p for p in connector.sync_problems), connector.sync_problems
    db.get_user_by_source_id = real
    await runs(harness, 1)
    assert "bob@example.com" not in grants(db, key) and "carol@example.com" in grants(db, key), grants(db, key)


async def test_a_failed_lookup_of_the_token_account_does_not_keep_a_leavers_grant(harness, gitlab, db) -> None:
    """An administrator's token reads the project without a membership, so only the re-check looks its account up. Only
    that account's own grant waits for a run that can."""
    db.accounts_in_graph = True
    build_acme(gitlab)
    guest_token(gitlab, "bot@example.com")
    gitlab.add_user(OWNER_GL, "owner", email="owner@example.com")  # the creator has an account of their own
    gitlab.projects[WEB].members[OWNER_GL] = REPORTER
    gitlab.add_issue(WEB, 7, "Finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT, assignees=[BOB])
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=ALICE)
    await runs(harness, 1)
    gitlab.users[BOT].is_admin = True
    del gitlab.projects[WEB].members[BOT]
    await runs(harness, 1)
    key = issue_key(7)
    assert {"bot@example.com", "bob@example.com"} <= grants(db, key), grants(db, key)
    real = db.get_user_by_source_id

    async def bot_fails(source_user_id, connector_id, **kw) -> object:
        if str(source_user_id) == str(BOT):
            raise ConnectionError("graph unavailable")
        return await real(source_user_id, connector_id, **kw)

    db.get_user_by_source_id = bot_fails
    del gitlab.projects[WEB].members[BOB]
    connector = (await runs(harness, 1))[0]
    assert "bob@example.com" not in grants(db, key), grants(db, key)
    assert "bot@example.com" in grants(db, key), "its own grant is held"
    assert any("could not be worked out" in p for p in connector.sync_problems), connector.sync_problems
    db.get_user_by_source_id = real
    connector = (await runs(harness, 1))[0]
    assert "bot@example.com" in grants(db, key), grants(db, key)
    assert not any("could not be worked out" in p for p in connector.sync_problems), connector.sync_problems


@pytest.mark.usefixtures("grant_node")
@pytest.mark.parametrize("token", ["member", "administrator"])
async def test_a_failed_lookup_of_the_token_account_does_not_hold_an_edit_that_removes_an_assignee(
    harness, gitlab, db, token,
) -> None:
    """The token account goes without its own grant until a run that can look it up, a member of the project or an
    administrator who is not one."""
    build_acme(gitlab)
    mine = "owner@example.com" if token == "administrator" else "bot@example.com"  # the administrator set the connector up
    guest_token(gitlab, mine)
    if token == "administrator":
        gitlab.users[BOT].is_admin = True
        del gitlab.projects[WEB].members[BOT]
    else:
        gitlab.add_user(OWNER_GL, "owner", email="owner@example.com")  # the creator has an account of their own
        gitlab.projects[WEB].members[OWNER_GL] = REPORTER
    gitlab.add_issue(WEB, 7, "Finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT, assignees=[BOB])
    await runs(harness, 1)
    key = issue_key(7)
    assert {mine, "bob@example.com"} <= grants(db, key), grants(db, key)
    real = db.get_user_by_source_id

    async def bot_fails(source_user_id, connector_id, **kw) -> object:
        if str(source_user_id) == str(BOT):
            raise ConnectionError("graph unavailable")
        return await real(source_user_id, connector_id, **kw)

    db.get_user_by_source_id = bot_fails
    gitlab.add_issue(WEB, 7, "Finding, reassigned", "2026-10-02T10:00:00Z", confidential=True, author=BOT)
    connector = (await runs(harness, 1))[0]
    assert db.records[key].record_name == "Finding, reassigned"
    assert "bob@example.com" not in grants(db, key), grants(db, key)
    assert any("the connector's own account" in p for p in connector.sync_problems), connector.sync_problems
    db.get_user_by_source_id = real
    await runs(harness, 1)
    assert mine in grants(db, key) and "bob@example.com" not in grants(db, key), grants(db, key)


async def _second_token_ticket(harness, gitlab, db, assignees: list[int]) -> str:
    gitlab.add_issue(WEB, 8, "Second finding", "2026-10-02T10:00:00Z", confidential=True, author=BOT,
                     assignees=assignees)
    gitlab.add_issue(WEB, 91, "Later work 2", "2026-10-03T10:00:00Z", author=CAROL)
    await harness.sync()
    db.record_permissions[issue_key(8)].append(OWNER_STUB)
    return issue_key(8)


# ---- trims count against the removal ceiling
async def test_trims_obey_the_ceiling_and_finish_over_later_runs(harness, gitlab, db, notices) -> None:
    build_acme(gitlab)
    add_people(gitlab)
    n = 25
    for iid in range(1, n + 1):
        gitlab.add_issue(WEB, iid, f"finding {iid}", f"2026-09-01T10:{iid:02d}:00Z", confidential=True, author=BOT,
                         assignees=[BOB])
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=CAROL)
    await harness.sync()
    keys = [issue_key(i) for i in range(1, n + 1)]
    for k in keys:
        db.record_permissions[k].append(OWNER_STUB)
    stored = sum(len(db.record_permissions[k]) for k in keys)
    ceiling = max(10, int(stored * 0.1))
    del gitlab.projects[WEB].members[BOB]
    per_run = []
    for _ in range(4):
        before = sum("bob@example.com" in grants(db, k) for k in keys)
        await runs(harness, 1)
        per_run.append(before - sum("bob@example.com" in grants(db, k) for k in keys))
    assert all(r <= ceiling for r in per_run), (per_run, ceiling)
    assert sum(per_run) == n, per_run
    assert all("owner@example.com" in grants(db, k) for k in keys)
    assert any("slowly" in str(x) for x in notices), notices


# ---- a withholding run never trims
@pytest.mark.usefixtures("grant_node")
async def test_a_failed_member_read_trims_no_current_member_from_a_token_ticket(harness, gitlab, db) -> None:
    key = await token_ticket(harness, gitlab, db, [BOB, CAROL, DAVE], scoped=False)
    gitlab.fail("GET", MEMBERS, 503)
    await runs(harness, 1)
    assert {"bob@example.com", "carol@example.com", f"group:{DAVE}", "owner@example.com"} <= grants(db, key), \
        grants(db, key)
    gitlab.clear_faults()
    await runs(harness, 1)
    assert {"bob@example.com", "carol@example.com", f"group:{DAVE}"} <= grants(db, key)


# ---- a leaver whose link answers a current member
async def test_a_leaver_resolving_to_a_current_assignees_user_removes_nothing_of_theirs(harness, gitlab, db) -> None:
    key = await token_ticket(harness, gitlab, db, [BOB, CAROL], scoped=False)
    real = db.get_user_by_source_id

    async def stale(source_user_id, connector_id, **kw) -> object:
        if str(source_user_id) == str(BOB):
            return SimpleNamespace(id=user_key("carol@example.com"), email="carol@example.com")
        return await real(source_user_id, connector_id, **kw)

    db.get_user_by_source_id = stale
    del gitlab.projects[WEB].members[BOB]
    for run in range(3):  # a wrong trim would flip: removed on one run, added back on the next
        await runs(harness, 1)
        assert "carol@example.com" in grants(db, key), (run, grants(db, key))


# ---- a retired token holder behind a stub lookup
async def _former_holder_behind_a_stub_leaves(harness, gitlab, db, monkeypatch, scoped: bool) -> str:
    """alice's token first, then ops-bot's. A ticket ops-bot wrote, assigned to alice, is add-only. Her id's store
    lookup then answers the creator's stub (NOT_THEIRS), and she leaves acme."""
    build_acme(gitlab)
    gitlab.token_for(ALICE)
    if scoped:
        scope_to_web(harness)
    gitlab.add_issue(WEB, 7, "Scanner finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT,
                     assignees=[ALICE])
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=CAROL)
    await harness.sync()
    gitlab.token_for(BOT)
    await harness.sync()
    key = issue_key(7)
    db.record_permissions[key].append(OWNER_STUB)
    assert "alice@example.com" in grants(db, key), f"precondition {grants(db, key)}"
    real = db.get_user_by_source_id

    async def oldest_link_is_the_stub(source_user_id, connector_id, **kw) -> object:
        if str(source_user_id) == str(ALICE):
            return SimpleNamespace(id=user_key("owner@example.com"), email="owner@example.com")
        return await real(source_user_id, connector_id, **kw)

    monkeypatch.setattr(db, "get_user_by_source_id", oldest_link_is_the_stub)
    del gitlab.groups["acme"].members[ALICE]
    await runs(harness, 3)
    return key


@pytest.mark.parametrize("scoped", [True, False], ids=["filtered", "unfiltered"])
async def test_a_former_token_holder_who_left_loses_a_token_ticket_even_behind_a_stub(
        harness, gitlab, db, monkeypatch, scoped) -> None:
    key = await _former_holder_behind_a_stub_leaves(harness, gitlab, db, monkeypatch, scoped)
    assert not db.can_read("alice@example.com", key), (
        f"alice left; grants {grants(db, key)}; linked {'alice@example.com' in db.links}")


@pytest.mark.parametrize("scoped", [True, False], ids=["filtered", "unfiltered"])
async def test_the_grant_the_token_id_may_own_is_not_taken_for_the_leavers(
        harness, gitlab, db, monkeypatch, scoped) -> None:
    key = await _former_holder_behind_a_stub_leaves(harness, gitlab, db, monkeypatch, scoped)
    assert "owner@example.com" in grants(db, key), grants(db, key)


# ---- unlicensed: nothing trimmed
async def test_an_unlicensed_run_trims_nothing(harness, gitlab, db) -> None:
    key = await token_ticket(harness, gitlab, db, [BOB], scoped=False)
    db.unlicensed = True
    del gitlab.projects[WEB].members[BOB]
    await runs(harness, 2)
    assert db.permission_removals == [] and "bob@example.com" in grants(db, key)


# ---- trimming makes no per-issue GitLab call
async def test_trimming_many_tickets_costs_no_extra_gitlab_call(harness, gitlab, db) -> None:
    build_acme(gitlab)
    add_people(gitlab)
    for iid in range(1, 21):
        gitlab.add_issue(WEB, iid, f"finding {iid}", f"2026-09-01T10:{iid:02d}:00Z", confidential=True, author=BOT,
                         assignees=[BOB, ERIN])
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=CAROL)
    await harness.sync()
    start = len(gitlab.requests)
    await runs(harness, 1)
    steady = Counter(r.path for r in gitlab.requests[start:])
    del gitlab.projects[WEB].members[BOB]
    del gitlab.projects[WEB].members[ERIN]
    start = len(gitlab.requests)
    await runs(harness, 1)
    trimming = Counter(r.path for r in gitlab.requests[start:])
    assert db.permission_removals, "precondition: trims happened"
    assert not trimming - steady, f"calls the trimming run added: {trimming - steady}"


# ---- leaves and rejoins between two runs
async def test_a_member_who_left_and_rejoined_between_runs_keeps_everything(harness, gitlab, db) -> None:
    key = await token_ticket(harness, gitlab, db, [BOB, CAROL], scoped=True)
    del gitlab.projects[WEB].members[BOB]
    gitlab.projects[WEB].members[BOB] = DEVELOPER  # back before the next run, at another role
    await runs(harness, 3)
    assert {"bob@example.com", "carol@example.com", "owner@example.com"} <= grants(db, key), grants(db, key)
    assert db.can_read("bob@example.com", key)


# ---- a former token holder: the addresses GitLab showed for her are remembered, so they are named after she leaves
OWNER_GL = 8


async def a_former_token_holder_ticket(harness, gitlab, *, scoped: bool, assignees=(ALICE,)) -> str:
    """alice's token first, then ops-bot's; ops-bot's confidential issue is assigned to alice (an add-only ticket)."""
    build_acme(gitlab)
    gitlab.projects[WEB].members[CAROL] = REPORTER
    gitlab.token_for(ALICE)
    if scoped:
        scope_to_web(harness)
    gitlab.add_issue(WEB, 7, "Scanner finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT,
                     assignees=list(assignees))
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=CAROL)
    await harness.sync()
    gitlab.token_for(BOT)
    await harness.sync()
    return issue_key(7)


# ---- an address learned only from a member row
@pytest.mark.parametrize("scoped", [True, False], ids=["filtered", "unfiltered"])
async def test_a_former_holder_who_changed_address_after_the_token_moved_on_loses_the_ticket_on_leaving(harness, gitlab, db, scoped) -> None:
    key = await a_former_token_holder_ticket(harness, gitlab, scoped=scoped)
    assert "alice@example.com" in grants(db, key), grants(db, key)
    gitlab.users[ALICE].public_email = "alice.new@example.com"  # after the token era: never remembered
    await runs(harness, 2)
    granted_new = "alice.new@example.com" in grants(db, key)
    del gitlab.groups["acme"].members[ALICE]
    await runs(harness, 3)
    leaked = [a for a in ("alice@example.com", "alice.new@example.com") if db.can_read(a, key)]
    assert not leaked, f"alice left; reads it as {leaked}; grants {grants(db, key)}; new address granted: {granted_new}"


# ---- no address remembered, one from a later row
async def test_a_former_holder_whose_token_showed_no_address_loses_the_ticket_on_leaving(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.projects[WEB].members[CAROL] = REPORTER
    gitlab.users[ALICE].public_email = None  # a restricted token's GET /user shows no address
    gitlab.token_for(ALICE)
    gitlab.add_issue(WEB, 7, "Scanner finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT,
                     assignees=[ALICE])
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=CAROL)
    await harness.sync()
    gitlab.token_for(BOT)
    gitlab.users[ALICE].public_email = "alice@example.com"
    await runs(harness, 2)
    key = issue_key(7)
    had = "alice@example.com" in grants(db, key)
    del gitlab.groups["acme"].members[ALICE]
    await runs(harness, 3)
    assert not db.can_read("alice@example.com", key), f"had grant: {had}; grants {grants(db, key)}"


# ---- her old address now held by a current member
async def test_an_address_a_current_assignee_now_holds_is_never_trimmed_for_a_leaver(harness, gitlab, db) -> None:
    key = await a_former_token_holder_ticket(harness, gitlab, scoped=False, assignees=(ALICE, CAROL))
    gitlab.users[ALICE].public_email = "alice.new@example.com"
    gitlab.users[CAROL].public_email = "alice@example.com"  # carol takes the address alice gave up
    await runs(harness, 1)
    del gitlab.groups["acme"].members[ALICE]
    for run in range(3):
        await runs(harness, 1)
        assert "alice@example.com" in grants(db, key), (run, grants(db, key))


# ---- the token account now holds that address
async def test_the_current_token_accounts_address_is_not_trimmed_for_a_leaver(harness, gitlab, db) -> None:
    """alice held the token, then gave up her address; the account the token now signs in as took it. Its grant on a
    ticket it wrote is the one the token's id may own."""
    key = await a_former_token_holder_ticket(harness, gitlab, scoped=False)
    gitlab.users[ALICE].public_email = "alice.new@example.com"
    gitlab.users[BOT].public_email = "alice@example.com"
    await runs(harness, 1)
    db.record_permissions[key].append(
        Permission(email="alice@example.com", type=PermissionType.OWNER, entity_type=EntityType.USER))
    del gitlab.groups["acme"].members[ALICE]
    await runs(harness, 3)
    assert "alice@example.com" in grants(db, key), grants(db, key)


# ---- two remembered addresses
async def test_every_address_shown_for_a_former_holder_is_trimmed(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.projects[WEB].members[CAROL] = REPORTER
    gitlab.users[ALICE].private_email = "alice.corp@example.com"
    key = await two_token_eras(harness, gitlab)
    for address in ("alice@example.com", "alice.corp@example.com"):
        db.record_permissions[key].append(
            Permission(email=address, type=PermissionType.OWNER, entity_type=EntityType.USER))
    del gitlab.groups["acme"].members[ALICE]
    await runs(harness, 3)
    assert not {"alice@example.com", "alice.corp@example.com"} & grants(db, key), grants(db, key)


async def two_token_eras(harness, gitlab) -> str:
    gitlab.token_for(ALICE)
    gitlab.add_issue(WEB, 7, "Scanner finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT,
                     assignees=[ALICE])
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=CAROL)
    await harness.sync()
    gitlab.token_for(BOT)
    await harness.sync()
    return issue_key(7)


# ---- the creator's own account held the token
async def test_the_creators_own_account_that_held_the_token_leaves(harness, gitlab, db) -> None:
    """owner@ (the PipesHub creator) once connected with his own GitLab account's token, then with ops-bot's. His
    account leaves. Recorded, not judged here: what the creator still reads of ops-bot's confidential issue."""
    build_acme(gitlab)
    gitlab.add_user(OWNER_GL, "owner", email="owner@example.com")
    gitlab.projects[WEB].members[OWNER_GL] = REPORTER
    gitlab.projects[WEB].members[CAROL] = REPORTER
    gitlab.token_for(OWNER_GL)
    gitlab.add_issue(WEB, 7, "Scanner finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT,
                     assignees=[OWNER_GL, CAROL])
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=CAROL)
    await harness.sync()
    gitlab.token_for(BOT)
    await runs(harness, 1)
    key = issue_key(7)
    del gitlab.projects[WEB].members[OWNER_GL]
    await runs(harness, 3)
    after = grants(db, key)
    assert "carol@example.com" in after, after


# ---- an address that could not be remembered is not granted
@pytest.mark.usefixtures("no_pause")
async def test_a_row_address_that_cannot_be_remembered_is_not_granted_until_it_can(harness, gitlab, db) -> None:
    key = await a_former_token_holder_ticket(harness, gitlab, scoped=False)
    gitlab.users[ALICE].public_email = "alice.new@example.com"
    real = harness.config.compare_and_set_config

    async def alice_unwritable(path, expected, new) -> bool:
        if path.endswith(f"/{ALICE}"):
            raise ConnectionError("config store unavailable")
        return await real(path, expected, new)

    harness.config.compare_and_set_config = alice_unwritable
    await runs(harness, 2)
    assert "alice.new@example.com" not in grants(db, key), grants(db, key)
    harness.config.compare_and_set_config = real
    await runs(harness, 1)
    assert "alice.new@example.com" in grants(db, key), grants(db, key)


MINIMAL_ACCESS = 5


def leave_acme(gitlab, uid: int) -> None:
    gitlab.groups["acme"].members.pop(uid, None)
    gitlab.projects[WEB].members.pop(uid, None)


# ---- a plain member's old address after she leaves
GIVEN_UP_ADDRESS = (
    "known gap: a member's grant to an address she gave up stays after she leaves, because an add-only ticket "
    "removes grants by who the id is now, not by the address they were made to; the fix tracks grants by the GitLab "
    "id they were made for, and belongs to the change that rematches accounts on an address change")


class KnownGap(AssertionError):
    """The final check of a known-gap test. Only it is expected to fail: any earlier step that fails is a failure."""


@pytest.mark.parametrize("scoped", [
    pytest.param(True, id="filtered"),
    pytest.param(False, id="unfiltered",
                 marks=pytest.mark.xfail(strict=True, raises=KnownGap, reason=GIVEN_UP_ADDRESS)),
])
async def test_a_member_who_changed_address_while_named_on_a_token_ticket_reads_nothing_after_leaving(harness, gitlab, db, scoped) -> None:
    """The token is ops-bot's throughout; its confidential issue is assigned to alice (a ticket that may only gain
    grants). alice changes her address, then leaves."""
    build_acme(gitlab)
    gitlab.projects[WEB].members[CAROL] = REPORTER
    gitlab.token_for(BOT)
    if scoped:
        scope_to_web(harness)
    gitlab.add_issue(WEB, 7, "Scanner finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT,
                     assignees=[ALICE])
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=CAROL)
    await runs(harness, 1)
    key = issue_key(7)
    assert "alice@example.com" in grants(db, key), grants(db, key)
    gitlab.users[ALICE].public_email = "alice.new@example.com"
    await runs(harness, 2)
    middle = grants(db, key)
    leave_acme(gitlab, ALICE)
    await runs(harness, 3)
    assert {"alice@example.com", "alice.new@example.com"} <= middle, middle
    leaked = [a for a in ("alice@example.com", "alice.new@example.com") if db.can_read(a, key)]
    if leaked:
        raise KnownGap(f"alice left; reads it as {leaked}; grants before leaving {sorted(middle)}, now {grants(db, key)}")


# ---- the same for a member who later held the token
@pytest.mark.xfail(strict=True, raises=KnownGap, reason=GIVEN_UP_ADDRESS)
async def test_a_former_holder_granted_before_her_token_era_under_an_old_address_reads_nothing(
        harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.projects[WEB].members[CAROL] = REPORTER
    gitlab.token_for(BOT)
    gitlab.add_issue(WEB, 7, "Scanner finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT,
                     assignees=[ALICE])
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=CAROL)
    await runs(harness, 1)
    key = issue_key(7)
    assert "alice@example.com" in grants(db, key), grants(db, key)
    gitlab.users[ALICE].public_email = "alice.new@example.com"
    await runs(harness, 1)
    gitlab.token_for(ALICE)  # GET /user shows alice.new@ only
    await runs(harness, 1)
    gitlab.token_for(BOT)
    await runs(harness, 1)
    assert "alice.new@example.com" in grants(db, key), grants(db, key)
    leave_acme(gitlab, ALICE)
    await runs(harness, 3)
    leaked = [a for a in ("alice@example.com", "alice.new@example.com") if db.can_read(a, key)]
    if leaked:
        raise KnownGap(f"alice left; reads it as {leaked}; grants {grants(db, key)}")


async def a_former_holder_with_a_new_address(harness, gitlab, *, assignees) -> str:
    """alice's token, then ops-bot's; ops-bot's issue 7 names ``assignees``; alice then shows a new address."""
    build_acme(gitlab)
    gitlab.projects[WEB].members[CAROL] = REPORTER
    gitlab.projects[WEB].members[BOB] = REPORTER
    gitlab.token_for(ALICE)
    gitlab.add_issue(WEB, 7, "Scanner finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT,
                     assignees=list(assignees))
    gitlab.add_issue(WEB, 8, "Other finding", "2026-09-08T10:00:00Z", confidential=True, author=BOT,
                     assignees=[CAROL])
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=CAROL)
    await runs(harness, 1)
    gitlab.token_for(BOT)
    await runs(harness, 1)
    gitlab.users[ALICE].public_email = "alice.new@example.com"
    return issue_key(7)


@pytest.fixture
def no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    """A refused remember pauses between its attempts; the tests do not wait for it."""
    async def instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(token_ids.asyncio, "sleep", instant)


def refuse_alice_writes(harness, *, mode: str) -> object:
    real = harness.config.compare_and_set_config

    async def refused(path, expected, new) -> bool:
        if path.endswith(f"/{ALICE}"):
            if mode == "raise":
                raise ConnectionError("config store unavailable")
            return False  # a compare-and-set lost every time
        return await real(path, expected, new)

    harness.config.compare_and_set_config = refused
    return real


# ---- remember refused; another leaver on the ticket
@pytest.mark.usefixtures("no_pause")
@pytest.mark.parametrize("mode", ["raise", "lost"])
async def test_a_refused_remember_keeps_the_ticket_whole_reports_it_and_recovers(harness, gitlab, db, mode) -> None:
    key = await a_former_holder_with_a_new_address(harness, gitlab, assignees=[ALICE, BOB])
    other = issue_key(8)
    before = grants(db, key)
    assert {"alice@example.com", "bob@example.com"} <= before, before
    real = refuse_alice_writes(harness, mode=mode)
    leave_acme(gitlab, BOB)
    leave_acme(gitlab, CAROL)  # leaves issue 8, which names no retired id
    problems = [c.sync_problems for c in await runs(harness, 2)]
    during = grants(db, key)
    assert "alice.new@example.com" not in during, during
    assert during == before, f"kept whole while refused: {sorted(before)} -> {sorted(during)}"
    assert all(any("kept their access" in p for p in run) for run in problems), problems
    assert "carol@example.com" not in grants(db, other), f"an unrelated ticket was held up: {grants(db, other)}"
    harness.config.compare_and_set_config = real
    problems = [c.sync_problems for c in await runs(harness, 3)]
    after = grants(db, key)
    assert "alice.new@example.com" in after and "bob@example.com" not in after, after
    assert not any("kept their access" in p for p in problems[-1]), problems[-1]
    leave_acme(gitlab, ALICE)
    await runs(harness, 3)
    assert not {"alice@example.com", "alice.new@example.com"} & grants(db, key), grants(db, key)


# ---- an issue edited while the remember is refused
@pytest.mark.usefixtures("no_pause")
async def test_an_issue_edited_while_the_remember_is_refused_is_held_then_stored(harness, gitlab, db) -> None:
    key = await a_former_holder_with_a_new_address(harness, gitlab, assignees=[ALICE])
    real = refuse_alice_writes(harness, mode="raise")
    gitlab.add_issue(WEB, 7, "Scanner finding, triaged", "2026-10-01T10:00:00Z", confidential=True, author=BOT,
                     assignees=[ALICE])
    gitlab.add_issue(WEB, 90, "Later work, renamed", "2026-10-01T11:00:00Z", author=CAROL)
    problems = [c.sync_problems for c in await runs(harness, 2)]
    assert db.records[key].record_name == "Scanner finding", "written without the grant check"
    assert db.records[issue_key(90)].record_name == "Later work, renamed", "other issues held up"
    assert all(any("could not be synced" in p or "kept their access" in p for p in run) for run in problems), problems
    harness.config.compare_and_set_config = real
    await runs(harness, 1)
    assert db.records[key].record_name == "Scanner finding, triaged"
    assert "alice.new@example.com" in grants(db, key), grants(db, key)


# ---- a leaver who keeps a row (Minimal Access)
async def test_a_former_holder_dropped_to_minimal_access_loses_a_grant_shown_only_on_her_row(
        harness, gitlab, db) -> None:
    """alice was granted as a plain member; while the token was hers GitLab showed no address; after that her row
    shows alice@ again, and she drops to Minimal Access (no read). F1 (trim by remembered addresses only) keeps it."""
    build_acme(gitlab)
    gitlab.projects[WEB].members[CAROL] = REPORTER
    gitlab.token_for(BOT)
    gitlab.add_issue(WEB, 7, "Scanner finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT,
                     assignees=[ALICE])
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=CAROL)
    await runs(harness, 1)
    key = issue_key(7)
    assert "alice@example.com" in grants(db, key), grants(db, key)
    gitlab.users[ALICE].public_email = None
    gitlab.token_for(ALICE)
    await runs(harness, 1)
    gitlab.token_for(BOT)
    gitlab.users[ALICE].public_email = "alice@example.com"
    gitlab.groups["acme"].members[ALICE] = MINIMAL_ACCESS
    await runs(harness, 3)
    assert "alice@example.com" not in grants(db, key), grants(db, key)


# ---- a retired token id that GitLab never showed an address for resolves to nobody
async def test_a_retired_id_with_no_shown_address_resolves_to_nobody_and_does_not_freeze_the_ticket(
        harness, gitlab, db, monkeypatch) -> None:
    """alice held the token while GitLab showed no address for her; her id's store lookup answers the creator's stub.
    The stub is not hers, so her id grants nothing and the ticket (written by carol) is still rewritten to who may
    read it: a stray grant on it goes."""
    build_acme(gitlab)
    gitlab.projects[WEB].members[CAROL] = REPORTER
    gitlab.users[ALICE].public_email = None
    gitlab.token_for(ALICE)
    gitlab.add_issue(WEB, 7, "Finding", "2026-09-07T10:00:00Z", confidential=True, author=CAROL, assignees=[ALICE])
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=CAROL)
    await harness.sync()
    gitlab.token_for(BOT)
    await harness.sync()
    key = issue_key(7)
    db.record_permissions[key].append(
        Permission(email="bob@example.com", type=PermissionType.OWNER, entity_type=EntityType.USER))
    real = db.get_user_by_source_id

    async def link_is_the_stub(source_user_id, connector_id, **kw) -> object:
        if str(source_user_id) == str(ALICE):
            return SimpleNamespace(id=user_key("owner@example.com"), email="owner@example.com")
        return await real(source_user_id, connector_id, **kw)

    monkeypatch.setattr(db, "get_user_by_source_id", link_is_the_stub)
    await runs(harness, 2)
    after = grants(db, key)
    assert "bob@example.com" not in after, f"the ticket was frozen: {sorted(after)}"
    assert "carol@example.com" in after and "owner@example.com" not in after, sorted(after)


# ---- a member whose membership waits for a seat (no access until approved)
@pytest.mark.parametrize("shape", ["author", "assignee_of_token_ticket"])
async def test_a_member_moved_to_awaiting_loses_her_confidential_issue(harness, gitlab, db, shape) -> None:
    build_acme(gitlab)
    gitlab.projects[WEB].members[CAROL] = REPORTER
    gitlab.projects[WEB].members[BOB] = GUEST
    if shape == "author":
        gitlab.add_issue(WEB, 7, "Finding", "2026-09-07T10:00:00Z", confidential=True, author=BOB)
    else:
        gitlab.add_issue(WEB, 7, "Finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT, assignees=[BOB])
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=CAROL)
    await runs(harness, 1)
    key = issue_key(7)
    assert "bob@example.com" in grants(db, key), grants(db, key)
    gitlab.awaiting.add(BOB)
    await runs(harness, 3)
    assert not db.can_read("bob@example.com", key), f"awaiting bob still reads it: {sorted(grants(db, key))}"


# ---- the token's own id cannot be remembered at the start of a run
def refuse_token_id_writes(harness, uid: int) -> object:
    real = harness.config.compare_and_set_config

    async def refused(path, expected, new) -> bool:
        return False if path.endswith(f"/{uid}") else await real(path, expected, new)

    harness.config.compare_and_set_config = refused
    return real


@pytest.mark.usefixtures("no_pause")
async def test_a_token_account_that_cannot_be_remembered_is_reported_every_run_until_it_is(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.token_for(ALICE)
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=CAROL)
    real = refuse_token_id_writes(harness, ALICE)
    for connector in await runs(harness, 2):
        assert any("token signs in as" in p for p in connector.sync_problems), connector.sync_problems
    harness.config.compare_and_set_config = real
    connector = (await runs(harness, 1))[0]
    assert connector.sync_problems == [], connector.sync_problems


NEVER_REMEMBERED = (
    "known gap: a GitLab id the token signed in as, whose save the store refused for as long as the token signed in "
    "as it, is an ordinary member's id once the token moves on, so a link stored under it before the creator's "
    "stand-in moved off token ids is granted that account's issues; the refusal is reported every run, and the fix "
    "resolves the token's id on every run before granting, instead of relying on what was saved")


@pytest.mark.usefixtures("no_pause")
@pytest.mark.parametrize("refuse", [
    pytest.param(True, id="refused", marks=pytest.mark.xfail(strict=True, raises=KnownGap, reason=NEVER_REMEMBERED)),
    pytest.param(False, id="control"),
])
async def test_a_token_id_never_remembered_is_not_granted_through_the_creators_stub(
        harness, gitlab, db, monkeypatch, refuse) -> None:
    """alice's token is used for one run, then ops-bot's. Her id's store lookup answers the creator's stub (the legacy
    link). Remembered, her id grants the stub nothing; if the store refused that save, nothing names her id."""
    build_acme(gitlab)
    gitlab.projects[WEB].members[CAROL] = REPORTER
    gitlab.users[ALICE].public_email = None
    gitlab.token_for(ALICE)
    gitlab.add_issue(WEB, 7, "Finding", "2026-09-07T10:00:00Z", confidential=True, author=CAROL, assignees=[ALICE])
    gitlab.add_issue(WEB, 90, "Later work", "2026-09-30T10:00:00Z", author=CAROL)
    real = refuse_token_id_writes(harness, ALICE) if refuse else None
    problems = (await runs(harness, 1))[0].sync_problems
    assert any("token signs in as" in p for p in problems) == refuse, problems
    if real:
        harness.config.compare_and_set_config = real
    gitlab.token_for(BOT)
    real_link = db.get_user_by_source_id

    async def link_is_the_stub(source_user_id, connector_id, **kw) -> object:
        if str(source_user_id) == str(ALICE):
            return SimpleNamespace(id=user_key("owner@example.com"), email="owner@example.com")
        return await real_link(source_user_id, connector_id, **kw)

    monkeypatch.setattr(db, "get_user_by_source_id", link_is_the_stub)
    await runs(harness, 2)
    key = issue_key(7)
    assert "carol@example.com" in grants(db, key), grants(db, key)
    if "owner@example.com" in grants(db, key):
        raise KnownGap(f"the creator's stub was granted alice's issue: {sorted(grants(db, key))}")
