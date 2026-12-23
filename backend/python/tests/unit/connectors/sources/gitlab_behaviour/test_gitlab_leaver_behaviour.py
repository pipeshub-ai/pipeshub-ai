"""Members who leave the configured project lose their access: their confidential issues at the next sync, their link
to the connector once two complete member reads in separate syncs agree they are gone."""

from __future__ import annotations

import contextlib
import json
from types import SimpleNamespace
from urllib.parse import unquote

import pytest
from gitlab_server_fake import GUEST, MINIMAL, PLANNER, REPORTER
from gitlab_store_fakes import user_key
from gitlab_world import ALICE, BOB, BOT, CAROL, CONNECTOR_ID, DAVE, WEB, build_acme

from app.connectors.sources.gitlab.connector import GitLabSyncIncompleteError
from app.connectors.sources.gitlab.leavers import ABSENCE_KEY
from app.connectors.sources.gitlab.token_ids import TOKEN_IDS_KEY
from app.models.permission import EntityType, Permission, PermissionType

BOB_ISSUE, LATER_ISSUE = "11003", "11004"



def scope_to_web(harness) -> None:
    harness.set_sync_filter("project_ids", "in", ["acme/web"], "select")


def bobs_confidential_issue(gitlab) -> None:
    gitlab.add_issue(WEB, 3, "Bob's report", "2026-09-03T10:00:00Z", confidential=True, author=BOB)
    gitlab.add_issue(WEB, 4, "Later work", "2026-09-04T10:00:00Z", author=ALICE)


def absent_ids(harness) -> set[str]:
    return set(json.loads((harness.checkpoints.points.get(ABSENCE_KEY) or {}).get("ids") or "[]"))


def members_all_reads(gitlab, start: int = 0) -> int:
    return sum(1 for r in gitlab.requests[start:] if r.path.endswith("/members/all"))


async def test_a_removed_author_loses_their_confidential_issue_and_then_their_link(harness, gitlab, db) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    bobs_confidential_issue(gitlab)
    await harness.sync()
    assert db.can_read("bob@example.com", BOB_ISSUE)

    del gitlab.projects[WEB].members[BOB]
    seen = len(gitlab.requests)
    await harness.sync()

    # The issue was not edited, so only the grant step's re-judge can take bob's exception away.
    assert "bob@example.com" not in db.access(BOB_ISSUE)
    assert "bob@example.com" not in db.group_access(f"{WEB}-work-items")
    assert db.withdrawn_ids() == [], "one read is not proof that bob left"
    assert absent_ids(harness) == {str(BOB)}
    # No extra GitLab reads: the user step's read and the grant step's read, as before; the leaver step and the
    # re-judge use the rows those two already read.
    assert members_all_reads(gitlab, seen) == 2

    await harness.sync()

    assert db.withdrawn_ids(drop_grants=True) == [str(BOB)]
    assert "bob@example.com" not in db.links
    assert not db.can_read("bob@example.com", BOB_ISSUE)


async def test_a_removed_assignee_loses_the_confidential_issue(harness, gitlab, db) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    gitlab.projects[WEB].members[BOB] = PLANNER
    gitlab.add_issue(WEB, 3, "Assigned to bob", "2026-09-03T10:00:00Z", confidential=True, author=ALICE,
                     assignees=(BOB,))
    gitlab.add_issue(WEB, 4, "Later work", "2026-09-04T10:00:00Z", author=ALICE)
    await harness.sync()
    assert db.can_read("bob@example.com", BOB_ISSUE)

    del gitlab.projects[WEB].members[BOB]
    await harness.sync()

    assert "bob@example.com" not in db.access(BOB_ISSUE)
    assert "alice@example.com" in db.access(BOB_ISSUE)


async def test_a_removed_author_without_an_email_loses_the_confidential_issue(harness, gitlab, db) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    gitlab.projects[WEB].members[DAVE] = GUEST
    gitlab.add_issue(WEB, 3, "Dave's report", "2026-09-03T10:00:00Z", confidential=True, author=DAVE)
    gitlab.add_issue(WEB, 4, "Later work", "2026-09-04T10:00:00Z", author=ALICE)
    await harness.sync()
    assert f"group:{DAVE}" in db.access(BOB_ISSUE)

    del gitlab.projects[WEB].members[DAVE]
    await harness.sync()

    assert f"group:{DAVE}" not in db.access(BOB_ISSUE)


