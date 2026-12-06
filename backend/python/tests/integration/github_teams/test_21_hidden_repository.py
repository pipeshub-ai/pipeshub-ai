"""A repository that answers 404 is hidden, kept, and deleted only after the grace period.

Every reader path is checked (the harness access check and the search path), as are the repo group's
permission edges, the deadline across a full sync and a restart, refusals that are not a 404, the
notice, and the personal connector, which shares the code.
"""

from datetime import datetime, timezone

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.sources.github_teams import repo_scope
from tests.integration.github_teams.helpers import fail, on
from tests.integration.github_teams.sim import rest as rest_module
from tests.integration.github_teams.sim.model import Fault

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
DAY = 24 * 3600 * 1000


async def readers(world) -> dict[str, set[str]]:
    """Every user's readable records: the direct check and the search path."""
    out = {}
    ids = {d["id"] for d in await world.record_docs()}
    for email, user_id in world.users.items():
        direct = await world.visible_to(email)
        search = await world.graph.get_accessible_virtual_record_ids(user_id, world.org_id, raise_on_error=True)
        out[email] = direct | {f"search:{r}" for r in search.values() if r in ids}
    return out


async def repo_group_grants(world, repo) -> list[dict]:
    group = (await world.groups())[str(repo.id)]
    gid = group.get("id") or group.get("_key")
    return await world.graph.get_edges_to_node(
        f"{CollectionNames.RECORD_GROUPS.value}/{gid}", CollectionNames.PERMISSION.value, raise_on_error=True)


async def inherit_edges_from_repo_group(world, repo) -> list[dict]:
    group = (await world.groups())[str(repo.id)]
    gid = group.get("id") or group.get("_key")
    return await world.graph.get_edges_from_node(
        f"{CollectionNames.RECORD_GROUPS.value}/{gid}", CollectionNames.INHERIT_PERMISSIONS.value)


async def marker(world) -> dict[str, int]:
    import json
    cp = await world.checkpoint("missing-repos")
    return {k: int(v) for k, v in json.loads(cp.get("repos") or "{}").items()}


def answer_404(world, repo):  # noqa: ANN201
    """GitHub answers 404 for the repository whatever its visibility (deleted, or made private and unreadable)."""
    faults = [Fault(on(f"api.github.com/repositories/{repo.id}"), status=404, times=None),
              Fault(on(f"api.github.com/repos/{repo.full_name}"), status=404, times=None)]
    world.gh.faults.extend(faults)
    return lambda: [world.gh.faults.remove(f) for f in faults]


def lose_access(org):  # noqa: ANN201
    role = org["org"].members.pop(org["admin"].id)
    return lambda: org["org"].members.__setitem__(org["admin"].id, role)


@pytest.mark.parametrize("visibility", ["public", "internal", "private"])
async def test_hidden_repo_is_read_by_nobody_on_any_path(world, org, clock, visibility) -> None:
    """ORG grant (public), internal (members), team + outside collaborator (private): nobody reads, search included."""
    gh, repo = world.gh, org["repo"]
    repo.visibility = visibility
    gh.add_issue(repo, "Issue")
    gh.add_pull(repo, "PR")
    await world.sync()
    before = await readers(world)
    assert any(before.values())
    assert any(k.startswith("search:") for v in before.values() for k in v), "records not in the search path"
    grants_before = await repo_group_grants(world, repo)
    back = answer_404(world, repo)
    await world.sync()
    after = await readers(world)
    assert not any(after.values()), after
    assert await repo_group_grants(world, repo) == []
    assert await inherit_edges_from_repo_group(world, repo) == []  # does not start inheriting the org union
    # Restore: every grant back, same readers, marker gone.
    clock(DAY)
    back()
    await world.sync()
    assert await readers(world) == before
    assert len(await repo_group_grants(world, repo)) == len(grants_before)
    assert not await marker(world)
    diff = await world.diff()
    assert diff.clean(), diff


