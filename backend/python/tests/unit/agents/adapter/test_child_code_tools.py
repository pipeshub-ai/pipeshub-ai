"""The code-reading child agents get every loaded codegraph tool (the list is read from the registry)."""
from unittest.mock import MagicMock

import pytest

from app.agents.actions.code_graph.code_graph import CodeGraph
from app.agents.agent_loop import factory as factory_mod
from app.agents.agent_loop.domain_agents import DOMAIN_AGENT_DEFINITIONS
from app.agents.agent_loop.factory import PipesHubAgentFactory
from app.agents.registry import toolset_registry
from tests.unit.agents.adapter.conftest import FakeChatModel, make_context


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_ENABLE_SKILLS", "false")
    monkeypatch.setenv("PIPESHUB_ENABLE_LAZY_TOOLS", "false")


def _all_codegraph() -> set[str]:
    return {f"codegraph__{m._agent_tool_meta.path.rsplit('/', 1)[-1]}" for m in vars(CodeGraph).values()
            if getattr(m, "_agent_tool_meta", None) and m._agent_tool_meta.path.startswith("/tools/codegraph/")}


@pytest.mark.asyncio
async def test_the_code_reading_children_get_every_loaded_codegraph_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    # The real loader builds the CodeGraph tools, as for an agent scoped to an indexed repo.
    toolsets = {**toolset_registry.get_toolset_registry().get_all_toolsets(),
                "codegraph": {"class": CodeGraph, "isInternal": True, "description": "Code graph tools",
                              "essential": False}}
    monkeypatch.setattr(toolset_registry, "get_toolset_registry",
                        lambda: MagicMock(get_all_toolsets=MagicMock(return_value=toolsets)))
    seen = {}
    real = factory_mod.register_domain_agents

    def spy(*args, **kwargs) -> object:
        out = real(*args, **kwargs)
        seen["registry"] = args[1]
        return out

    monkeypatch.setattr(factory_mod, "register_domain_agents", spy)
    context = make_context(llm=FakeChatModel(), has_knowledge=True, has_code_connector=True, has_code_knowledge=True)
    await PipesHubAgentFactory().create(context, context.llm, "react", query="hello")

    registry = seen["registry"]
    assert set(registry.tools_in_toolset("codegraph")) == _all_codegraph()
    children = [d.name for d in DOMAIN_AGENT_DEFINITIONS if d.reads_code and registry.has(d.name)]
    assert children, "no code-reading child was built"
    for name in children:
        granted = {t for t in registry.resolve_by_name(name)._spec.tool_names if t.startswith("codegraph__")}
        assert granted == _all_codegraph(), name
    assert "codegraph__search_semantic" in _all_codegraph()
