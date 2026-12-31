"""For every user and record, PipesHub's answer must equal GitLab's."""

import contextlib

import pytest
import requests

from app.config.constants.arangodb import CollectionNames
from tests.integration.gitlab_simulated.glsim.model import Membership
from tests.integration.gitlab_simulated.helpers import ends, fail, pid


async def test_role_matrix(world, org) -> None:
    """Guest: issues. Planner: also confidential issues. Reporter and up: code and merge
    requests too. Outsider: nothing."""
    gl, p = world.gl, org["project"]
    gl.add_issue(p, "Open issue", author=org["dev"])
    gl.add_issue(p, "Secret issue", author=org["dev"], confidential=True)
    gl.add_mr(p, "MR", author=org["dev"])
    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff


async def test_confidential_issue_author_and_assignee_keep_access(world, org) -> None:
    gl, p = world.gl, org["project"]
    guest2 = gl.add_user("gina", world.email("gina"))
    p.members[guest2.id] = Membership(10)
    await world.add_pipeshub_user(guest2.email)
    gl.add_issue(p, "Reported by a guest", author=org["gus"], confidential=True)
    gl.add_issue(p, "Assigned to a guest", author=org["dev"], confidential=True, assignees=[guest2])
    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff


async def test_issue_made_confidential_then_public_again(world, org) -> None:
    gl, p = world.gl, org["project"]
    issue = gl.add_issue(p, "Flip", author=org["dev"])
    await world.sync()
    issue.confidential = True
    gl.touch(issue)
    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff
    issue.confidential = False
    gl.touch(issue)
    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff


async def test_internal_note_is_not_shown_to_guests(world, org) -> None:
    """Internal notes are for Planner and up. A guest who can read the issue must not
    read its internal notes through PipesHub."""
    gl, p = world.gl, org["project"]
    issue = gl.add_issue(p, "Customer report", author=org["dev"], description="public text")
    gl.add_note(issue, "INTERNAL: the customer is Acme Bank, contract 4471", author=org["maya"], internal=True)
    gl.add_note(issue, "public reply", author=org["maya"])
    await world.sync()
    record = str(issue.id)
    assert record in await world.visible_to(org["gus"].email)
    text = await world.stream_text(record)
    assert "public reply" in text
    assert "contract 4471" not in text, "an internal note is indexed into a record guests can read"


async def test_attachment_in_an_internal_note_is_not_shown_to_guests(world, org) -> None:
    gl, p = world.gl, org["project"]
    href = gl.add_upload(p, "contract.pdf", b"%PDF confidential contract")
    issue = gl.add_issue(p, "Report", author=org["dev"])
    gl.add_note(issue, f"internal copy [contract]({href})", author=org["maya"], internal=True)
    await world.sync()
    diff = await world.diff()
    assert not diff.over, diff


