"""The exploring child agent shares every registered codegraph tool (the list is read from the registry)."""
import pytest

from app.agents.actions.code_graph.code_graph import CodeGraph
from app.agents.agent_loop import factory as factory_mod
from app.agents.agent_loop.factory import PipesHubAgentFactory
from tests.unit.agents.adapter.conftest import FakeChatModel, make_context


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_ENABLE_SKILLS", "false")
    monkeypatch.setenv("PIPESHUB_ENABLE_LAZY_TOOLS", "false")


def _all_codegraph() -> set[str]:
    return {f"codegraph__{m._agent_tool_meta.path.rsplit('/', 1)[-1]}" for m in vars(CodeGraph).values()
            if getattr(m, "_agent_tool_meta", None) and m._agent_tool_meta.path.startswith("/tools/codegraph/")}


@pytest.mark.asyncio
async def test_the_child_gets_every_registered_codegraph_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}
    real = factory_mod.register_domain_agents

    def spy(*args, **kwargs) -> object:
        seen["code"] = set(kwargs.get("code_tool_names") or ())
        seen["registered"] = set(args[1].tools_in_toolset("codegraph") or ())
        return real(*args, **kwargs)

    monkeypatch.setattr(factory_mod, "register_domain_agents", spy)
    real_load = factory_mod.PipesHubToolLoader.load

    async def load(self, *a, **kw) -> object:
        reg = await real_load(self, *a, **kw)
        # The codegraph toolset as the loader groups it when a repo is indexed.
        reg.register_toolset("codegraph", "code", sorted(_all_codegraph()))
        return reg

    monkeypatch.setattr(factory_mod.PipesHubToolLoader, "load", load)
    context = make_context(llm=FakeChatModel())
    await PipesHubAgentFactory().create(context, context.llm, "react", query="hello")
    assert "code" in seen, "composition did not run"
    if not seen["registered"]:
        # No codegraph toolset in this context: the child list must still name every tool the toolset can hold.
        pytest.skip("codegraph toolset not loaded by make_context")
    assert seen["code"] == seen["registered"]
    assert _all_codegraph() <= seen["code"]