async def test_grace_deadline_survives_full_sync_and_restart(world, org, clock) -> None:
    gh, repo = world.gh, org["repo"]
    gh.add_issue(repo, "Issue")
    await world.sync()
    before = sorted((await world.live_docs()).keys())
    lose_access(org)
    await world.sync()
    first = (await marker(world))[str(repo.id)]
    clock(3 * DAY)
    await world.sync(full=True)  # the reset keeps the marker and its date
    assert (await marker(world))[str(repo.id)] == first
    await world.restart()
    clock(3 * DAY)
    await world.sync()
    assert (await marker(world))[str(repo.id)] == first
    assert sorted((await world.live_docs()).keys()) == before
    clock(DAY)  # 7 days + 3 syncs' worth of minutes since the first 404
    await world.sync()
    assert not await world.live_docs()
    assert not await marker(world)


async def test_flap_404_200_404_restarts_the_grace_period(world, org, clock) -> None:
    gh, repo = world.gh, org["repo"]
    gh.add_issue(repo, "Issue")
    await world.sync()
    before = sorted((await world.live_docs()).keys())
    back = lose_access(org)
    await world.sync()
    first = (await marker(world))[str(repo.id)]
    clock(6 * DAY)
    back()
    await world.sync()
    assert not await marker(world)
    assert await world.visible_to("alice@acme.com")
    lose_access(org)
    clock(1000)
    await world.sync()
    second = (await marker(world))[str(repo.id)]
    assert second > first + 6 * DAY
    clock(2 * DAY)  # 8 days after the first 404, 2 after the second
    await world.sync()
    assert sorted((await world.live_docs()).keys()) == before


def _sso_403(monkeypatch) -> None:
    original = rest_module.ApiServer._apply_fault

    async def apply(self, fault, request):  # noqa: ANN202
        if fault.kind == "sso":
            return 403, {"message": "Resource protected by organization SAML enforcement."}, {
                "X-GitHub-SSO": "required; url=https://github.com/orgs/acme/sso?authorization_request=x"}
        return await original(self, fault, request)
    monkeypatch.setattr(rest_module.ApiServer, "_apply_fault", apply)


@pytest.mark.parametrize("status", [403, "sso", 451, 500, 503, "drop"])
@pytest.mark.parametrize("listing_404", [False, True])
async def test_non_404_refusals_hide_and_remove_nothing(world, org, monkeypatch, status, listing_404) -> None:
    gh, repo = world.gh, org["repo"]
    gh.add_issue(repo, "Issue")
    await world.sync()
    before = sorted((await world.live_docs()).keys())
    readers_before = await readers(world)
    if status == "sso":
        _sso_403(monkeypatch)
    by_id = f"api.github.com/repositories/{repo.id}"
    by_name = f"api.github.com/repos/{repo.full_name}"
    kind = status if status in ("sso", "drop") else "status"
    code = status if isinstance(status, int) else 502
    gh.faults.append(Fault(on(by_id), kind=kind, status=code, times=None))
    gh.faults.append(Fault(on(by_name), kind="status" if listing_404 else kind,
                           status=404 if listing_404 else code, times=None))
    # By name 404, by id a refusal: the repository is kept on doubt and the run reads as a success (as on base).
    await world.sync(expect_error=not listing_404)
    assert sorted((await world.live_docs()).keys()) == before
    assert await readers(world) == readers_before
    assert not await marker(world)


async def test_filter_widened_while_hidden_keeps_it_hidden_then_removal_deletes(world, org) -> None:
    gh, repo = world.gh, org["repo"]
    other = gh.add_repo(org["org"], "gadgets", files={"g.py": "g"})
    other.collaborators[org["alice"].id] = "read"
    gh.add_issue(repo, "Old repo issue")
    gh.add_issue(other, "New repo issue")
    await world.sync()
    world.select([repo, other])
    await world.sync()
    lose_access(org)
    # The sync account loses the org: both answer 404. Give it the other repo back as an outside collaborator.
    other.collaborators[org["admin"].id] = "admin"
    await world.sync()
    m = await marker(world)
    assert str(repo.id) in m and str(other.id) not in m, m
    names_alice = await world.visible_to("alice@acme.com")
    assert names_alice and all(str(other.id) in x for x in names_alice), names_alice
    world.select([other])  # full sync, filter no longer names the hidden repo
    await world.sync()
    assert await world.names("TICKET") == ["New repo issue"]
    assert not await marker(world)