async def test_blocked_user_loses_access(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.add_issue(p, "Issue", author=org["dev"])
    gl.add_mr(p, "MR", author=org["dev"])
    await world.sync()
    org["dev"].state = "blocked"
    await world.sync()
    assert not await world.visible_to(org["dev"].email), "a blocked GitLab user still reads the project"
    diff = await world.diff()
    assert diff.clean(), diff


async def test_deactivated_and_banned_users_have_no_access(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.add_issue(p, "Issue", author=org["dev"])
    org["rita"].state = "deactivated"
    org["gus"].state = "banned"
    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff


async def test_pending_member_awaiting_a_seat_has_no_access(world, org) -> None:
    """A member over the seat limit is ``awaiting`` and cannot open the project."""
    gl, p = world.gl, org["project"]
    newbie = gl.add_user("nora", world.email("nora"))
    p.members[newbie.id] = Membership(30, state="awaiting")
    await world.add_pipeshub_user(newbie.email)
    gl.add_issue(p, "Issue", author=org["dev"])
    gl.add_mr(p, "MR", author=org["dev"])
    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff


async def test_inherited_and_shared_group_access(world, org) -> None:
    """Access through the parent group, and through a group the project is shared with
    (capped at the share's role)."""
    gl, p = world.gl, org["project"]
    partners = gl.add_group("partners")
    pia = gl.add_user("pia", world.email("pia", "partner"))
    partners.members[pia.id] = Membership(40)
    p.shared_with[partners.id] = 20  # shared with Reporter
    sub_owner = gl.add_user("sam", world.email("sam"))
    org["group"].members[sub_owner.id] = Membership(10)
    for u in (pia, sub_owner):
        await world.add_pipeshub_user(u.email)
    gl.add_issue(p, "Issue", author=org["dev"])
    gl.add_issue(p, "Confidential", author=org["dev"], confidential=True)
    gl.add_mr(p, "MR", author=org["dev"])
    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff


async def test_member_removed_and_role_lowered(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.add_issue(p, "Issue", author=org["dev"])
    gl.add_mr(p, "MR", author=org["dev"])
    await world.sync()
    del p.members[org["dev"].id]
    p.members[org["rita"].id] = Membership(10)
    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff


async def test_minimal_access_group_member_sees_nothing(world, org) -> None:
    gl, p = world.gl, org["project"]
    mina = gl.add_user("mina", world.email("mina"))
    org["group"].members[mina.id] = Membership(5)
    await world.add_pipeshub_user(mina.email)
    gl.add_issue(p, "Issue", author=org["dev"])
    await world.sync()
    assert not await world.visible_to(mina.email)


async def test_member_without_a_public_email_gets_access_once_it_is_set(world, org) -> None:
    """No public email: the connector cannot match the PipesHub user yet (a pseudo-group
    holds the grant). Once the email is public the grant moves to the user."""
    gl, p = world.gl, org["project"]
    org["dev"].public_email = ""
    gl.add_issue(p, "Issue", author=org["rita"])
    await world.sync()
    assert not await world.visible_to(org["dev"].email)
    org["dev"].public_email = org["dev"].email
    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff


async def test_member_listing_failing_for_a_moment_costs_nobody_access(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.add_issue(p, "Issue", author=org["dev"])
    gl.add_mr(p, "MR", author=org["dev"])
    await world.sync()
    fail(world, ends(f"{pid(p)}/members/all"), status=503, times=200)
    with contextlib.suppress(Exception):
        await world.sync()
    gl.faults.clear()
    diff = await world.diff()
    assert diff.clean(), diff


async def test_admin_sync_account_with_no_membership(world, org) -> None:
    """An instance admin syncs a project it is not a member of: it still reads all of it,
    and PipesHub's answer for everyone else stays GitLab's."""
    gl, p = world.gl, org["project"]
    root = gl.add_user("root", world.email("root"), is_admin=True)
    gl.set_sync_account(root)
    world.creator_email = root.email
    await world.add_pipeshub_user(root.email)
    world.creator_id = world.users[root.email]
    gl.add_issue(p, "Issue", author=org["dev"])
    gl.add_issue(p, "Confidential", author=org["dev"], confidential=True)
    gl.add_mr(p, "MR", author=org["dev"])
    world.configure(p)
    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff


async def test_public_project_non_members(world, org) -> None:
    """Documented decision: members only, at their role. GitLab lets anyone read a public
    project's issues, code and merge requests; the connector grants its members (code and
    merge requests from Reporter). PipesHub may show less than GitLab, never more."""
    gl, p = world.gl, org["project"]
    p.visibility = "public"
    gl.add_issue(p, "Public issue", author=org["dev"])
    await world.sync()
    diff = await world.diff()
    assert not diff.over, diff
    assert diff.under, "the scenario no longer shows the members-only gap it documents"


async def test_records_do_not_cross_tenants(world, org) -> None:
    """Two orgs connect the same GitLab project; each sees only its own copy."""
    gl, p = world.gl, org["project"]
    gl.add_issue(p, "Issue", author=org["dev"])
    await world.sync()
    docs = await world.record_docs()
    assert docs and all(d.get("orgId") in (None, world.org_id) for d in docs)


async def test_system_notes_are_not_shown_to_readers(world, org) -> None:
    """A cross-reference note names a project the reader may not see; GitLab hides it per reader,
    so the connector indexes comments only."""
    gl, p = world.gl, org["project"]
    vault = gl.add_project(org["group"], "vault", members={org["maya"]: 40})
    secret = gl.add_issue(vault, "Rotate keys", author=org["maya"], confidential=True)
    issue = gl.add_issue(p, "Bug report", author=org["dev"], description="public text")
    gl.add_note(issue, f"mentioned in issue {vault.path_with_namespace}#{secret.iid}", author=org["maya"], system=True)
    gl.add_note(issue, "public reply", author=org["maya"])
    await world.sync()
    assert str(issue.id) in await world.visible_to(org["gus"].email)
    text = await world.stream_text(str(issue.id))
    assert "public reply" in text
    assert vault.path_with_namespace not in text, "a system cross-reference is indexed into a record guests can read"


@pytest.mark.parametrize("kind", ["issues", "merge_requests"])
async def test_the_notes_lists_refuse_an_activity_filter_gitlab_does_not_accept(world, org, kind) -> None:
    """A caller's typo must fail here as it would on GitLab, not be read as "comments only"."""
    gl, p = world.gl, org["project"]
    item = gl.add_issue(p, "Report", author=org["dev"]) if kind == "issues" else gl.add_mr(p, "Change", author=org["dev"])
    gl.add_note(item, "mentioned in issue x/y#1", author=org["maya"], system=True)
    gl.add_note(item, "a reply", author=org["maya"])
    headers = {"PRIVATE-TOKEN": gl.add_token(org["maya"]).value}
    url = f"{gl.base_url}/api/v4/projects/{p.id}/{kind}/{item.iid}/notes"

    def listed(value: str) -> requests.Response:
        return requests.get(url, params={"activity_filter": value}, headers=headers, timeout=10)

    assert listed("only_comments").json()[0]["body"] == "a reply"
    assert [n["system"] for n in listed("only_activity").json()] == [True]
    assert len(listed("all_notes").json()) == 2
    for bad in ("only_comment", "comments", "ALL_NOTES", ""):
        assert listed(bad).status_code == 400, bad


def _member_reads_on_gitlab_time(world, monkeypatch) -> None:
    """Time the member reads on GitLab's clock, which each sync moves on by minutes: on the wall clock two syncs of a
    test run within the same second, and reads that close together prove nothing about a member who left."""
    import app.connectors.sources.gitlab.leavers as leavers_module
    import app.connectors.sources.gitlab.users as users_module

    for module in (users_module, leavers_module):
        monkeypatch.setattr(module, "get_epoch_timestamp_in_ms", lambda: int(world.gl.clock.t * 1000))


async def _linked_ids(world) -> set[str]:
    return {str(link.source_user_id) for link in await world.processor.get_app_user_links(world.connector_id)}


on_users_and_on_accounts = pytest.mark.parametrize("on_accounts", [False, True], ids=["on-users", "on-accounts"])


@on_users_and_on_accounts
async def test_a_removed_confidential_author_and_assignee_lose_access(world, org, monkeypatch, on_accounts) -> None:
    _member_reads_on_gitlab_time(world, monkeypatch)
    gl, p = world.gl, org["project"]
    gina = gl.add_user("gina", world.email("gina"))
    p.members[gina.id] = Membership(10)
    await world.add_pipeshub_user(gina.email)
    gl.add_issue(p, "Reported by a guest", author=org["gus"], confidential=True)
    gl.add_issue(p, "Assigned to a guest", author=org["dev"], confidential=True, assignees=[gina])
    gl.clock.advance(60)  # a later issue holds the checkpoint, so the issue step does not list the others again
    gl.add_issue(p, "Later work", author=org["dev"])
    if on_accounts:
        await world.keep_accounts_in_graph()
    await world.sync()
    assert {str(org["gus"].id), str(gina.id)} <= await _linked_ids(world)

    del p.members[org["gus"].id]
    del p.members[gina.id]
    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff

    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff
    assert not {str(org["gus"].id), str(gina.id)} & await _linked_ids(world)


@on_users_and_on_accounts
async def test_a_token_owner_who_leaves_loses_their_confidential_issue(world, org, monkeypatch, on_accounts) -> None:
    """A guest connects GitLab with their own token; later an admin's token replaces it and the guest leaves."""
    _member_reads_on_gitlab_time(world, monkeypatch)
    gl, p, gus = world.gl, org["project"], org["gus"]
    gus.public_email = gus.email
    issue = gl.add_issue(p, "Reported by a guest", author=gus, confidential=True)
    gl.clock.advance(60)  # a later issue holds the checkpoint, so the issue step does not list the other again
    gl.add_issue(p, "Later work", author=org["dev"])
    gl.set_sync_account(gus)
    world.configure(p)
    if on_accounts:
        await world.keep_accounts_in_graph()
    await world.sync(expect_error=True)  # a guest's token cannot read the merge requests, so each of its runs says so
    assert str(issue.id) in await world.visible_to(gus.email)
    stored = await world.graph.get_edges_to_node(
        f"{CollectionNames.RECORDS.value}/{(await world.record(str(issue.id))).id}", CollectionNames.PERMISSION.value)
    assert any(CollectionNames.SOURCE_ACCOUNTS.value in str(e.get("from_collection") or e["_from"]) for e in stored) == on_accounts

    fail(world, ends(f"{pid(p)}/members/all"), status=503, times=200)
    await world.sync(expect_error=True)
    gl.faults.clear()
    assert str(issue.id) not in await world.visible_to(gus.email), "withheld while the members are unread"
    await world.sync(expect_error=True)
    assert str(issue.id) in await world.visible_to(gus.email)

    gl.set_sync_account(org["admin"])
    world.config["auth"]["token"] = gl.sync_token.value
    del p.members[gus.id]
    await world.restart()
    await world.sync()
    assert str(issue.id) not in await world.visible_to(gus.email)
    diff = await world.diff()
    assert diff.clean(), diff


@on_users_and_on_accounts
async def test_a_token_owner_reads_their_confidential_issue_while_gitlab_shows_their_address(
        world, org, monkeypatch, on_accounts) -> None:
    """An admin connects GitLab with their own token and is a guest of the project, then no member. GitLab lets them read it
    either way. Once it shows another address for them, the user at the old one is not known to be the token's owner."""
    _member_reads_on_gitlab_time(world, monkeypatch)
    gl, p, gus = world.gl, org["project"], org["gus"]
    gus.public_email, gus.is_admin = gus.email, True
    old_address = gus.email
    issue = gl.add_issue(p, "Reported by a guest", author=gus, confidential=True)
    gl.clock.advance(60)  # a later issue holds the checkpoint, so the issue step does not list the other again
    gl.add_issue(p, "Later work", author=org["dev"])
    gl.set_sync_account(gus)
    world.configure(p)
    if on_accounts:
        await world.keep_accounts_in_graph()
    await world.sync()
    del p.members[gus.id]
    await world.sync()
    assert str(issue.id) in await world.visible_to(old_address)
    gus.email = gus.public_email = world.email("gus-elsewhere")
    await world.sync()
    assert str(issue.id) not in await world.visible_to(old_address)


async def test_a_demoted_or_rejoining_author_reads_their_confidential_issue(world, org, monkeypatch) -> None:
    _member_reads_on_gitlab_time(world, monkeypatch)
    gl, p = world.gl, org["project"]
    gl.add_issue(p, "Planner's note", author=org["pat"], confidential=True)
    gl.add_issue(p, "Guest's report", author=org["gus"], confidential=True)
    gl.clock.advance(60)  # a later issue holds the checkpoint, so the issue step does not list the others again
    gl.add_issue(p, "Later work", author=org["dev"])
    await world.sync()

    p.members[org["pat"].id] = Membership(10)
    del p.members[org["gus"].id]
    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff

    p.members[org["gus"].id] = Membership(10)
    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff
