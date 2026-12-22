"""When git cannot list a project: the API path takes over (spaced), or the project's code step waits, and no record is lost."""

from __future__ import annotations

import pytest

from app.connectors.sources.gitlab import git_sync
from app.connectors.sources.gitlab.code_scheme import read_code_scheme
from tests.integration.gitlab_simulated.test_gitlab_sim_git_listing import (
    blob,
    code_ids,
    listing_calls,
)

pytestmark = pytest.mark.git

FILES = {"a.py": "a = 1\n", "src/b.py": "b = 2\n"}


@pytest.fixture(autouse=True)
def _no_waits(monkeypatch) -> None:
    async def instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(git_sync, "_sleep", instant)


async def scheme(world, p) -> dict:
    return await read_code_scheme(world.connector.record_sync_point, p.id)


@pytest.mark.parametrize(("fault", "cause"), [("unauthorized", "unauthorized"), ("not_found", "not_found"), ("forbidden", "forbidden")])
async def test_fallback_table(world, org, fault: str, cause: str) -> None:
    """A refusal that will not change makes this run list through the API, with no record lost, and spaces the next git tries."""
    gl, p = world.gl, org["project"]
    gl.commit(p, FILES)
    await world.sync()
    ids = await code_ids(world)
    world.git_host.fault = fault
    gl.commit(p, {"c.py": "c = 3\n"})
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since), f"{cause}: the API path listed"
    after = await code_ids(world)
    assert blob(p, "c.py") in after and all(after[k] == v for k, v in ids.items()), "nothing lost, nothing duplicated"
    st = await scheme(world, p)
    assert st.get("gitOffSkips") == 1 and st.get("gitOffFails") == 1
    assert (await world.diff()).clean()


async def test_git_off_spacing_over_runs(world, org) -> None:
    """A lasting refusal skips git for 1, then 3 runs; a success after it clears the spacing."""
    gl, p = world.gl, org["project"]
    gl.commit(p, FILES)
    await world.sync()
    world.git_host.fault = "forbidden"
    seen = []
    for i in range(1, 7):
        gl.commit(p, {f"n{i}.py": f"n = {i}\n"})
        before = len(world.git_host.paths)
        await world.sync()
        seen.append((len(world.git_host.paths) > before, (await scheme(world, p)).get("gitOffSkips")))
    # run 1 tries git and fails (skips 1); run 2 skips; run 3 tries (skips 3); runs 4-6 skip, counting down
    assert seen == [(True, 1), (False, 0), (True, 3), (False, 2), (False, 1), (False, 0)]
    world.git_host.fault = None
    gl.commit(p, {"z.py": "z = 1\n"})
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since) == [] and (await scheme(world, p)).get("gitOffFails") == 0
    assert (await world.diff()).clean()


async def test_all_projects_rate_limited(world, org) -> None:
    """A 429 defers the code step with no API listing (the account's block is shared), and the next run after it continues."""
    gl, p = world.gl, org["project"]
    gl.commit(p, FILES)
    await world.sync()
    ids = await code_ids(world)
    world.git_host.fault = "rate_limited"
    gl.commit(p, {"c.py": "c = 3\n"})
    since = len(gl.calls)
    err = await world.sync(expect_error=True)
    assert "rate_limit" in str(err), "the run says the code step is pending"
    assert listing_calls(world, since) == [], "a rate limit never falls back to listing through the API"
    assert await code_ids(world) == ids, "the stored code is kept as it was"
    world.git_host.fault = None
    world.connector.repos.git._blocked_until = 0.0
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since) == []
    assert blob(p, "c.py") in await code_ids(world)
    assert (await world.diff()).clean()


async def test_git_refused_for_good(world, org) -> None:
    """Never reachable (every project 404): each run lists through the API, sync after sync, and the data stays right."""
    gl, p = world.gl, org["project"]
    world.git_host.fault = "not_found"
    gl.commit(p, FILES)
    for i in range(3):
        gl.commit(p, {f"k{i}.py": f"k = {i}\n"})
        await world.sync()
    ids = await code_ids(world)
    assert all(blob(p, f) in ids for f in [*FILES, "k0.py", "k1.py", "k2.py"])
    assert (await world.diff()).clean()


async def test_spacing_is_not_recorded_when_the_api_fails_too(world, org, monkeypatch) -> None:
    """Git refused and the API path failed as well: nothing is known about git, so no spacing is written; it is written once the API path
    has worked."""
    from app.connectors.sources.gitlab.repos import WalkOutcome

    gl, p = world.gl, org["project"]
    gl.commit(p, FILES)
    await world.sync()
    world.git_host.fault = "forbidden"
    gl.commit(p, {"c.py": "c = 3\n"})
    real = world.connector.repos._sync_repo_incremental

    async def failing(*_a, **_k) -> bool:
        return False

    async def failing_full(*_a, **_k) -> WalkOutcome:
        return WalkOutcome.FAILED

    monkeypatch.setattr(world.connector.repos, "_sync_repo_incremental", failing)
    monkeypatch.setattr(world.connector.repos, "_sync_repo_full", failing_full)
    await world.sync(expect_error=True)
    assert not (await scheme(world, p)).get("gitOffSkips"), "the API path failed too: nothing was concluded about git"
    monkeypatch.setattr(world.connector.repos, "_sync_repo_incremental", real)
    monkeypatch.undo()
    await world.sync()
    assert (await scheme(world, p)).get("gitOffSkips") == 1