async def test_org_filter_one_lost_repo_among_several(world, org, clock) -> None:
    gh, repo = world.gh, org["repo"]
    other = gh.add_repo(org["org"], "gadgets", files={"g.py": "g"})
    other.collaborators[org["alice"].id] = "read"
    gh.add_issue(repo, "Lost repo issue")
    gh.add_issue(other, "Kept repo issue")
    world.configure_orgs(["acme"])
    await world.sync()
    repo.deleted = True
    world.scope.discard(repo.id)
    await world.sync()
    assert "Lost repo issue" in await world.names("TICKET")
    alice = await world.visible_to("alice@acme.com")
    assert alice and all(str(other.id) in x for x in alice), alice
    assert any("answers 404" in p for p in world.connector.run_state.problems)
    clock(repo_scope.MISSING_REPO_GRACE_MS + 1)
    await world.sync()
    assert await world.names("TICKET") == ["Kept repo issue"]
    diff = await world.diff(check_missing=False)
    assert diff.clean(), diff


async def test_notice_once_per_run_same_text_every_run(world, org) -> None:
    gh, repo = world.gh, org["repo"]
    gh.add_issue(repo, "Issue")
    await world.sync()
    lose_access(org)
    texts = []
    for _ in range(3):
        await world.sync()
        found = [p for p in world.connector.run_state.problems if "answers 404" in p]
        assert len(found) == 1, world.connector.run_state.problems
        texts.append(found[0])
    assert len(set(texts)) == 1, texts
    assert repo.full_name in texts[0]


async def test_personal_connector_404_hides_then_deletes(world, org, clock, monkeypatch) -> None:
    """The personal connector reuses ProjectsSync.sync_all_repos and _still_in_scope, so F3 changes it too."""
    from app.connectors.sources.github.connector import GithubConnector
    from tests.integration.github_teams import harness as harness_module

    def personal(logger, processor, store, config_service, connector_id, _scope, created_by):  # noqa: ANN202
        return GithubConnector(logger, processor, store, config_service, connector_id, "personal", created_by)
    monkeypatch.setattr(harness_module, "GitHubTeamsConnector", personal)
    gh, repo = world.gh, org["repo"]
    gh.add_issue(repo, "Issue")
    await world.sync()
    assert isinstance(world.connector, GithubConnector)
    before = sorted((await world.live_docs()).keys())
    assert before
    readers_before = await readers(world)
    assert readers_before[world.creator_email], readers_before
    back = answer_404(world, repo)
    await world.sync()
    assert sorted((await world.live_docs()).keys()) == before
    assert not any((await readers(world)).values()), await readers(world)
    assert str(repo.id) in await marker(world)
    clock(DAY)
    back()
    await world.sync()
    assert await readers(world) == readers_before
    assert not await marker(world)
    answer_404(world, repo)
    await world.sync()
    clock(repo_scope.MISSING_REPO_GRACE_MS + 1)
    await world.sync()
    assert not await world.live_docs()


async def test_renamed_then_404_is_deleted_at_once_known_limit(world, org) -> None:
    """Known limit, pinned: the filter names the old name, the stored group the new one, so a later 404 reads as
    "the admin took it out of the filter" and deletes at once. Change this test with the fix (see the handoff)."""
    gh, repo = world.gh, org["repo"]
    gh.add_issue(repo, "Issue")
    await world.sync()
    gh.rename_repo(repo, "widgets-2")
    await world.sync()
    assert await world.live_docs()
    lose_access(org)
    await world.sync()
    assert not await world.live_docs()


