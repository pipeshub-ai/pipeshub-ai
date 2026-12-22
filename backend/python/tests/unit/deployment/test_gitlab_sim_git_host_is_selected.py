"""Each GitLab simulator test runs in exactly one ``gitlab`` leg of backend-matrix.yml. A store-backed test carries its store in its
id (``[neo4j]``, ``[arango]``); a test that takes no ``world`` has none, so the simulator's conftest marks it ``graph_free`` and one leg
must select that marker, or ``-k neo4j`` and ``-k arango`` both deselect it and nothing says so."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from _pytest.mark.expression import Expression

ROOT = Path(__file__).resolve().parents[5]
SIM = ROOT / "backend/python/tests/integration/gitlab_simulated"


def _gitlab_selects() -> list[str]:
    workflow = yaml.safe_load((ROOT / ".github/workflows/backend-matrix.yml").read_text(encoding="utf-8"))
    entries = [e for job in workflow["jobs"].values() for e in (job.get("strategy") or {}).get("matrix", {}).get("include", []) or []]
    return [str(e["select"]) for e in entries if isinstance(e, dict) and e.get("suite") == "gitlab"]


def _legs_selecting(*names: str) -> list[str]:
    return [
        select for select in _gitlab_selects()
        if Expression.compile(select).evaluate(lambda ident: any(ident.lower() in name.lower() for name in names))
    ]


@pytest.mark.parametrize("names", [
    ("gitlab_simulated", "test_gitlab_sim_git_host.py", "test_host_contract", "graph_free"),
    ("gitlab_simulated", "test_gitlab_sim_git_dates.py", "test_walk_dates", "graph_free"),
    ("gitlab_simulated", "test_gitlab_sim_sync.py", "test_first_sync[neo4j]", "neo4j"),
    ("gitlab_simulated", "test_gitlab_sim_sync.py", "test_first_sync[arango]", "arango"),
], ids=["git-host", "dates", "neo4j", "arango"])
def test_each_kind_of_simulator_test_runs_in_one_leg(names: tuple[str, ...]) -> None:
    assert (SIM / names[1]).exists()
    assert len(_legs_selecting(*names)) == 1, (names, _gitlab_selects())


def test_a_test_without_a_world_is_graph_free() -> None:
    from tests.integration.gitlab_simulated.selection import graph_free

    assert graph_free([]) and graph_free(["rig", "tmp_path"])
    assert not graph_free(["world", "org"])