async def test_a_dormant_author_keeps_their_confidential_issue(harness, gitlab, db) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    bobs_confidential_issue(gitlab)
    await harness.sync()

    # GitLab deactivates a member who has not signed in for a while and reactivates them when they do.
    # The user step unlinks a deactivated member (they cannot sign in) but keeps their grants.
    gitlab.users[BOB].state = "deactivated"
    await harness.sync()
    await harness.sync()
    assert "bob@example.com" in db.access(BOB_ISSUE)

    gitlab.users[BOB].state = "active"
    await harness.sync()
    assert db.can_read("bob@example.com", BOB_ISSUE)
    assert db.withdrawn_ids(drop_grants=True) == []


async def test_a_member_lowered_to_minimal_access_is_withdrawn_after_two_reads(harness, gitlab, db) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    await harness.sync()

    gitlab.projects[WEB].members[BOB] = MINIMAL
    await harness.sync()
    assert db.withdrawn_ids() == []
    assert "bob@example.com" in db.links

    await harness.sync()
    assert db.withdrawn_ids(drop_grants=True) == [str(BOB)]


async def test_a_cut_member_walk_withdraws_nobody(harness, gitlab, db) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    bobs_confidential_issue(gitlab)
    await harness.sync()
    del gitlab.projects[WEB].members[BOB]

    # The user step's read (by path) fails; the grant step's own read (by id) later in the run succeeds.
    gitlab.fail("GET", r"/projects/acme/web/members/all$", 503)
    for _ in range(2):
        connector = await harness.sync_incomplete()
        assert any(p.startswith("members who left: not checked") for p in connector.sync_problems)

    assert db.withdrawn_ids() == []
    assert absent_ids(harness) == set(), "a cut read records no absence"
    # The grant step still re-judged the issue against the rows it could read.
    assert "bob@example.com" not in db.access(BOB_ISSUE)


async def test_a_renamed_project_withdraws_nobody(harness, gitlab, db) -> None:
    build_acme(gitlab)
    harness.set_sync_filter("project_ids", "in", ["acme/web", "acme/platform/api"], "select")
    await harness.sync()

    # acme/web was renamed: its configured path answers 404 while the other project still reads.
    harness.set_sync_filter("project_ids", "in", ["acme/old-web", "acme/platform/api"], "select")
    for _ in range(3):
        # GitLab refused the path for good: the run names it to the admin and goes on, judging nobody.
        connector = await harness.sync()
        assert connector.sync_problems == []

    assert db.withdrawn_ids() == []
    assert "bob@example.com" in db.links


async def test_a_refused_project_beside_an_unread_one_is_reported(harness, gitlab, db) -> None:
    build_acme(gitlab)
    harness.set_sync_filter("project_ids", "in", ["acme/old-web", "acme/platform/api"], "select")
    gitlab.fail("GET", r"/projects/acme%2Fplatform%2Fapi/members/all$|/projects/acme/platform/api/members/all$", 503)

    connector = await harness.sync_incomplete()

    assert any(p.startswith("members who left: not checked") for p in connector.sync_problems)
    assert db.withdrawn_ids() == []


async def test_an_empty_member_list_withdraws_nobody(harness, gitlab, db) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    bobs_confidential_issue(gitlab)
    await harness.sync()

    # A token below the role that lists members gets 200 [] rather than an error.
    gitlab.fail("GET", r"/projects/[^/]+/members/all", 200, body=[])
    for _ in range(2):
        with contextlib.suppress(GitLabSyncIncompleteError):  # how the run reports itself is not checked here
            await harness.sync()

    assert db.withdrawn_ids() == []
    assert db.links.get("bob@example.com") == str(BOB)
    # Who may read the project is unknown: his confidential issue's exception is withheld, his link is not.
    assert not db.can_read("bob@example.com", BOB_ISSUE)


async def test_an_empty_project_read_beside_group_walks_is_a_cut(harness, gitlab, db) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    harness.set_sync_filter("group_ids", "not_in", ["nothing-excluded"])
    await harness.sync()
    assert "bob@example.com" in db.group_access(f"{WEB}-work-items")

    gitlab.fail("GET", r"/projects/(11|acme%2Fweb|acme/web)/members/all", 200, body=[])
    for _ in range(2):
        with contextlib.suppress(GitLabSyncIncompleteError):  # how the run reports itself is not checked here
            await harness.sync()

    assert absent_ids(harness) == set()
    assert db.withdrawn_ids() == []
    assert "bob@example.com" in db.group_access(f"{WEB}-work-items")


