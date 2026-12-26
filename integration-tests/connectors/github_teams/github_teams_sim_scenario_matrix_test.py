# pyright: ignore-file

"""GitHub Teams on the simulator in the shared scenario matrix (``connectors/scenario_matrix.py``).

The live matrix's adapter, with its commits applied to the simulated repository. It asks what the comparison of the other
files does not: search finds what was added or edited, an edit replaces the vectors, a renamed file's stored copy follows
it, and a deleted file is hidden at once and purged from every store later.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from connectors.github_teams.github_scenario_adapter import (
    UNSUPPORTED,
    GitHubCodeAdapter,
)
from connectors.github_teams.sim_instances import acme
from connectors.github_teams.sim_world import GithubSim, GithubWorld, succeeded
from connectors.scenario_matrix import ConnectorScenarioMatrix

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]

    from connectors.github_teams.github_test_utils import FileChange
    from helper.graph_provider import GraphProviderProtocol


class SimGitHubCodeAdapter(GitHubCodeAdapter):
    source = "GitHub (simulator)"

    def __init__(self, world: GithubWorld, **kwargs: object) -> None:
        super().__init__(rest=None, repo_owner="acme", repo="widgets", branch="main", **kwargs)
        self.world = world

    async def _commit(self, changes: list[FileChange], message: str) -> None:
        self.world.ops({"op": "commit", "repo": self.repo, "message": message,
                        "changes": {change.path: change.content for change in changes}})


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def scenario_adapter(
    github_sim: GithubSim,
    github_sim_people: dict[str, str],
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> AsyncGenerator[SimGitHubCodeAdapter, None]:
    world = GithubWorld(github_sim, pipeshub_client, graph_provider, github_sim_people)
    try:
        assert succeeded(await world.start(acme()))
        yield SimGitHubCodeAdapter(world, client=pipeshub_client, graph=graph_provider, connector_id=world.connector_id)
    finally:
        world.remove_connector()


@pytest.mark.integration
@pytest.mark.github_teams_sim
class TestGithubSimScenarioMatrix(ConnectorScenarioMatrix):
    SOURCE = "GitHub (simulator)"
    UNSUPPORTED = UNSUPPORTED
