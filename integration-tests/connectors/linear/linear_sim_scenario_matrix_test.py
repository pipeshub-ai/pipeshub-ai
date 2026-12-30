# pyright: ignore-file

"""Linear on the simulator in the shared scenario matrix (``connectors/scenario_matrix.py``).

Items are issues of the simulated workspace. It asks what the comparison of the other files does not: search finds what was
added or edited, an edit replaces the vectors, and a trashed issue is hidden at once and purged from every store later.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from connectors.linear.sim_instances import small
from connectors.linear.sim_world import LinearSim, LinearWorld, succeeded
from connectors.scenario_matrix import (
    Action,
    ConnectorScenarioMatrix,
    Role,
    ScenarioAdapter,
    SourceItem,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]

    from helper.graph_provider import GraphProviderProtocol


class SimLinearAdapter(ScenarioAdapter):
    source = "Linear (simulator)"

    def __init__(self, world: LinearWorld, **kwargs: object) -> None:
        super().__init__(**kwargs)
        self.world = world

    def _name(self, key: str, title: str) -> str:
        identifier = next(i["identifier"] for i in self.world.sim.expected()["issues"] if i["key"] == key)
        return f"[{identifier}] {title}"

    async def create_item(self, role: Role, text: str, token: str) -> SourceItem:
        title = f"Matrix {role.value} {token}"
        self.world.ops({"op": "add_issue", "key": token, "team": "OPS", "title": title, "description": text, "creator": "bob"})
        return SourceItem(role=role, key=token, record_name=self._name(token, title), text=text, token=token,
                          external_id=self.world.ident("issues", token))

    async def update_content(self, item: SourceItem, text: str, token: str) -> SourceItem:
        self.world.ops({"op": "edit_issue", "issue": item.key, "description": text})
        return replace(item, text=text, token=token, extra=dict(item.extra))

    async def update_metadata(self, item: SourceItem) -> SourceItem:
        title = f"Renamed {item.token}"
        self.world.ops({"op": "edit_issue", "issue": item.key, "title": title})
        return replace(item, record_name=self._name(item.key, title), extra=dict(item.extra))

    async def delete_item(self, item: SourceItem) -> None:
        self.world.ops({"op": "trash_issue", "issue": item.key})


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def scenario_adapter(
    linear_sim: LinearSim,
    linear_sim_people: dict[str, str],
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> AsyncGenerator[SimLinearAdapter, None]:
    world = LinearWorld(linear_sim, pipeshub_client, graph_provider, linear_sim_people)
    try:
        assert succeeded(await world.start(small()))
        yield SimLinearAdapter(world, client=pipeshub_client, graph=graph_provider, connector_id=world.connector_id)
    finally:
        world.remove_connector()


@pytest.mark.integration
@pytest.mark.linear_sim
class TestLinearSimScenarioMatrix(ConnectorScenarioMatrix):
    SOURCE = "Linear (simulator)"
    UNSUPPORTED = {
        Action.CHANGE_PERMISSION.value: "Linear has no per-issue share: an issue is visible to its team",
        Action.SET_FILTER.value: (
            "the sync filters are teams and dates, and the matrix issues share one team; the FLT cases change both filters"
        ),
    }