async def test_an_empty_group_member_read_leaves_the_member_ids_incomplete(harness, gitlab, db) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    harness.set_sync_filter("group_ids", "not_in", ["nothing-excluded"])
    # A group's members/all holds at least its owners: an empty answer is unknown, not nobody.
    gitlab.fail("GET", r"/groups/[^/]+/members/all", 200, body=[])

    connector = await harness.sync_incomplete()

    assert connector.users._member_ids_complete is False


async def test_an_unlicensed_run_withdraws_and_rejudges_nothing(harness, gitlab, db) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    bobs_confidential_issue(gitlab)
    await harness.sync()
    db.unlicensed = True
    db.fail_link_reads = True  # any read of the links would fail the run: none must happen
    del gitlab.projects[WEB].members[BOB]

    for _ in range(3):
        await harness.sync()

    assert db.withdrawals == []
    assert db.permission_rewrites == []


async def test_a_stale_reindex_grant_is_removed_next_run(harness, gitlab, db) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    bobs_confidential_issue(gitlab)
    await harness.sync()
    del gitlab.projects[WEB].members[BOB]
    await harness.sync()
    await harness.sync()
    assert db.withdrawn_ids(drop_grants=True) == [str(BOB)]

    # A reindex that read the members before bob left writes his exception again after the withdrawal.
    stale = Permission(email="bob@example.com", type=PermissionType.READ, entity_type=EntityType.USER)
    db.record_permissions[BOB_ISSUE].append(stale)
    assert not db.can_read("bob@example.com", BOB_ISSUE), "no link: the grant reaches nobody"

    await harness.sync()
    assert "bob@example.com" not in db.access(BOB_ISSUE)


async def test_a_stale_reindex_grant_while_held_lasts_one_run(harness, gitlab, db) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    bobs_confidential_issue(gitlab)
    leavers = list(range(100, 112))
    for uid in leavers:
        gitlab.add_user(uid, f"guest{uid}", email=f"guest{uid}@example.com")
        gitlab.projects[WEB].members[uid] = GUEST
    await harness.sync()
    for uid in (BOB, *leavers):
        del gitlab.projects[WEB].members[uid]
    await harness.sync()
    await harness.sync()
    assert db.withdrawn_ids() == [], "many gone at once: held"

    stale = Permission(email="bob@example.com", type=PermissionType.READ, entity_type=EntityType.USER)
    db.record_permissions[BOB_ISSUE].append(stale)
    assert db.can_read("bob@example.com", BOB_ISSUE)

    await harness.sync()
    assert not db.can_read("bob@example.com", BOB_ISSUE)


async def test_a_member_one_listing_misses_loses_nothing_lasting(harness, gitlab, db) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    bobs_confidential_issue(gitlab)
    await harness.sync()

    # Two rows per page. While page 1 of acme/web's members/all is read, alice leaves the parent group: every later
    # row moves up one place and the row that was first on page 2 is never served.
    gitlab.max_per_page = 2
    real_handle = gitlab.handle

    def handle(method, raw_path, query, headers, body, *a, **kw):  # noqa: ANN202
        reply = real_handle(method, raw_path, query, headers, body, *a, **kw)
        if method.upper() == "GET" and unquote(raw_path).endswith("/members/all"):
            # Every read this run, the user step's and the grant step's, loses bob the same way.
            if "page=2" in (query or ""):
                gitlab.groups["acme"].members[ALICE] = REPORTER
            else:
                gitlab.groups["acme"].members.pop(ALICE, None)
        return reply

    gitlab.handle = handle
    await harness.sync()
    gitlab.handle = real_handle
    gitlab.max_per_page = 100
    gitlab.groups["acme"].members[ALICE] = REPORTER
    assert absent_ids(harness) == {str(BOB)}, "the listing missed bob"
    assert "bob@example.com" not in db.access(BOB_ISSUE), "so did the grant step"
    assert db.withdrawn_ids() == [], "one read is not proof"

    await harness.sync()
    await harness.sync()

    assert db.withdrawn_ids() == []
    assert db.can_read("bob@example.com", BOB_ISSUE)
    # The next run lists bob again: his exception is back although the issue was never edited.
    assert absent_ids(harness) == set()


async def test_a_legacy_confidential_ticket_is_left_to_the_link_gate(harness, gitlab, db) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    bobs_confidential_issue(gitlab)
    await harness.sync()
    # Written before tickets stored their author's and assignees' ids: there is nothing to judge it by.
    db.records[BOB_ISSUE].reporter_source_id = None
    db.records[BOB_ISSUE].assignee_source_id = None
    del gitlab.projects[WEB].members[BOB]

    await harness.sync()
    assert "bob@example.com" in db.access(BOB_ISSUE)
    assert BOB_ISSUE not in db.permission_rewrites

    await harness.sync()
    assert "bob@example.com" not in db.links
    assert not db.can_read("bob@example.com", BOB_ISSUE)


