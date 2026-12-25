"""A harness run names a collection of the person's own agent to the model only while they can open it."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.harness.assembly.assembler import PipesHubRuntimeAssembler
from app.harness.assembly.tool_environment import (
    ToolEnvironment,
    build_tool_environment,
)
from harness_core.testing import ModelScript, Reply, ScriptedModel, Turn
from harness_core.testing.durable import ScriptedModelPort
from tests.unit.harness.assembly import world as w

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _deployment() -> Iterator[None]:
    with w.deployment():
        yield


@pytest.mark.parametrize(
    ("creator", "opens", "name"),
    [("ukey-1", [{"_key": "kb-1"}], "Renamed"), ("ukey-1", [], "kb-1"), ("ukey-1", RuntimeError("store down"), "kb-1"),
     ("ukey-2", [], "Renamed")],
    ids=["open", "closed", "failed-read", "made-by-another"],
)
async def test_a_run_names_a_closed_collection_of_ones_own_agent_by_its_id(
    creator: str, opens: list[dict[str, str]] | Exception, name: str,
) -> None:
    knowledge = [{"connectorId": "kb-1", "type": "KB", "name": "Renamed", "displayName": "Renamed"}]
    services = w.Services(w.agent_doc(createdBy=creator, knowledge=knowledge))
    services.graph.get_gated_apps = AsyncMock(side_effect=opens if isinstance(opens, Exception) else lambda *_a, **_k: opens)
    envs: list[ToolEnvironment] = []

    async def environment(*args: object) -> ToolEnvironment:
        envs.append(await build_tool_environment(*args))  # type: ignore[arg-type]
        return envs[-1]

    port = ScriptedModelPort(ScriptedModel(ModelScript(id="t", turns=[Turn(reply=Reply(text="ok"))])))
    await PipesHubRuntimeAssembler(
        services, model_factory=w.model_factory(port), environment_factory=environment,
    ).build(w.claim(w.pinned_spec(tool_ids=[])))

    (source,) = envs[0].context.tool_state["agent_knowledge"]
    assert (source["connectorId"], source["name"], source["displayName"]) == ("kb-1", name, name)
