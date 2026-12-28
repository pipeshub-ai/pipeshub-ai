"""The grant step re-judges every stored confidential issue against the members it just read: who wrote or is
assigned an issue keeps their own grant while they can read the project, and loses it once they cannot. It fails
closed: a ticket it cannot judge keeps its grants, and a run removes only so many."""

from __future__ import annotations

import contextlib

import pytest
from gitlab_server_fake import GUEST, REPORTER
from gitlab_world import ALICE, BOB, BOT, CAROL, CONNECTOR_ID, DAVE, WEB, build_acme

from app.connectors.sources.gitlab.connector import (
    GitLabConnector,
    GitLabSyncIncompleteError,
)
from app.ee.permission_sync.gitlab import REMOVALS_LIMITED_KEY, _edge_principal, _Ticket
from app.models.permission import EntityType, Permission, PermissionType
from app.services.notification.types import NotificationOutcome


def scope_to_web(harness) -> None:
    harness.set_sync_filter("project_ids", "in", ["acme/web"], "select")


def bobs_issues(gitlab, count: int) -> list[str]:
    """bob's confidential issues, and a later one that holds the checkpoint so the issue step leaves them alone."""
    for iid in range(1, count + 1):
        gitlab.add_issue(WEB, iid, f"secret {iid}", f"2026-09-01T10:{iid:02d}:00Z", confidential=True, author=BOB)
    gitlab.add_issue(WEB, 99, "later", "2026-09-02T10:00:00Z", author=BOB)
    return [str(WEB * 1000 + iid) for iid in range(1, count + 1)]


def holding_emails(db, key: str) -> set[str]:
    return {str(p.email) for p in db.record_permissions.get(key, []) if p.email}


def holding(db, email: str, keys: list[str]) -> list[str]:
    return [k for k in keys if email in {p.email for p in db.record_permissions.get(k, [])}]


