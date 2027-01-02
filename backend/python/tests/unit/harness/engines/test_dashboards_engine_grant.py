"""A coding engine's run, built as a worker builds it over a run claimed from a live Node, is not granted the dashboard tools.
The classic chat and the harness loop are in ``tests/unit/harness/test_dashboards_tools.py``."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.agents.actions.dashboards import tools
from app.harness.assembly.assembler import load_run_tools
from app.harness.assembly.context import RunContext
from app.harness.engines import durable
from app.modules.dashboards import availability
from app.services.featureflag.platform_settings import KnowledgeGraphFlags
from tests.unit.harness.engines.test_qa6fix_engine_memory import (  # noqa: F401 - the fixtures
    _deployment,
    engine,
    node_server,
)

if TYPE_CHECKING:
    from tests.unit.harness.engines.test_qa6fix_engine_memory import _Engine


@pytest.fixture
def offered_to_everybody_else(monkeypatch: pytest.MonkeyPatch) -> None:
    """A build and an organisation with dashboards, for a run a person started in the web app."""
    monkeypatch.setattr(tools, "TOOLS_OFFERED", True)
    monkeypatch.setattr(availability, "DASHBOARDS_AVAILABLE", True)
    monkeypatch.setattr(availability, "read_platform_feature_flag", AsyncMock(return_value=True))
    monkeypatch.setattr(RunContext, "web_app", True)
    flags = AsyncMock(return_value=KnowledgeGraphFlags(tools=True, people_and_companies=True, named_entities=False, record_query=True))
    monkeypatch.setattr("app.agents.agent_loop.knowledge_graph_policy.knowledge_graph_flags", flags)


@pytest.mark.usefixtures("offered_to_everybody_else")
async def test_a_coding_engines_run_is_not_granted_them(
    engine: _Engine, monkeypatch: pytest.MonkeyPatch,  # noqa: F811 - the fixture
) -> None:
    """Built as a worker builds it. Through an engine's gateway a proposal has no way into the journal yet, and what an engine
    did is stored as one part in which nothing would name them. Asked of the grant: a tool that the gateway only finds by a
    search is not on its list."""
    granted: list[set[str]] = []
    grant = durable.engine_grant

    def seen(*args: Any) -> Any:  # noqa: ANN401
        got = grant(*args)
        granted.append(set(got) & set(tools.TOOL_IDS))
        return got

    async def with_them(*args: Any, **said: Any) -> Any:  # noqa: ANN401
        return await load_run_tools(*args, **{**said, "dashboards": True})

    monkeypatch.setattr(durable, "engine_grant", seen)
    await engine.offered(None)
    monkeypatch.setattr(durable, "load_run_tools", with_them)
    await engine.offered(None)
    assert granted == [set(), set(tools.TOOL_IDS)], "the second: this run could have them, but for its assembler"