async def test_many_hidden_repos_send_one_line_and_do_not_crowd_other_problems_out(world, org) -> None:
    """One combined line for every hidden repository, so a real failure still shows in the 10-line notice."""
    from app.connectors.core.base.connector.failure_notices import (
        MAX_LISTED,
        _problem_text,
    )
    gh = world.gh
    lost = [gh.add_repo(org["org"], f"lost-{i}", files={"a.py": "a"}) for i in range(11)]
    broken = gh.add_repo(org["org"], "broken", files={"b.py": "b"})
    world.configure_orgs(["acme"])
    await world.sync()
    for r in lost:
        r.deleted = True
        world.scope.discard(r.id)
    fail(world, f"api.github.com/repos/{broken.full_name}/issues", 500, times=None)
    await world.sync(expect_error=True)
    problems = world.connector.run_state.problems
    hidden = [p for p in problems if "answers 404" in p]
    assert len(hidden) == 1 and "hid them" in hidden[0], problems
    line = hidden[0]
    # The notice names the first MAX_LISTED repositories by name, then "and others".
    names = sorted(r.full_name for r in lost)
    shown = [n for n in names if n in line]
    assert shown == names[:MAX_LISTED] and line.count("lost-") == MAX_LISTED and "and others" in line, line
    first_delete = min((await marker(world)).values()) + repo_scope.MISSING_REPO_GRACE_MS
    date = datetime.fromtimestamp(first_delete / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    assert f"will delete their records on {date} unless" in line, line
    assert "broken" in _problem_text(world.connector.run_state)


async def test_repository_filter_mode_tells_the_owner_once(world, org) -> None:
    """A selected repository that answers 404 is named in the hide notice only, not in a second line."""
    repo = org["repo"]
    await world.sync()
    lose_access(org)
    await world.sync()
    named = [p for p in world.connector.run_state.problems if repo.full_name in p]
    assert len(named) == 1 and "hid" in named[0], world.connector.run_state.problems


async def test_selected_repository_never_synced_that_answers_404_is_still_reported(world, org) -> None:
    """Nothing was hidden (it was never stored), so the owner still hears about it."""
    repo = org["repo"]
    lose_access(org)
    await world.sync()
    named = [p for p in world.connector.run_state.problems if repo.full_name in p]
    assert len(named) == 1 and "no longer readable" in named[0], world.connector.run_state.problems


@pytest.mark.parametrize("with_other_repo", [False, True])
async def test_full_sync_while_hidden_then_grace_leaves_no_orphans(world, org, clock, with_other_repo) -> None:
    """A full sync unlinks what it did not write. If it unlinked the hidden repo's records, the grace-period
    delete (which walks the repo's groups) would miss them and leave orphans; the restore would hide it."""
    gh, repo = world.gh, org["repo"]
    gh.add_issue(repo, "Issue")
    gh.add_pull(repo, "PR")
    other = None
    if with_other_repo:
        other = gh.add_repo(org["org"], "gadgets", files={"g.py": "g"})
        gh.add_issue(other, "Other issue")
        world.select([repo, other])
    await world.sync()
    hidden_ids = {k for k in (await world.live_docs()) if f"/{repo.id}/" in f"/{k}" or k.startswith(f"{repo.id}/")}
    assert hidden_ids
    answer_404(world, repo)
    await world.sync(full=True)  # the first 404 lands in a full sync
    assert hidden_ids <= set((await world.live_docs()).keys())
    clock(repo_scope.MISSING_REPO_GRACE_MS + 1)
    await world.sync()
    left = set((await world.live_docs()).keys()) & hidden_ids  # the trash keeps them marked deleted
    assert not left, f"orphans after the grace-period delete: {sorted(left)}"
    if other is not None:
        assert "Other issue" in await world.names("TICKET")


async def test_full_sync_that_deletes_what_it_did_not_see_keeps_a_hidden_repository(world, org, monkeypatch) -> None:
    """With the full-sync delete switched on (it is off by default), what the sync did not write is deleted. A hidden
    repository is not written, so only the reconciler telling the sync to keep it saves its records."""
    from app.connectors.core.sync import full_sync_delete

    async def switches(*_a, **_k) -> dict:
        return {"enabled": True, "dryRun": False, "maxDeleteFraction": 1.0, "minDeletesForValve": 10**6,
                "maxDeleteFractionAfterScopeChange": 1.0}
    monkeypatch.setattr(full_sync_delete, "load_switches", switches)
    gh, repo = world.gh, org["repo"]
    other = gh.add_repo(org["org"], "gadgets", files={"g.py": "g"})
    gh.add_issue(repo, "Hidden repo issue")
    gh.add_pull(repo, "Hidden repo PR")
    gh.add_issue(other, "Other issue")
    world.select([repo, other])
    await world.sync()
    before = sorted((await world.live_docs()).keys())
    answer_404(world, repo)
    await world.sync(full=True)
    assert sorted((await world.live_docs()).keys()) == before
    assert "Hidden repo issue" in await world.names("TICKET")
