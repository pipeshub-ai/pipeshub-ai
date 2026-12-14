"""Fixtures: one World per test, on each graph database (NEO4J_IT_URI / ARANGO_IT_URL).

A module that sets ``BOTH_TRASH_MODES = True`` runs every test with the trash (soft
delete) off and on.
"""

import logging
import os
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import pytest

from app.connectors.sources.github_teams import repo_scope
from tests.integration.github_teams.harness import World, acme
from tests.integration.github_teams.sim.model import Behaviour
from tests.support.no_outbound import Violations, git_guard, refuse_public

logging.getLogger("neo4j").setLevel(logging.ERROR)
logging.getLogger("neo4j.notifications").setLevel(logging.ERROR)
os.environ.setdefault("SECRET_KEY", "07097f3587e6f0bfab231be974c129371ea4ceda3176ea135b4d8d1baf163fc4")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "behaviour(**fields): simulator behaviour switches for this test")
    config.addinivalue_line("markers", "git_mode: the connector reads code from a git smart-HTTP host serving the simulator's repositories")


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "backend" in metafunc.fixturenames:
        # PostgreSQL joins when a migrated database is configured (PG_CORE_URL, scripts/prepare_pg_test_db.sh).
        metafunc.parametrize("backend", ["neo4j", "arango", *(["postgres"] if os.environ.get("PG_CORE_URL") else [])])
    if "trash" in metafunc.fixturenames:
        both = getattr(metafunc.module, "BOTH_TRASH_MODES", False)
        metafunc.parametrize("trash", [False, True] if both else [False],
                             ids=["trash-off", "trash-on"] if both else ["trash-off"])


@pytest.fixture(autouse=True)
def public_connections(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Violations]:
    """The stack tests reach the simulator and loopback servers only, in this process and in the connector's git
    children. Whatever product code caught on the way, a violation fails the test."""
    violations = refuse_public(monkeypatch)
    violations.git_dir = tmp_path_factory.mktemp("git-guard")  # type: ignore[attr-defined]
    git_guard(violations.git_dir, violations)  # type: ignore[attr-defined]
    yield violations
    assert not violations.all(), "a test reached a public address:\n  " + "\n  ".join(violations.all())


@pytest.fixture
async def world(
    request: pytest.FixtureRequest, backend: str, trash: bool, monkeypatch: pytest.MonkeyPatch, public_connections: Violations,
) -> AsyncIterator[World]:
    marker = request.node.get_closest_marker("behaviour")
    behaviour = Behaviour(**marker.kwargs) if marker else Behaviour()
    w = await World.create(
        backend, monkeypatch, behaviour=behaviour, soft_delete=trash, git_mode=request.node.get_closest_marker("git_mode") is not None
    )
    w.guard_git = str(public_connections.git_dir / "git")  # type: ignore[attr-defined]
    try:
        yield w
        gaps = list(dict.fromkeys(w.gh.gaps))
    finally:
        await w.destroy()
    assert not gaps, "the simulator does not model something the connector used:\n  " + "\n  ".join(gaps)


@pytest.fixture
async def org(world: World) -> dict[str, Any]:
    """The standard org with matching PipesHub users, configured on its one repository."""
    people = acme(world.gh)
    for name in ("alice", "bob", "olga"):
        await world.add_pipeshub_user(people[name].email)
    await world.add_pipeshub_user("carol@acme.com")  # a PipesHub user with no GitHub account
    world.configure([people["repo"]])
    return people


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[int], None]:
    """The reconciler's clock, so a test can let the grace period pass."""
    now = {"ms": repo_scope.get_epoch_timestamp_in_ms()}
    monkeypatch.setattr(repo_scope, "get_epoch_timestamp_in_ms", lambda: now["ms"])

    def advance(ms: int) -> None:
        now["ms"] += ms
    return advance


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """The scale run takes tens of minutes. backend-matrix fails on any skip, so it is deselected, not
    skipped, unless asked for (``-m stress`` or ``RUN_STRESS_TESTS=1``). Deselected rather than left
    uncollected: the graph shards name the file explicitly, and pytest collects an explicit file anyway."""
    if os.environ.get("RUN_STRESS_TESTS") == "1" or "stress" in (config.getoption("-m") or ""):
        return
    scale = [i for i in items if i.path.name == "test_95_scale.py"]
    if scale:
        config.hook.pytest_deselected(items=scale)
        items[:] = [i for i in items if i.path.name != "test_95_scale.py"]