class TestRejudgeConfidentialExceptions:
    async def test_a_failed_read_writes_nothing(self, harness, gitlab, db) -> None:
        build_acme(gitlab)
        scope_to_web(harness)
        keys = bobs_issues(gitlab, 2)
        await harness.sync()
        del gitlab.projects[WEB].members[BOB]

        connector = await harness.connector()
        connector.data_store_provider.fail_reads = True
        await harness.sync_incomplete(connector)

        assert db.permission_rewrites == []
        assert holding(db, "bob@example.com", keys) == keys

    async def test_a_lookup_error_keeps_the_ticket(self, harness, gitlab, db) -> None:
        build_acme(gitlab)
        scope_to_web(harness)
        gitlab.add_user(6, "erin", email="erin@example.com")
        gitlab.projects[WEB].members[6] = 10
        gitlab.add_issue(WEB, 1, "secret", "2026-09-01T10:00:00Z", confidential=True, author=6, assignees=(BOB,))
        gitlab.add_issue(WEB, 99, "later", "2026-09-02T10:00:00Z", author=6)
        await harness.sync()
        del gitlab.projects[WEB].members[BOB]

        connector = await harness.connector()
        real = connector.projects._exception_holder

        async def failing(user_id: str) -> object:
            if user_id == "6":
                raise ConnectionError("graph unavailable")
            return await real(user_id)

        connector.projects._exception_holder = failing
        await harness.sync_incomplete(connector)

        assert "bob@example.com" in db.access("11001"), "kept whole: who may read it could not be worked out"

    async def test_an_unmappable_stored_grant_is_kept_and_only_the_leavers_grant_goes(self, harness, gitlab, db) -> None:
        build_acme(gitlab)
        scope_to_web(harness)
        keys = bobs_issues(gitlab, 1)
        await harness.sync()
        org_grant = Permission(type=PermissionType.READ, entity_type=EntityType.ORG)
        db.record_permissions[keys[0]].append(org_grant)
        del gitlab.projects[WEB].members[BOB]

        await harness.sync_incomplete()

        assert keys[0] not in db.permission_rewrites, "a rewrite would drop the grant this run cannot name"
        assert org_grant in db.record_permissions[keys[0]]
        assert holding(db, "bob@example.com", keys) == []

    async def test_a_ticket_that_may_only_gain_grants_gets_its_missing_reader(self, harness, gitlab, db) -> None:
        build_acme(gitlab)
        scope_to_web(harness)
        gitlab.add_user(6, "erin", email="erin@example.com")  # assigned before she joined the project
        gitlab.add_issue(WEB, 1, "secret", "2026-09-01T10:00:00Z", confidential=True, author=BOB, assignees=(6,))
        gitlab.add_issue(WEB, 99, "later", "2026-09-02T10:00:00Z", author=BOB)
        await harness.sync()
        assert "erin@example.com" not in db.access("11001")
        org_grant = Permission(type=PermissionType.READ, entity_type=EntityType.ORG)
        db.record_permissions["11001"].append(org_grant)  # a grant this run cannot name, so nothing is rewritten

        gitlab.projects[WEB].members[6] = 10
        await harness.sync_incomplete()

        assert "11001" not in db.permission_rewrites
        assert db.permission_adds == ["11001"]
        assert {"bob@example.com", "erin@example.com"} <= db.access("11001")
        assert org_grant in db.record_permissions["11001"]

        await harness.sync_incomplete()
        assert db.permission_adds == ["11001"], "added once"

    async def test_it_fails_closed_and_holds_mass_removals(self, harness, gitlab, db, notices) -> None:
        build_acme(gitlab)
        scope_to_web(harness)
        keys = bobs_issues(gitlab, 25)
        await harness.sync()
        assert holding(db, "bob@example.com", keys) == keys

        # A defect that resolves nobody computes the same removals every run: no run applies more than the ceiling.
        async def nobody(_user_id: str) -> None:
            return None

        for left in (15, 5):
            connector = await harness.connector()
            connector.projects._exception_holder = nobody
            await harness.sync(connector)
            assert len(holding(db, "bob@example.com", keys)) == left

        limited = [n for n in notices if "confidential" in n["message"].lower()]
        assert len(limited) == 1, "told once; the count of runs changed within the day"
        assert harness.checkpoints.points[REMOVALS_LIMITED_KEY.format(project_id=WEB)]["runs"] == 3

    async def test_a_removals_notice_that_did_not_go_out_is_sent_next_run(
        self, harness, gitlab, db, notices, monkeypatch
    ) -> None:
        build_acme(gitlab)
        scope_to_web(harness)
        keys = bobs_issues(gitlab, 25)
        await harness.sync()

        async def nobody(_user_id: str) -> None:
            return None

        outcomes = [NotificationOutcome.FAILED]

        async def notify_and_wait(_self, **kwargs) -> NotificationOutcome:
            outcome = outcomes.pop(0) if outcomes else NotificationOutcome.SENT
            if outcome is NotificationOutcome.SENT:
                notices.append(kwargs)
            return outcome

        monkeypatch.setattr(GitLabConnector, "notify_and_wait", notify_and_wait)
        told = REMOVALS_LIMITED_KEY.format(project_id=WEB)
        for left, runs in ((15, None), (5, 2)):
            connector = await harness.connector()
            connector.projects._exception_holder = nobody
            await harness.sync(connector)
            assert len(holding(db, "bob@example.com", keys)) == left
            assert (harness.checkpoints.points.get(told) or {}).get("runs") == runs
        assert len([n for n in notices if "confidential" in n["message"].lower()]) == 1

    async def test_a_ticket_past_the_removal_cap_still_gets_the_grants_it_lacks(self, harness, gitlab, db) -> None:
        build_acme(gitlab)
        scope_to_web(harness)
        authors = list(range(300, 330))
        for uid in authors:
            gitlab.add_user(uid, f"g{uid}", email=f"g{uid}@example.com")
            gitlab.projects[WEB].members[uid] = GUEST
            gitlab.add_issue(WEB, uid, f"note {uid}", "2026-09-03T10:00:00Z", confidential=True, author=uid)
        gitlab.add_issue(WEB, 99, "later", "2026-09-04T10:00:00Z", author=BOB)
        gitlab.add_user(400, "newbie", email="newbie@example.com")
        await harness.sync()
        # The ticket written last (by store key) names newbie, as an edit synced before this run left it.
        by_key = {r.id: ext for ext, r in db.records.items()
                  if getattr(r, "reporter_source_id", None) in {str(u) for u in authors}}
        last = by_key[max(by_key)]
        db.records[last].assignee_source_id = ["400"]
        for uid in authors:
            del gitlab.projects[WEB].members[uid]
        gitlab.projects[WEB].members[400] = GUEST

        await harness.sync()

        assert "newbie@example.com" in holding_emails(db, last)
        assert len([k for k in by_key.values() if not holding_emails(db, k) - {"newbie@example.com"}]) == 10, (
            "the cap still holds back the other removals")

    async def test_the_diff_resolves_as_the_write_does(self, harness, gitlab, db) -> None:
        build_acme(gitlab)
        scope_to_web(harness)
        [key] = bobs_issues(gitlab, 1)
        await harness.sync()
        db.resolve_calls.clear()

        await harness.sync()

        assert db.resolve_calls, "the stored grants were compared with the wanted ones"
        assert all(not call["create_if_missing"] for call in db.resolve_calls)
        written = {(CONNECTOR_ID, p.external_id) for p in db.record_permissions[key]}
        assert {call["account"] for call in db.resolve_calls} == written

    async def test_unknown_readers_withhold_every_exception_until_a_run_reads_them(self, harness, gitlab, db) -> None:
        build_acme(gitlab)
        scope_to_web(harness)
        keys = bobs_issues(gitlab, 12)
        await harness.sync()
        assert holding(db, "bob@example.com", keys) == keys

        gitlab.fail("GET", rf"/projects/{WEB}/members/all", 200, body=[], times=1)
        connector = await harness.sync_incomplete()
        assert WEB in connector._project_readers_unknown
        assert any("GitLab listed none" in p and "withheld" in p for p in connector.sync_problems)
        # Past the cap on removals: it guards against members read wrong, and none were read.
        assert holding(db, "bob@example.com", keys) == []

        await harness.sync(connector)
        assert WEB not in connector._project_readers_unknown
        assert holding(db, "bob@example.com", keys) == keys, "bob is still a member: his exceptions come back"

    async def test_an_empty_member_list_with_unread_token_ids_says_the_access_was_not_checked(
            self, harness, gitlab, db) -> None:
        build_acme(gitlab)
        scope_to_web(harness)
        keys = bobs_issues(gitlab, 2)
        await harness.sync()

        gitlab.fail("GET", rf"/projects/{WEB}/members/all", 200, body=[], times=1)
        harness.config.fail_lists = True  # the ids the token signed in as cannot be read
        connector = await harness.sync_incomplete()

        listed_none = [p for p in connector.sync_problems if "GitLab listed none" in p]
        assert listed_none and all("access was not checked" in p and "withheld" not in p for p in listed_none)
        assert holding(db, "bob@example.com", keys) == keys, "nothing was withheld"


