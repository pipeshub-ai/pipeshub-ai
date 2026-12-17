"""The simulated git host's tests need no graph store, so no store name appears in their ids: the ``gitlab`` leg that runs
them must select them by their module name, or ``-k neo4j`` deselects all of them and nothing says so."""

from __future__ import annotations

from pathlib import Path

import yaml
from _pytest.mark.expression import Expression

ROOT = Path(__file__).resolve().parents[5]
MODULE = "test_gitlab_sim_git_host"


def _gitlab_selects() -> list[str]:
    workflow = yaml.safe_load((ROOT / ".github/workflows/backend-matrix.yml").read_text(encoding="utf-8"))
    entries = [e for job in workflow["jobs"].values() for e in (job.get("strategy") or {}).get("matrix", {}).get("include", []) or []]
    return [str(e["select"]) for e in entries if isinstance(e, dict) and e.get("suite") == "gitlab"]


def test_a_gitlab_leg_selects_the_git_host_tests() -> None:
    assert (ROOT / "backend/python/tests/integration/gitlab_simulated" / f"{MODULE}.py").exists()
    names = {MODULE, f"{MODULE}.py", "test_host_contract", "gitlab_simulated"}
    ran_in = [
        select
        for select in _gitlab_selects()
        if Expression.compile(select).evaluate(lambda ident: any(ident.lower() in name.lower() for name in names))
    ]
    assert ran_in, "no gitlab leg of backend-matrix.yml selects the git host tests: they are deselected in CI"


def test_the_git_host_tests_run_once_not_per_store() -> None:
    names = {MODULE, f"{MODULE}.py", "test_host_contract", "gitlab_simulated"}
    legs = [
        select
        for select in _gitlab_selects()
        if Expression.compile(select).evaluate(lambda ident: any(ident.lower() in name.lower() for name in names))
    ]
    assert len(legs) == 1, legs
