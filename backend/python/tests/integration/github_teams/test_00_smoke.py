"""A first sync of a small org matches GitHub, record for record and user for user.

Every test runs on Neo4j and ArangoDB (NEO4J_IT_URI / ARANGO_IT_URL) against the simulated
GitHub in ``sim/``; see README.md.
"""

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


async def test_first_sync_matches_github(world, org) -> None:
    gh = world.gh
    issue = gh.add_issue(org["repo"], "Login fails", body="steps")
    gh.comment(issue, "seen it too", org["alice"])
    gh.add_pull(org["repo"], "Fix login", changes={"src/login.py": "ok"})
    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff
    assert "Login fails" in await world.names("TICKET")


async def test_the_connectors_git_is_the_loopback_only_guard_and_git_mode_is_off_without_a_git_host(world, org) -> None:
    """R4-3: a regression of R3-7 (git children fetching from the real github.com with the simulator's token) fails here, not
    only in a strace: the connector is given the guard ``git`` in every world, and git mode stays off without its own host."""
    await world.sync()
    git = world.connector.repos.git
    assert git.git_bin.endswith("git-guard0/git") or "git-guard" in git.git_bin
    assert git.mode == "api"
