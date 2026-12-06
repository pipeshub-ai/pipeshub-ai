# pyright: ignore-file

"""
GitHub (personal) on the simulator
==================================

The signed-in account is ``ghit-sync`` (an owner of the organisation); the connector's creator is another ordinary
member of PipesHub (personal_sim.py). The connector syncs the one repository its filter names.

  TC-GHPSIM-001  First sync: the creator alone reads; the account's own address, collaborators, teams, the admin and
                 strangers read nothing
  TC-GHPSIM-002  Incremental: new issue, rename, comment, commit (content), delete, collaborators granted and revoked
  TC-GHPSIM-003  Full resync: same record ids, a new issue picked up, a deleted one gone
  TC-GHPSIM-004  Sync filters changed after a sync: another repository, branch, excluded paths
  TC-GHPSIM-005  Manual indexing, then one record indexed on demand
  TC-GHPSIM-006  502s on issue reads: nothing lost, nothing leaked
  TC-GHPSIM-007  Updated since: a first sync leaves older issues and pull requests out. (Narrowing the date after a
                 sync keeps what is stored, by design: connector.py, full_sync_coverage.)
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from connectors.github_teams.sim_instances import ORG, PEOPLE, TOKEN, base_instance, email
from connectors.github_teams.sim_world import (  # noqa: F401 - github_teams_sim is a fixture
    GitHubSim,
    GitHubWorld,
    fault,
    github_teams_sim,
    list_value,
)
from connectors.personal_sim import (
    CREATOR,
    PersonalConnector,
    personal,  # noqa: F401 - fixture
    succeeded,
)
from helper.oauth_token_helper import inject_access_token

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session"), pytest.mark.github_teams_sim, pytest.mark.github_personal_sim]


def filters(repo: str = "widgets", **values: object) -> dict:
    return {"repo_ids": list_value([f"{ORG}/{repo}"]), **values}


def ops(sim: GitHubSim, *changes: dict) -> None:
    sim.call("POST", "/_sim/github/ops", [{"op": "advance", "seconds": 60}, *changes])


async def check(p: PersonalConnector, sim: GitHubSim, label: str, *, repo: str = "widgets", branch: str | None = None,
                exclude: tuple[str, ...] = (), since: int | None = None, unlinked_ok: bool = False) -> None:
    oracle = GitHubWorld(sim, None, None, {}, "")
    oracle.connectors, oracle.branch, oracle.exclude, oracle.since = {"c": repo}, branch, list(exclude), since
    # Folder records are containers: allowed, not required.
    await p.assert_owner_only(label, set(oracle.expected_ids(sim.expected())),
                              allowed=lambda r: "/tree/" in r["ext"], unlinked_ok=unlinked_ok)


async def start(p: PersonalConnector, sim: GitHubSim, *, sync: Callable[[], dict] = filters,
                before: Callable[[], None] = lambda: None) -> str | None:
    sim.load(base_instance())
    before()
    p.probe([email(name) for name in PEOPLE])
    app = p.oauth_app("Github", {"clientId": "github-sim-client", "clientSecret": "github-sim-secret"})
    p.create("Github", {"oauthConfigId": app}, sync=sync())
    inject_access_token(p.connector_id, TOKEN)
    return await p.enable()


async def test_tc_ghpsim_001_creator_only(personal: PersonalConnector, github_teams_sim: GitHubSim) -> None:  # noqa: F811
    assert succeeded(await start(personal, github_teams_sim))
    await check(personal, github_teams_sim, "first sync")
    readme = next(r for r in await personal.records() if r["ext"].endswith("/blob/README.md"))
    assert b"widgets" in personal.assert_hidden(readme["id"])
    unmodeled = github_teams_sim.call("GET", "/_sim/github/unmodeled")
    assert not unmodeled, unmodeled


async def test_tc_ghpsim_002_incremental(personal: PersonalConnector, github_teams_sim: GitHubSim) -> None:  # noqa: F811
    p, sim = personal, github_teams_sim
    assert succeeded(await start(p, sim))
    before = await p.by_ext()
    ops(sim, {"op": "add_issue", "repo": "widgets", "key": "late", "title": "Brand new ✓ ünïcode", "user": "alice"},
        {"op": "edit_issue", "issue": "widgets_i1", "title": "widgets issue 1, renamed"},
        {"op": "comment", "issue": "widgets_i2", "body": "A new comment.", "user": "alice"},
        {"op": "commit", "repo": "widgets", "changes": {"README.md": "widgets v2\n", "src/extra.py": "y = 2\n"}},
        {"op": "set_collaborator", "repo": "widgets", "user": "erin", "role": "read"},
        {"op": "set_collaborator", "repo": "widgets", "user": "olga", "role": None})
    assert succeeded(await p.sync())
    await check(p, sim, "after an add, a rename, a commit and collaborator changes")
    after = await p.by_ext()
    renamed = next(e for e, r in after.items() if "renamed" in str(r["name"]))
    assert after[renamed]["id"] == before[renamed]["id"], "the rename lost the record"
    readme = next(r for e, r in after.items() if e.endswith("/blob/README.md"))
    assert b"v2" in p.content(CREATOR, readme["id"]).content
    ops(sim, {"op": "delete_issue", "issue": "widgets_i2"})
    assert succeeded(await p.sync())
    await check(p, sim, "after a delete")


async def test_tc_ghpsim_003_full_resync(personal: PersonalConnector, github_teams_sim: GitHubSim) -> None:  # noqa: F811
    p, sim = personal, github_teams_sim
    assert succeeded(await start(p, sim))
    before = await p.by_ext()
    ops(sim, {"op": "add_issue", "repo": "widgets", "key": "unseen", "title": "Never seen", "user": "alice"},
        {"op": "delete_issue", "issue": "widgets_i2"})
    assert succeeded(await p.sync(full=True))
    await check(p, sim, "after a full resync")
    after = await p.by_ext()
    assert set(before) - set(after) and set(after) - set(before)
    changed = [e for e in set(before) & set(after) if before[e]["id"] != after[e]["id"]]
    assert not changed, f"a full resync changed record ids: {changed}"


async def test_tc_ghpsim_004_filters(personal: PersonalConnector, github_teams_sim: GitHubSim) -> None:  # noqa: F811
    p, sim = personal, github_teams_sim
    assert succeeded(await start(p, sim))
    assert succeeded(await p.change_filters(sync=filters("ops")))
    await check(p, sim, "the ops repository instead", repo="ops", unlinked_ok=True)
    assert succeeded(await p.change_filters(sync=filters(
        branch={"operator": "in", "type": "select", "value": ["release"]})))
    await check(p, sim, "the release branch", branch="release", unlinked_ok=True)
    assert succeeded(await p.change_filters(sync=filters(exclude_paths=list_value(["docs/"]))))
    await check(p, sim, "docs/ excluded", exclude=("docs/",), unlinked_ok=True)


async def test_tc_ghpsim_007_updated_since(personal: PersonalConnector, github_teams_sim: GitHubSim) -> None:  # noqa: F811
    p, sim = personal, github_teams_sim
    cut: list[int] = []

    def age_the_instance() -> None:
        ops(sim, {"op": "advance", "seconds": 7 * 24 * 3600})
        cut.append(sim.expected()["now"])
        ops(sim, {"op": "advance", "seconds": 3600},
            {"op": "add_issue", "repo": "widgets", "key": "late", "title": "After the cutoff", "user": "alice"})

    since = lambda: filters(modified={"operator": "is_after", "type": "datetime",  # noqa: E731
                                      "value": {"start": cut[0] * 1000, "end": None}})
    assert succeeded(await start(p, sim, before=age_the_instance, sync=since))
    await check(p, sim, "a first sync with issues updated since the cutoff", since=cut[0])


async def test_tc_ghpsim_005_manual_indexing(personal: PersonalConnector, github_teams_sim: GitHubSim) -> None:  # noqa: F811
    assert succeeded(await start(personal, github_teams_sim))
    await personal.assert_manual_indexing(record_type="TICKET")


async def test_tc_ghpsim_006_faults(personal: PersonalConnector, github_teams_sim: GitHubSim) -> None:  # noqa: F811
    p, sim = personal, github_teams_sim
    assert succeeded(await start(p, sim))
    held = set(await p.by_ext())
    ops(sim, {"op": "add_issue", "repo": "widgets", "key": "faulted", "title": "During faults", "user": "alice"})
    sim.call("PUT", "/_sim/faults", {"enabled": True, "rules": [fault(r"/issues", 502, first_n=2)]})
    outcome = await p.sync()
    fired = sim.call("GET", "/_sim/faults/log")
    sim.call("DELETE", "/_sim/faults")
    assert fired, "no fault was served"
    assert held <= set(await p.by_ext()), f"records lost under faults (outcome {outcome})"
    assert succeeded(await p.sync())
    await check(p, sim, "after the faults")