@pytest.mark.parametrize(("edge", "principal"), [
    ({"from_collection": "users", "from_id": "u1"}, "users/u1"),                    # Neo4j
    ({"_from": "groups/g1"}, "groups/g1"),                                         # ArangoDB
    ({"from_collection": "sourceAccounts", "from_id": "a1"}, "sourceAccounts/a1"),
    ({"_from": "users/u1", "from_collection": "users", "from_id": "u1"}, "users/u1"),  # PostgreSQL
    ({"from_collection": "organizations", "from_id": "o1"}, None),
    ({"_from": "organizations/o1"}, None),
    ({"from_collection": "users", "from_id": ""}, None),
    ({"_from": "users/a/b"}, None),
    ({}, None),
])
def test_every_stores_permission_edge_names_its_principal(edge: dict, principal: str | None) -> None:
    assert _edge_principal(edge) == principal


def test_a_grant_is_added_only_for_a_principal_with_no_stored_edge() -> None:
    # Every store keeps one edge per principal and record: adding a second would rewrite the first one's role.
    ticket = _Ticket(key="k", ids={"3"}, stored={("users/u1", "READ")}, unmappable=True, add_only=True,
                     wanted_edges={("users/u1", "OWNER"), ("users/u2", "READ")})
    assert ticket.new_principal_adds == {("users/u2", "READ")}
    assert not ticket.writable_as_wanted