async def test_a_token_authored_confidential_issue_never_resolves_the_token_id(harness, gitlab, db) -> None:
    build_acme(gitlab)  # ops-bot, the token's account, has no address: the creator stands in for it
    scope_to_web(harness)
    gitlab.add_issue(WEB, 7, "Scanner finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT)
    await harness.sync()
    scanner = str(WEB * 1000 + 7)
    before = db.access(scanner)

    db.creators["creator-1"] = "second@example.com"  # someone else authenticates the connector again
    await harness.sync()

    assert "second@example.com" not in {p.email for p in db.record_permissions.get(scanner, [])}
    assert all(call["email"] != "owner@example.com" for call in db.resolve_calls)
    assert db.access(scanner) >= {p for p in before if p != "owner@example.com"}

    gitlab.add_issue(WEB, 7, "Scanner finding, edited", "2026-09-08T10:00:00Z", confidential=True, author=BOT)
    await harness.sync()
    assert "second@example.com" not in {p.email for p in db.record_permissions.get(scanner, [])}
    assert "owner@example.com" not in {p.email for p in db.record_permissions.get(scanner, [])}


async def test_a_leaver_still_in_a_sibling_group_is_withdrawn(harness, gitlab, db) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    harness.set_sync_filter("group_ids", "not_in", ["nothing-excluded"])
    await harness.sync()
    assert db.links["bob@example.com"] == str(BOB)

    # bob leaves acme/web; a Reporter of the sibling acme/platform still reads nothing of acme/web.
    del gitlab.projects[WEB].members[BOB]
    gitlab.groups["acme/platform"].members[BOB] = REPORTER
    await harness.sync()
    await harness.sync()

    assert db.withdrawn_ids(drop_grants=True) == [str(BOB)]
    await harness.sync()
    assert "bob@example.com" not in db.links, "the group row does not link him again"


async def test_an_unknown_token_account_withdraws_nothing(harness, gitlab, db) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    await harness.sync()
    del gitlab.projects[WEB].members[BOB]

    gitlab.fail("GET", r"/api/v4/user$", 503)  # at init and in every run
    for _ in range(3):
        with contextlib.suppress(GitLabSyncIncompleteError):  # how the run reports itself is not checked here
            await harness.sync()

    assert db.withdrawn_ids() == []
    assert db.links["owner@example.com"] == str(BOT), "the stand-in on the token id is kept"


async def test_a_former_token_account_is_an_ordinary_member(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.token_for(ALICE)  # the connector first ran on alice's own token
    scope_to_web(harness)
    gitlab.add_issue(WEB, 3, "Alice's note", "2026-09-03T10:00:00Z", confidential=True, author=ALICE)
    gitlab.add_issue(WEB, 4, "Later work", "2026-09-04T10:00:00Z", author=ALICE)
    await harness.sync()

    gitlab.token_for(BOT)  # then on the ops-bot token
    await harness.sync()
    await harness.sync()

    # Her old token id is resolved only to the address her own row shows.
    assert db.links["alice@example.com"] == str(ALICE)
    assert "alice@example.com" in db.group_access(f"{WEB}-work-items")
    assert "alice@example.com" in db.group_access(f"{WEB}-confidential-work-items")
    assert db.can_read("alice@example.com", BOB_ISSUE)
    # Her own exception on the issue she wrote, not only her role's group.
    assert "alice@example.com" in {p.email for p in db.record_permissions[BOB_ISSUE]}

    del gitlab.groups["acme"].members[ALICE]
    await harness.sync()
    assert "alice@example.com" not in db.access(BOB_ISSUE)
    await harness.sync()
    assert db.withdrawn_ids(drop_grants=True) == [str(ALICE)]


async def test_an_account_the_token_signed_in_as_before_a_reauthorisation_is_withdrawn_when_she_leaves(
        harness, gitlab, db) -> None:
    """The token is replaced without the connector being started again: the account it signed in as at start-up is a
    former one from the first sync on the new token, not one it signs in as."""
    build_acme(gitlab)
    gitlab.token_for(ALICE)
    scope_to_web(harness)
    connector = await harness.sync()
    gitlab.token_for(BOT)
    await harness.sync(connector)

    del gitlab.groups["acme"].members[ALICE]
    await harness.sync(connector)
    await harness.sync(connector)
    assert str(ALICE) not in connector.current_token_ids()
    assert db.withdrawn_ids(drop_grants=True) == [str(ALICE)]


def alice_signs_in_first_with_a_private_address(gitlab) -> None:
    """The connector first ran on alice's admin token; GitLab shows her address to her own token and to admins only."""
    alice = gitlab.users[ALICE]
    alice.public_email, alice.private_email, alice.is_admin = None, "alice@corp.example", True
    gitlab.token_for(ALICE)


def token_id_key(gitlab_id: int) -> str:
    return f"{TOKEN_IDS_KEY.format(connector_id=CONNECTOR_ID)}{gitlab_id}"


async def test_the_first_run_keeps_the_addresses_of_the_account_it_signs_in_as(harness, gitlab, db) -> None:
    build_acme(gitlab)
    alice_signs_in_first_with_a_private_address(gitlab)
    scope_to_web(harness)

    await harness.sync()

    assert harness.config.configs[token_id_key(ALICE)] == ["alice@corp.example"]


async def test_a_former_token_holder_with_a_private_address_keeps_member_access(harness, gitlab, db) -> None:
    build_acme(gitlab)
    alice_signs_in_first_with_a_private_address(gitlab)
    scope_to_web(harness)
    gitlab.add_issue(WEB, 3, "Alice's note", "2026-09-03T10:00:00Z", confidential=True, author=ALICE)
    gitlab.add_issue(WEB, 4, "Later work", "2026-09-04T10:00:00Z", author=ALICE)
    await harness.sync()
    assert db.links["alice@corp.example"] == str(ALICE)

    gitlab.token_for(BOT)  # the ops-bot is no admin: alice's row now shows no address
    for _ in range(3):
        await harness.sync()

    assert db.withdrawn_ids() == []
    assert db.links["alice@corp.example"] == str(ALICE)
    assert "alice@corp.example" in db.group_access(f"{WEB}-work-items")
    assert "alice@corp.example" in db.group_access(f"{WEB}-confidential-work-items")
    assert "alice@corp.example" in {p.email for p in db.record_permissions[BOB_ISSUE]}, "her own exception is kept"


async def test_an_unreadable_former_token_address_checks_no_leaver_and_no_confidential_issue(harness, gitlab,
                                                                                            db) -> None:
    build_acme(gitlab)
    alice_signs_in_first_with_a_private_address(gitlab)
    scope_to_web(harness)
    bobs_confidential_issue(gitlab)
    await harness.sync()
    gitlab.token_for(BOT)
    await harness.sync()
    del gitlab.projects[WEB].members[BOB]
    harness.config.fail_paths.add(token_id_key(ALICE))

    for _ in range(3):
        connector = await harness.sync_incomplete()
        assert any(p.startswith("members who left: not checked") for p in connector.sync_problems)
        assert any(p.startswith("confidential issues of project acme/web: not checked") for p in connector.sync_problems)

    assert db.withdrawals == []
    assert absent_ids(harness) == set()
    assert db.can_read("bob@example.com", BOB_ISSUE)


async def test_scope_narrowing_on_upgrade_unlinks_without_removing_access(harness, gitlab, db, notices) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    harness.set_sync_filter("group_ids", "not_in", ["nothing-excluded"])
    siblings = list(range(200, 220))
    for uid in siblings:
        gitlab.add_user(uid, f"dev{uid}", email=f"dev{uid}@example.com")
        gitlab.groups["acme/platform"].members[uid] = REPORTER
    # Linked by an earlier version, which linked every row the group walks listed.
    emails = {str(uid): f"dev{uid}@example.com" for uid in siblings} | {str(CAROL): "carol@example.com"}
    for uid, email in emails.items():
        db.links[email] = uid
    # One read cannot tell a group-only user from a member it missed: a grant it does not rewrite stays.
    kept = Permission(email="dev200@example.com", type=PermissionType.READ, entity_type=EntityType.USER)
    db.record_permissions["not-rewritten-by-this-sync"] = [kept]
    grants_before = {k: list(v) for k, v in db.record_permissions.items()}

    await harness.sync()

    assert set(db.withdrawn_ids(drop_grants=False)) == {f"creator_stale_{user_key(e)}" for e in emails.values()}
    assert db.withdrawn_ids(drop_grants=True) == []
    assert "dev200@example.com" not in db.links
    assert db.record_permissions["not-rewritten-by-this-sync"] == [kept]
    assert [n for n in notices if "outside the project" in n["title"]] and len(notices) == 1
    assert absent_ids(harness) == set(), "they are not leavers: no absence, no hold"
    assert all(db.record_permissions.get(k) == v for k, v in grants_before.items())

    await harness.sync()
    assert len(db.withdrawals) == 1, "once per connector"


def direct_grants(db, record: str) -> set[str]:
    return {str(p.email or f"group:{p.external_id}").lower() for p in db.record_permissions.get(record, [])}


async def test_no_confidential_issue_is_granted_while_the_token_account_and_its_past_ids_are_unknown(
        harness, gitlab, db) -> None:
    build_acme(gitlab)  # ops-bot, the token's account, has no address: the creator stands in on its id
    scope_to_web(harness)
    gitlab.add_issue(WEB, 7, "Scanner finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT)
    gitlab.add_issue(WEB, 8, "Later work", "2026-09-08T10:00:00Z", author=ALICE)
    await harness.sync()
    scanner = str(WEB * 1000 + 7)
    before = direct_grants(db, scanner)

    # Nothing remembered yet, as on the first runs of this version; someone else authenticates; GET /user is down.
    for key in [k for k in harness.config.configs if k.startswith(TOKEN_IDS_KEY.format(connector_id=CONNECTOR_ID))]:
        del harness.config.configs[key]
    db.creators["creator-1"] = "second@example.com"
    gitlab.fail("GET", r"/api/v4/user$", 503)
    connector = await harness.sync_incomplete()
    assert any("not checked, the accounts the connector signs in as could not be read" in p
               for p in connector.sync_problems)
    assert direct_grants(db, scanner) - before == set()

    gitlab.clear_faults()
    await harness.sync()
    assert direct_grants(db, scanner) - before == set(), "nothing granted then is kept by a later run"
    assert not db.can_read("owner@example.com", scanner)


async def test_a_member_list_refused_while_the_project_reads_is_a_sync_problem_every_run(harness, gitlab, db) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    bobs_confidential_issue(gitlab)
    await harness.sync()
    assert "bob@example.com" in direct_grants(db, BOB_ISSUE)

    # A token may read a project but not its members: members/all answers 403, the project and its issues read.
    del gitlab.projects[WEB].members[BOB]
    gitlab.fail("GET", r"^/api/v4/projects/(acme/web|acme%2Fweb|11)/members/all$", 403)
    for _ in range(3):
        connector = await harness.sync_incomplete()
        assert any(p.startswith("members who left: not checked") for p in connector.sync_problems)
        assert any(p.startswith("members of project acme/web:") for p in connector.sync_problems)
    assert db.withdrawn_ids() == []
    # Who may read the project is unknown: bob's exception is withheld rather than kept.
    assert "bob@example.com" not in direct_grants(db, BOB_ISSUE)


async def test_a_project_that_answers_404_itself_is_named_once_not_failed_every_run(harness, gitlab, db) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    await harness.sync()

    gitlab.fail("GET", r"^/api/v4/projects/(acme/web|acme%2Fweb|11)(/members/all)?$", 404)
    try:
        first = await harness.sync()
    except GitLabSyncIncompleteError:
        first = harness.connectors[-1]
    second = await harness.sync()  # the project still answers 404: this run does not fail

    for connector in (first, second):
        assert not any(p.startswith("members who left") for p in connector.sync_problems)
    assert db.withdrawn_ids() == []


async def test_a_member_page_that_comes_back_empty_part_way_withdraws_nobody(harness, gitlab, db) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    await harness.sync()
    gitlab.max_per_page = 2
    real_page = gitlab._offset_page

    def empty_after_the_first(items, req, raw_path):  # noqa: ANN202
        if unquote(raw_path).endswith("/members/all") and int(req.params.get("page") or 1) >= 2:
            return real_page([], req, raw_path)  # 200 [] and no next link: the walk would look whole
        return real_page(items, req, raw_path)

    gitlab._offset_page = empty_after_the_first
    for _ in range(3):
        connector = await harness.sync_incomplete()
        assert any(p.startswith("members who left: not checked") for p in connector.sync_problems)
    assert db.withdrawn_ids() == []
    assert absent_ids(harness) == set()


async def test_a_grant_an_earlier_version_stored_on_a_token_authored_issue_is_kept(harness, gitlab, db) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    gitlab.add_issue(WEB, 7, "Scanner finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT)
    gitlab.add_issue(WEB, 8, "Later work", "2026-09-08T10:00:00Z", author=ALICE)
    await harness.sync()
    scanner = str(WEB * 1000 + 7)
    # Resolved before the token's id was protected: whoever holds it may be the token account's own user.
    db.record_permissions.setdefault(scanner, []).append(
        Permission(email="owner@example.com", type=PermissionType.OWNER, entity_type=EntityType.USER))

    await harness.sync()

    assert "owner@example.com" in direct_grants(db, scanner)


async def test_a_deactivated_member_named_on_a_stored_issue_gets_no_new_grant(harness, gitlab, db) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    gitlab.projects[WEB].members[CAROL] = REPORTER
    bobs_confidential_issue(gitlab)
    await harness.sync()

    # Assigned when she could still sign in, and synced then; her account is deactivated since.
    db.records[BOB_ISSUE].assignee_source_id = [str(CAROL)]
    gitlab.users[CAROL].state = "deactivated"
    await harness.sync()

    assert {"carol@example.com", f"group:{CAROL}"}.isdisjoint(direct_grants(db, BOB_ISSUE))
    assert "bob@example.com" in direct_grants(db, BOB_ISSUE)


async def test_a_former_token_id_never_grants_an_address_gitlab_never_showed_for_it(
        harness, gitlab, db, monkeypatch) -> None:
    build_acme(gitlab)
    gitlab.token_for(ALICE)
    scope_to_web(harness)
    gitlab.add_issue(WEB, 3, "Alice's note", "2026-09-03T10:00:00Z", confidential=True, author=ALICE)
    gitlab.add_issue(WEB, 4, "Later work", "2026-09-04T10:00:00Z", author=ALICE)
    await harness.sync()
    gitlab.token_for(BOT)
    await harness.sync()
    assert "alice@example.com" in direct_grants(db, BOB_ISSUE)

    real = db.get_user_by_source_id

    async def answers_the_creator_stub(source_user_id, connector_id, **kw):  # noqa: ANN202
        # A store that picks any of the users linked under an id may answer the creator's stub on her old token id.
        if str(source_user_id) == str(ALICE):
            return SimpleNamespace(id=user_key("owner@example.com"), email="owner@example.com")
        return await real(source_user_id, connector_id, **kw)

    monkeypatch.setattr(db, "get_user_by_source_id", answers_the_creator_stub)
    await harness.sync()

    assert "owner@example.com" not in direct_grants(db, BOB_ISSUE)
    assert "alice@example.com" in direct_grants(db, BOB_ISSUE), "her own grant is not taken for the stub's"


async def test_a_former_token_holder_keeps_her_own_exception_through_a_failed_member_read(
        harness, gitlab, db, monkeypatch) -> None:
    build_acme(gitlab)
    gitlab.token_for(ALICE)
    scope_to_web(harness)
    gitlab.add_issue(WEB, 3, "Alice's note", "2026-09-03T10:00:00Z", confidential=True, author=ALICE)
    gitlab.add_issue(WEB, 4, "Later work", "2026-09-04T10:00:00Z", author=CAROL)
    await harness.sync()
    gitlab.token_for(BOT)
    await harness.sync()
    real = db.get_user_by_source_id

    async def answers_the_creator_stub(source_user_id, connector_id, **kw):  # noqa: ANN202
        if str(source_user_id) == str(ALICE):
            return SimpleNamespace(id=user_key("owner@example.com"), email="owner@example.com")
        return await real(source_user_id, connector_id, **kw)

    monkeypatch.setattr(db, "get_user_by_source_id", answers_the_creator_stub)
    await harness.sync()
    assert "alice@example.com" in direct_grants(db, BOB_ISSUE)

    # A run with readers can only add to her ticket, which names her old token id: one withholding would be for good.
    gitlab.fail("GET", r"^/api/v4/projects/(acme/web|acme%2Fweb|11)/members/all$", 503)
    connector = await harness.sync_incomplete()
    assert any(p.startswith("members of project acme/web:") for p in connector.sync_problems)
    assert "alice@example.com" in direct_grants(db, BOB_ISSUE), "not withheld by the failed read"
    gitlab.clear_faults()
    await harness.sync()
    await harness.sync()

    assert "owner@example.com" not in direct_grants(db, BOB_ISSUE)
    assert "alice@example.com" in direct_grants(db, BOB_ISSUE)


async def test_nothing_is_withheld_while_the_ids_the_token_signed_in_as_cannot_be_read(
        harness, gitlab, db, monkeypatch) -> None:
    build_acme(gitlab)
    gitlab.token_for(ALICE)
    scope_to_web(harness)
    gitlab.add_issue(WEB, 3, "Alice's note", "2026-09-03T10:00:00Z", confidential=True, author=ALICE)
    gitlab.add_issue(WEB, 4, "Later work", "2026-09-04T10:00:00Z", author=CAROL)
    await harness.sync()
    gitlab.token_for(BOT)
    await harness.sync()
    real = db.get_user_by_source_id

    async def answers_the_creator_stub(source_user_id, connector_id, **kw):  # noqa: ANN202
        if str(source_user_id) == str(ALICE):
            return SimpleNamespace(id=user_key("owner@example.com"), email="owner@example.com")
        return await real(source_user_id, connector_id, **kw)

    monkeypatch.setattr(db, "get_user_by_source_id", answers_the_creator_stub)
    await harness.sync()
    assert "alice@example.com" in direct_grants(db, BOB_ISSUE)

    # The member read and the read of her old token id fail in one run: her ticket cannot be told from any other.
    gitlab.fail("GET", r"^/api/v4/projects/(acme/web|acme%2Fweb|11)/members/all$", 503)
    harness.config.fail_paths.add(token_id_key(ALICE))
    connector = await harness.sync_incomplete()
    assert any("signs in as could not be read" in p for p in connector.sync_problems)
    assert "alice@example.com" in direct_grants(db, BOB_ISSUE), "nothing withheld that run"
    gitlab.clear_faults()
    harness.config.fail_paths.discard(token_id_key(ALICE))
    await harness.sync()
    await harness.sync()

    assert "alice@example.com" in direct_grants(db, BOB_ISSUE)


async def _former_token_holder_leaves_during_a_failed_member_read(harness, gitlab, db, *, scoped: bool) -> tuple[bool, str]:
    build_acme(gitlab)
    gitlab.token_for(ALICE)
    if scoped:
        scope_to_web(harness)
    gitlab.add_issue(WEB, 3, "Alice's note", "2026-09-03T10:00:00Z", confidential=True, author=ALICE)
    gitlab.add_issue(WEB, 4, "Later work", "2026-09-04T10:00:00Z", author=CAROL)
    await harness.sync()
    gitlab.token_for(BOT)
    await harness.sync()
    note = str(WEB * 1000 + 3)
    assert "alice@example.com" in direct_grants(db, note)
    del gitlab.groups["acme"].members[ALICE]  # she read acme/web through the group
    gitlab.fail("GET", r"^/api/v4/projects/(acme/web|acme%2Fweb|11)/members/all$", 503)
    with contextlib.suppress(GitLabSyncIncompleteError):
        await harness.sync()
    kept_while_unknown = "alice@example.com" in direct_grants(db, note)
    gitlab.clear_faults()
    for _ in range(3):
        with contextlib.suppress(GitLabSyncIncompleteError):
            await harness.sync()
    return kept_while_unknown, note


@pytest.mark.parametrize("scoped", [True, False], ids=["filtered", "unfiltered"])
async def test_a_leaver_who_once_held_the_token_loses_her_exception_after_a_failed_member_read(
        harness, gitlab, db, scoped) -> None:
    kept_while_unknown, note = await _former_token_holder_leaves_during_a_failed_member_read(
        harness, gitlab, db, scoped=scoped)

    assert kept_while_unknown, "a run that cannot read the members leaves her ticket as it is"
    assert "alice@example.com" not in direct_grants(db, note)
    assert not db.can_read("alice@example.com", note)


async def test_the_one_time_unlinking_notice_does_not_say_nothing_was_removed_from_a_member_who_left(
        harness, gitlab, db, notices) -> None:
    build_acme(gitlab)
    scope_to_web(harness)
    harness.set_sync_filter("group_ids", "not_in", ["nothing-excluded"])
    bobs_confidential_issue(gitlab)
    await harness.sync()
    for key in [k for k in harness.config.configs if k.endswith("/gitlabScopeNarrowed")]:
        del harness.config.configs[key]
    notices.clear()

    # On the run that narrows the scope, bob has just left acme/web for the sibling acme/platform.
    del gitlab.projects[WEB].members[BOB]
    gitlab.groups["acme/platform"].members[BOB] = REPORTER
    await harness.sync()

    [notice] = [n for n in notices if "outside the project" in str(n.get("title", ""))]
    assert notice["message"].startswith("1 user linked")
    assert "no access was removed" not in notice["message"]
    assert not db.can_read("bob@example.com", BOB_ISSUE)
