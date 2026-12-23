"""A first GraphQL walk of a project whose names GitLab percent-encodes (a space, ``#``) keeps its position and obeys its share."""

from __future__ import annotations

import pytest

from .test_gitlab_sim_git_walk_moving_head import run_once
from .test_gitlab_sim_walk_resume import assert_exact, position


@pytest.mark.timeout(600)
@pytest.mark.behaviour(graphql_tree_page_size=10)
@pytest.mark.parametrize("sep", ["_", " ", "#"], ids=["plain", "space", "hash"])
async def test_a_first_api_walk_saves_its_position_and_stops_at_its_share(world, org, monkeypatch, sep) -> None:
    monkeypatch.setenv("GITLAB_WALK_SAVE_PAGES", "1")
    monkeypatch.setenv("GITLAB_CODE_BUDGET_SECONDS", "0.000001")
    gl, p = world.gl, org["project"]
    gl.commit(p, {f"d{i % 3}/f{sep}{i:03d}.py": f"v = {i}\n" for i in range(60)})
    indexed: dict = {}
    await world.start()
    first_finished = await run_once(world, indexed)
    state = await position(world, p)
    assert not first_finished and state is not None, "the first run kept no position and was not cut"
    for _ in range(30):
        if await run_once(world, indexed):
            break
    else:
        pytest.fail("the walk never finished")
    await assert_exact(world, p, f"names with {sep!r}")