def direct_grants(db, key: str) -> set[str]:
    return {str(p.email or f"group:{p.external_id}").lower() for p in db.record_permissions.get(key, [])}


async def runs(harness, count: int) -> None:
    for _ in range(count):
        with contextlib.suppress(GitLabSyncIncompleteError):  # how the run reports itself is not checked here
            await harness.sync()


async def token_authored_and_assigned_to(harness, gitlab, assignee: int, *, scoped: bool) -> str:
    build_acme(gitlab)
    gitlab.projects[WEB].members[CAROL] = REPORTER
    if scoped:
        scope_to_web(harness)
    gitlab.add_issue(WEB, 7, "Scanner finding", "2026-09-07T10:00:00Z", confidential=True, author=BOT,
                     assignees=[assignee])
    gitlab.add_issue(WEB, 8, "Later work", "2026-09-08T10:00:00Z", author=CAROL)
    await harness.sync()
    return str(WEB * 1000 + 7)


class TestOnlyTheProtectedGrantsStay:
    """A ticket naming an id whose grant this run must not remove (the token's, a dormant holder's) keeps that grant
    only: a leaver it also names loses theirs, also where the leaver step does not run or never withdraws them."""

    @pytest.mark.parametrize("scoped", [True, False], ids=["filtered", "unfiltered"])
    async def test_a_leaver_assigned_to_a_token_authored_issue_loses_it(self, harness, gitlab, db, scoped) -> None:
        scanner = await token_authored_and_assigned_to(harness, gitlab, BOB, scoped=scoped)
        db.record_permissions[scanner].append(
            Permission(email="owner@example.com", type=PermissionType.OWNER, entity_type=EntityType.USER))
        assert "bob@example.com" in direct_grants(db, scanner)

        del gitlab.projects[WEB].members[BOB]
        await runs(harness, 3)

        assert "bob@example.com" not in direct_grants(db, scanner)
        assert not db.can_read("bob@example.com", scanner)
        assert "owner@example.com" in direct_grants(db, scanner), "the grant the token's id may own stays"

    async def test_a_leaver_without_an_address_loses_their_pseudo_groups_grant(self, harness, gitlab, db) -> None:
        scanner = await token_authored_and_assigned_to(harness, gitlab, DAVE, scoped=True)
        assert f"group:{DAVE}" in direct_grants(db, scanner)

        del gitlab.projects[WEB].members[DAVE]
        await runs(harness, 3)

        assert f"group:{DAVE}" not in direct_grants(db, scanner)

    async def test_a_leaver_assigned_to_a_dormant_authors_issue_loses_it(self, harness, gitlab, db) -> None:
        build_acme(gitlab)
        gitlab.projects[WEB].members[CAROL] = REPORTER
        gitlab.add_issue(WEB, 3, "Carol's note", "2026-09-03T10:00:00Z", confidential=True, author=CAROL,
                         assignees=[BOB])
        gitlab.add_issue(WEB, 4, "Later work", "2026-09-04T10:00:00Z", author=ALICE)
        await harness.sync()
        note = str(WEB * 1000 + 3)
        assert {"bob@example.com", "carol@example.com"} <= direct_grants(db, note)

        gitlab.users[CAROL].state = "deactivated"
        del gitlab.projects[WEB].members[BOB]
        await runs(harness, 3)

        assert "bob@example.com" not in direct_grants(db, note)
        assert "carol@example.com" in direct_grants(db, note), "the dormant author keeps hers"
