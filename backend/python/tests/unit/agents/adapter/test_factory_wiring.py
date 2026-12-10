"""`PipesHubAgentFactory` (`app/agents/agent_loop/factory.py`) — Phase 7 +
Chat Mode Redesign: verifies `create()` assembles a fully-wired
`Agent`/`AgentRuntime`/`Goal` from an `AgentContext` without going through
the LLM auto-router (direct chat modes only; `router.select_loop_and_goal`'s
"auto" branch is covered by `router.py`-focused tests, not here), AND that
composition/tool-grant behavior matches each mode's `modes.MODE_CATALOG`
entry:

- `quick` -> flat `ReActLoop`, NO domain-agent composition (the fast path).
- `react` -> `ReActLoop` + domain agents (unchanged default tier).
- `planExecute` -> `PlanCritiqueExecuteLoop` (`PhaseDriver`-backed, plans via
  the `create_plan` TOOL rather than a construction-time `Planner`) +
  domain agents — this is what `quick` used to mean pre-redesign.
- `deep` -> `OrchestratorLoop`; top-level stays restricted to the four
  coordination tools, but its `spawn_agent` pool is now ALSO composed
  (domain-agent delegates + residual, not the raw flat tool list).
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agent_loop_lib.agent import Agent
from app.agent_loop_lib.agent.loops import ReActLoop
from app.agent_loop_lib.hooks.events import HookEvent
from app.agent_loop_lib.runtime.runtime import AgentRuntime
from app.agent_loop_lib.tools.builtin.sandbox.input_staging import (
    PARENT_RESULTS_INPUT_PATH,
)
from app.agents.agent_loop.factory import PipesHubAgentFactory, _max_turns
from app.agents.agent_loop.lazy_tools_wiring import LAZY_ONLY_TOOL_NAMES
from app.agents.agent_loop.loops.plan_execute import (
    PLANNING_TOOL_NAMES,
    PlanCritiqueExecuteLoop,
)
from tests.unit.agents.adapter.conftest import FakeChatModel, make_context


def _pre_model_qualnames(hooks) -> list[str]:
    pipeline = hooks.on(HookEvent.PRE_MODEL)
    return [mw.__qualname__ for _matcher, mw in pipeline._stack]


@pytest.fixture(autouse=True)
def _skills_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests assert factory/agent SHAPE only. The skills subsystem
    (on by default) would await real graph calls on `make_context`'s
    MagicMock graph_provider and blow up — skills wiring has its own
    dedicated tests, so pin it off here."""
    monkeypatch.setenv("PIPESHUB_ENABLE_SKILLS", "false")


@pytest.fixture(autouse=True)
def _eager_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """The grant comparisons below assert eager disclosure. Whether the lazy decider applies also reads
    process-wide registry state that other tests in the same xdist worker leave behind, so pin it off."""
    monkeypatch.setenv("PIPESHUB_ENABLE_LAZY_TOOLS", "false")


@pytest.fixture(autouse=True)
def _no_dynamic_tools() -> None:
    """`PipesHubToolLoader.load()` builds dynamic tools (SQL/Slack-context/
    web-search) via `tool_loader._build_dynamic_tools()`, each gated on a
    `context.tool_state` flag (`has_sql_connector`, `web_search_config`,
    ...) `make_context()` never sets — so those tools are already absent
    with no patch needed. No-op kept as a fixture (rather than deleted) so
    this file's `TestCreate` tests keep the same "factory-wiring tests
    don't depend on dynamic tool wiring" invariant documented and pinned
    to one place if `_build_dynamic_tools()`'s defaults ever change."""


@pytest.mark.parametrize(
    ("deep_research", "env", "expected"),
    [
        (False, {}, 15),
        (True, {}, 30),
        (False, {"PIPESHUB_AGENT_MAX_TURNS": "60"}, 60),
        (True, {"PIPESHUB_AGENT_MAX_TURNS_DEEP_RESEARCH": "50", "PIPESHUB_AGENT_MAX_TURNS": "60"}, 50),
        (False, {"PIPESHUB_AGENT_MAX_TURNS_DEEP_RESEARCH": "50"}, 15),
        (False, {"PIPESHUB_AGENT_MAX_TURNS": "0"}, 15),
        (False, {"PIPESHUB_AGENT_MAX_TURNS": "-4"}, 15),
        (True, {"PIPESHUB_AGENT_MAX_TURNS_DEEP_RESEARCH": "lots"}, 30),
        (False, {"PIPESHUB_AGENT_MAX_TURNS": " "}, 15),
        (False, {"PIPESHUB_AGENT_MAX_TURNS": "100000"}, 200),
    ],
)
def test_max_turns_reads_its_env_var(
    monkeypatch: pytest.MonkeyPatch, deep_research: bool, env: dict[str, str], expected: int,
) -> None:
    monkeypatch.delenv("PIPESHUB_AGENT_MAX_TURNS", raising=False)
    monkeypatch.delenv("PIPESHUB_AGENT_MAX_TURNS_DEEP_RESEARCH", raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    assert _max_turns(deep_research) == expected


def test_a_bad_max_turns_warns_once_per_process(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """The cap is read on every chat: a bad value must not log a warning per request."""
    monkeypatch.setenv("PIPESHUB_AGENT_MAX_TURNS", "lots")
    caplog.set_level(logging.WARNING)

    assert [_max_turns(False) for _ in range(3)] == [15, 15, 15]
    assert len([r for r in caplog.records if "PIPESHUB_AGENT_MAX_TURNS" in r.getMessage()]) == 1


def test_skill_manager_config_learning_disabled_by_default():
    from app.agent_loop_lib.modules.providers.skills.manager import SkillManagerConfig

    config = SkillManagerConfig()
    assert config.learning_enabled is False, (
        "SkillManagerConfig must default learning_enabled=False to match "
        "manager_factory.py's _env_bool('PIPESHUB_SKILLS_LEARNING_ENABLED', False)"
    )


class TestCreate:
    async def test_returns_agent_and_runtime(self) -> None:
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        agent, runtime, _goal, _clarifying = await factory.create(context, context.llm, "react", query="hello")

        assert isinstance(agent, Agent)
        assert isinstance(runtime, AgentRuntime)

    async def test_direct_mode_skips_llm_router(self) -> None:
        """`"react"`/`"planExecute"`/`"verification"` all resolve via the
        catalog synchronously with `include_routing=False`, so the tier
        classifier must never run."""
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        agent, _runtime, _goal, _clarifying = await factory.create(context, context.llm, "react", query="hello")

        assert isinstance(agent.spec.loop, ReActLoop)

    async def test_transport_registry_has_langchain_provider(self) -> None:
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        _agent, runtime, _goal, _clarifying = await factory.create(context, context.llm, "react", query="hello", model_name="gpt-4")

        transport = runtime.transport_registry.resolve("langchain")
        assert transport.provider == "langchain"

    async def test_spec_max_turns_matches_legacy_iteration_cap(self) -> None:
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        agent, _runtime, _goal, _clarifying = await factory.create(context, context.llm, "react", query="hello")

        assert agent.spec.max_turns == 15

    async def test_spec_max_turns_follows_the_operator_s_setting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PIPESHUB_AGENT_MAX_TURNS", "40")
        context = make_context(llm=FakeChatModel())

        agent, _runtime, _goal, _clarifying = await PipesHubAgentFactory().create(context, context.llm, "react", query="hello")

        assert agent.spec.max_turns == 40

    async def test_hooks_registered_on_all_expected_events(self) -> None:
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        _agent, runtime, _goal, _clarifying = await factory.create(context, context.llm, "react", query="hello")

        # `Pipeline` exposes no public "is anything registered" query — its
        # internal `_stack` is the only way to assert wiring without also
        # exercising full dispatch semantics (covered by `test_hooks.py`).
        assert len(runtime.hooks.on(HookEvent.PRE_TOOL_USE)._stack) >= 2  # error tracker + metadata stash
        assert len(runtime.hooks.on(HookEvent.POST_TOOL_USE)._stack) >= 4
        assert len(runtime.hooks.on(HookEvent.PRE_TURN)._stack) >= 1

    async def test_pre_model_call_wrapper_registered_for_llm_retry(self) -> None:
        """A 429/5xx from the LLM must be retried — see `retry_with_status.py`
        and its docstring for why this adapter path can't rely on
        `ControlPlane`'s default `retry_model_call` wiring."""
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        _agent, runtime, _goal, _clarifying = await factory.create(context, context.llm, "react", query="hello")

        assert len(runtime.hooks.wrapper(HookEvent.PRE_MODEL_CALL)._stack) >= 1

    async def test_a_compact_turn_keeps_the_project_instructions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A cpu project chat is built with the compact prompt: the project's instructions go to it too."""
        from app.agents.agent_loop import factory as factory_module
        from app.agents.agent_loop.private_turn import PROFILE_STATE_KEY
        from app.agents.chat_modes.private_mode import ChatProfile
        from app.ai_mode.budget import STARTING_BUDGETS
        from app.ai_mode.contract import load_contract
        from app.ai_mode.resolver import ResolvedMode

        contract = load_contract()
        resolved = ResolvedMode("cpu", contract.policy("cpu"), "stored", False, None, contract.version, {})
        context = make_context(llm=FakeChatModel())
        context.project_instructions = "Cite the runbook first."
        context.response_language = "German"
        context.tool_state[PROFILE_STATE_KEY] = ChatProfile(resolved, STARTING_BUDGETS["cpu"])
        built: list[tuple[Any, ...]] = []
        real = factory_module.CompactPromptBuilder

        def spy(*args: Any) -> Any:  # noqa: ANN401
            built.append(args)
            return real(*args)

        monkeypatch.setattr(factory_module, "CompactPromptBuilder", spy)
        await PipesHubAgentFactory().create(context, context.llm, "react", query="hello")
        assert built and built[0][1] == "Cite the runbook first." and built[0][2] == "German"

    async def test_event_emitter_wired_when_context_has_event_sink(self) -> None:
        sink = MagicMock()
        context = make_context(llm=FakeChatModel(), event_sink=sink)
        factory = PipesHubAgentFactory()

        _agent, runtime, _goal, _clarifying = await factory.create(context, context.llm, "react", query="hello")

        assert runtime.event_emitter is not None

    async def test_event_emitter_none_without_event_sink(self) -> None:
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        _agent, runtime, _goal, _clarifying = await factory.create(context, context.llm, "react", query="hello")

        assert runtime.event_emitter is None

    async def test_seeds_conversation_history_when_present(self) -> None:
        context = make_context(
            llm=FakeChatModel(),
            previous_conversations=[
                {"role": "user_query", "content": "hi"},
                {"role": "bot_response", "content": "hello there"},
            ],
        )
        factory = PipesHubAgentFactory()

        agent, _runtime, _goal, _clarifying = await factory.create(context, context.llm, "react", query="follow up")

        assert agent.context is not None
        messages = await agent.context.messages()
        assert len(messages) == 2

    @pytest.mark.parametrize(("mode", "private_replay"), [("cpu", True), ("gpu_small", True), ("gpu_large", False)])
    async def test_only_a_fixed_tool_profile_takes_the_private_history_replay(
        self, monkeypatch: pytest.MonkeyPatch, mode: str, private_replay: bool,
    ) -> None:
        from app.agents.agent_loop import factory as factory_module
        from app.agents.agent_loop.private_turn import PROFILE_STATE_KEY
        from app.agents.chat_modes.private_mode import ChatProfile
        from app.ai_mode.budget import STARTING_BUDGETS
        from app.ai_mode.contract import load_contract
        from app.ai_mode.resolver import ResolvedMode

        contract = load_contract()
        resolved = ResolvedMode(mode, contract.policy(mode), "stored", False, None, contract.version, {})
        context = make_context(llm=FakeChatModel(), previous_conversations=[
            {"role": "user_query", "content": "hi"}, {"role": "bot_response", "content": "hello there"},
        ])
        context.tool_state[PROFILE_STATE_KEY] = ChatProfile(resolved, STARTING_BUDGETS[mode])
        private_seeded = AsyncMock()
        standard_seeded = AsyncMock()
        monkeypatch.setattr(factory_module, "seed_private_history", private_seeded)
        monkeypatch.setattr(PipesHubAgentFactory, "_seed_conversation_history", standard_seeded)
        await PipesHubAgentFactory().create(context, context.llm, "react", query="follow up")
        assert private_seeded.called is private_replay and standard_seeded.called is not private_replay

    @pytest.mark.parametrize(("mode", "wrapped"), [("cpu", True), ("gpu_small", True), ("gpu_large", False)])
    async def test_only_a_fixed_tool_profile_converts_calls_written_as_text(
        self, monkeypatch: pytest.MonkeyPatch, mode: str, wrapped: bool,
    ) -> None:
        from app.agents.agent_loop import factory as factory_module
        from app.agents.agent_loop.private_turn import PROFILE_STATE_KEY
        from app.agents.chat_modes.private_mode import ChatProfile
        from app.ai_mode.budget import STARTING_BUDGETS
        from app.ai_mode.contract import load_contract
        from app.ai_mode.resolver import ResolvedMode

        contract = load_contract()
        context = make_context(llm=FakeChatModel())
        context.tool_state[PROFILE_STATE_KEY] = ChatProfile(
            ResolvedMode(mode, contract.policy(mode), "stored", False, None, contract.version, {}), STARTING_BUDGETS[mode],
        )
        wraps: list[object] = []
        real = factory_module.with_text_tool_calls
        monkeypatch.setattr(factory_module, "with_text_tool_calls", lambda t, shown: wraps.append(t) or real(t, shown))
        await PipesHubAgentFactory().create(context, context.llm, "react", query="hi")
        assert bool(wraps) is wrapped

    async def test_a_fixed_profile_with_none_of_its_tools_offers_no_tools(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.agents.agent_loop import factory as factory_module
        from app.agents.agent_loop.private_turn import PROFILE_STATE_KEY
        from app.agents.chat_modes.private_mode import ChatProfile
        from app.ai_mode.budget import STARTING_BUDGETS
        from app.ai_mode.contract import load_contract
        from app.ai_mode.resolver import ResolvedMode

        contract = load_contract()
        context = make_context(llm=FakeChatModel())
        context.tool_state[PROFILE_STATE_KEY] = ChatProfile(
            ResolvedMode("cpu", contract.policy("cpu"), "stored", False, None, contract.version, {}), STARTING_BUDGETS["cpu"],
        )
        context.has_knowledge = False  # internal search off
        # Whatever else put the fetch tool on the request (an attachment's session grant), it is not offered.
        real_grant = factory_module.session_tool_grant

        def with_fetch(names: list[str], ctx: object, registry: object) -> list[str]:
            from app.agents.chat_modes.private_mode import FETCH_TOOL

            granted = real_grant(names, ctx, registry)
            return [*granted, FETCH_TOOL] if registry.has(FETCH_TOOL) else granted  # type: ignore[attr-defined]

        monkeypatch.setattr(factory_module, "session_tool_grant", with_fetch)
        _agent, runtime, _goal, _ = await PipesHubAgentFactory().create(context, context.llm, "react", query="hi")
        assert runtime.tool_registry.schemas(None) == []

    async def test_no_history_seeding_without_previous_conversations(self) -> None:
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        agent, _runtime, _goal, _clarifying = await factory.create(context, context.llm, "react", query="hello")

        assert agent.context is None

    async def test_quick_mode_uses_flat_react_loop(self) -> None:
        """`quick` is now the flat, no-planner, no-composition fast path —
        it must NOT pay for an upfront `PlanAheadPlanner` call."""
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        agent, runtime, _goal, _clarifying = await factory.create(context, context.llm, "quick", query="hello")

        assert isinstance(agent.spec.loop, ReActLoop)
        # `list_toolsets`/`fetch_tools`/`call_tool` are registered onto the shared
        # registry unconditionally (a no-op grant candidate — see
        # `register_lazy_tool_meta_tools`'s docstring) but pruned from the
        # eager-mode grant itself, since eager disclosure already binds
        # every schema and they have nothing to reveal. `search_tools`
        # stays in both: it does real work (auth-aware global discovery)
        # regardless of disclosure mode.
        assert set(agent.spec.tool_names) == set(runtime.tool_registry.names()) - set(LAZY_ONLY_TOOL_NAMES)

    async def test_quick_mode_never_composes_domain_agents(self) -> None:
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        agent, runtime, _goal, _clarifying = await factory.create(context, context.llm, "quick", query="hello")

        assert "coding_agent" not in agent.spec.tool_names
        assert not runtime.tool_registry.has("coding_agent")

    async def test_plan_execute_mode_uses_plan_execute_loop(self) -> None:
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        agent, _runtime, _goal, _clarifying = await factory.create(context, context.llm, "planExecute", query="hello")

        assert isinstance(agent.spec.loop, PlanCritiqueExecuteLoop)

    async def test_legacy_verification_mode_also_uses_plan_execute_loop(self) -> None:
        """`verification` is the pre-rename wire value — `resolve_mode()`
        aliases it to `planExecute` so old clients/conversations keep
        working unchanged."""
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        agent, _runtime, _goal, _clarifying = await factory.create(context, context.llm, "verification", query="hello")

        assert isinstance(agent.spec.loop, PlanCritiqueExecuteLoop)

    async def test_plan_execute_mode_grants_planning_tools(self) -> None:
        """`PlanCritiqueExecuteLoop` plans via the `create_plan`/`critique_plan`/
        `verify_result`/`replan` TOOLS (see `loops/plan_execute.py`), not a
        construction-time `Planner` — the top-level agent must actually be
        granted them, and the registry must actually carry them."""
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        agent, runtime, _goal, _clarifying = await factory.create(context, context.llm, "planExecute", query="hello")

        for name in PLANNING_TOOL_NAMES:
            assert name in agent.spec.tool_names
            assert runtime.tool_registry.has(name)

    async def test_deep_mode_uses_orchestrator_loop(self) -> None:
        from app.agents.agent_loop.loops.orchestrator import OrchestratorLoop

        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        agent, _runtime, _goal, _clarifying = await factory.create(context, context.llm, "deep", query="hello")

        assert isinstance(agent.spec.loop, OrchestratorLoop)

    async def test_deep_mode_restricts_tool_names_to_coordination_tools(self) -> None:
        from app.agents.agent_loop.loops.orchestrator import COORDINATION_TOOL_NAMES

        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        agent, _runtime, _goal, _clarifying = await factory.create(context, context.llm, "deep", query="hello")

        assert set(agent.spec.tool_names) == set(COORDINATION_TOOL_NAMES)

    async def test_deep_mode_registers_coordination_tools_on_registry(self) -> None:
        from app.agents.agent_loop.loops.orchestrator import COORDINATION_TOOL_NAMES

        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        _agent, runtime, _goal, _clarifying = await factory.create(context, context.llm, "deep", query="hello")

        for name in COORDINATION_TOOL_NAMES:
            assert runtime.tool_registry.has(name)

    async def test_deep_mode_wires_spec_factory_for_spawn_agent(self) -> None:
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        _agent, runtime, _goal, _clarifying = await factory.create(context, context.llm, "deep", query="hello")

        assert runtime.spec_factory is not None
        child_spec = runtime.spec_factory("jira")
        assert child_spec.name == "pipeshub-subagent-jira"

    async def test_non_deep_mode_leaves_spec_factory_unset(self) -> None:
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        _agent, runtime, _goal, _clarifying = await factory.create(context, context.llm, "react", query="hello")

        assert runtime.spec_factory is None

    async def test_react_mode_keeps_full_tool_registry_names_when_composition_off(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """With the domain-agent kill-switch off, non-deep modes must NOT be
        narrowed at all — the flat, every-registered-tool grant is the
        rollback behavior."""
        monkeypatch.setenv("PIPESHUB_USE_COMPOSED_AGENTS", "false")
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        agent, runtime, _goal, _clarifying = await factory.create(context, context.llm, "react", query="hello")

        # See the `quick`-mode counterpart above for why `list_toolsets`/
        # `fetch_tools` are excluded from this comparison.
        assert set(agent.spec.tool_names) == set(runtime.tool_registry.names()) - set(LAZY_ONLY_TOOL_NAMES)

    async def test_react_mode_composes_domain_agents_by_default(self) -> None:
        """React runs get the composed top level: sandbox tools are claimed
        by `coding_agent` (registered as an `AgentTool` on the shared
        registry) and leave the top-level grant."""
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        agent, runtime, _goal, _clarifying = await factory.create(context, context.llm, "react", query="hello")

        if "run_code" not in runtime.tool_registry.names():
            pytest.skip("code execution disabled in this environment — no domain to compose")
        assert "coding_agent" in agent.spec.tool_names
        assert "run_code" not in agent.spec.tool_names
        coding_spec = runtime.tool_registry.resolve_by_name("coding_agent")._spec
        assert "run_code" in coding_spec.tool_names

    async def test_plan_execute_mode_composes_domain_agents_plus_planning_tools(self) -> None:
        """Regression test for the bug this fix originally addressed: the
        `planExecute` mode must compose domain agents (connector tools
        claimed away behind e.g. `coding_agent`) while STILL granting the
        planning tools composition never claims (see `PLANNING_TOOL_NAMES`
        threading in `factory.py`'s `plan_execute` branches)."""
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        agent, runtime, _goal, _clarifying = await factory.create(context, context.llm, "planExecute", query="hello")

        for name in PLANNING_TOOL_NAMES:
            assert name in agent.spec.tool_names

        if "run_code" not in runtime.tool_registry.names():
            pytest.skip("code execution disabled in this environment — no domain to compose")
        assert "coding_agent" in agent.spec.tool_names
        assert "run_code" not in agent.spec.tool_names

    async def test_plan_execute_mode_keeps_flat_tool_names_when_composition_off(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("PIPESHUB_USE_COMPOSED_AGENTS", "false")
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        agent, runtime, _goal, _clarifying = await factory.create(context, context.llm, "planExecute", query="hello")

        # See `test_quick_mode_uses_flat_react_loop` for why `list_toolsets`/
        # `fetch_tools` are excluded from this comparison.
        assert set(agent.spec.tool_names) == set(runtime.tool_registry.names()) - set(LAZY_ONLY_TOOL_NAMES)

    async def test_deep_mode_top_level_is_never_composed(self) -> None:
        """`OrchestratorLoop`'s OWN `spec.tool_names` keeps its four
        coordination tools regardless of composition — the composed
        AgentTool delegates augment the SPAWN POOL (see the next test),
        never the top-level orchestrator's own grant."""
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        agent, _runtime, _goal, _clarifying = await factory.create(context, context.llm, "deep", query="hello")

        assert "coding_agent" not in agent.spec.tool_names

    async def test_deep_mode_composes_domain_agents_into_spawn_pool(self) -> None:
        """Deep mode now registers domain agents too (unlike the pre-redesign
        behavior) — the SHARED registry gains `coding_agent` etc., and
        `spawn_agent`'s default pool (`spec_factory`'s `default_tool_names`)
        includes it instead of the raw flat tool list."""
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        _agent, runtime, _goal, _clarifying = await factory.create(context, context.llm, "deep", query="hello")

        if "run_code" not in runtime.tool_registry.names():
            pytest.skip("code execution disabled in this environment — no domain to compose")
        assert runtime.tool_registry.has("coding_agent")

        child_spec = runtime.spec_factory("some-workstream")
        assert "coding_agent" in child_spec.tool_names
        assert "run_code" not in child_spec.tool_names

    async def test_deep_mode_spawn_pool_stays_flat_when_composition_off(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("PIPESHUB_USE_COMPOSED_AGENTS", "false")
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        _agent, runtime, _goal, _clarifying = await factory.create(context, context.llm, "deep", query="hello")

        assert not runtime.tool_registry.has("coding_agent")
        from app.agents.agent_loop.loops.orchestrator import COORDINATION_TOOL_NAMES

        child_spec = runtime.spec_factory("some-workstream")
        assert set(child_spec.tool_names) == {
            n for n in runtime.tool_registry.names() if n not in COORDINATION_TOOL_NAMES
        }

    async def test_quick_mode_run_code_does_not_advertise_parent_results(self) -> None:
        """Regression: quick mode grants `run_code` directly to the flat
        top-level agent — no `coding_agent` `AgentTool` ever wraps it, so
        `PARENT_RESULTS_INPUT_PATH` is never staged (see `agent_tool.py`'s
        `share_parent_results`). The tool's own description must say so,
        or the model writes code that unconditionally opens a file that
        will never exist (the bug this fix addresses)."""
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        _agent, runtime, _goal, _clarifying = await factory.create(context, context.llm, "quick", query="hello")

        if not runtime.tool_registry.has("run_code"):
            pytest.skip("code execution disabled in this environment")
        run_code = runtime.tool_registry.resolve_by_name("run_code")
        assert "MAY have it pre-loaded" not in run_code.description

    async def test_react_mode_coding_agent_run_code_advertises_parent_results(self) -> None:
        """The inverse: once `coding_agent` actually claims `run_code`
        (composed modes, the only path that ever stages the file — see
        `domain_agents.py`'s `share_parent_results=True`), the promise in
        the description must still hold."""
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        agent, runtime, _goal, _clarifying = await factory.create(context, context.llm, "react", query="hello")

        if "coding_agent" not in agent.spec.tool_names:
            pytest.skip("code execution disabled in this environment — no domain to compose")
        run_code = runtime.tool_registry.resolve_by_name("run_code")
        assert PARENT_RESULTS_INPUT_PATH in run_code.description
        assert "MAY have it pre-loaded" in run_code.description

    async def test_composition_kill_switch_off_run_code_does_not_advertise_parent_results(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """With domain composition off, `react` mode falls back to the flat
        grant (see `test_react_mode_keeps_full_tool_registry_names_when_
        composition_off` above) — `run_code` is granted directly again, so
        the promise must be withdrawn exactly as it is for quick mode."""
        monkeypatch.setenv("PIPESHUB_USE_COMPOSED_AGENTS", "false")
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        _agent, runtime, _goal, _clarifying = await factory.create(context, context.llm, "react", query="hello")

        if not runtime.tool_registry.has("run_code"):
            pytest.skip("code execution disabled in this environment")
        run_code = runtime.tool_registry.resolve_by_name("run_code")
        assert "MAY have it pre-loaded" not in run_code.description

    async def test_auto_mode_invokes_classifier(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.agents.agent_loop.intent import IntentRouteDecision

        async def _fake_parse_intent(*_args: Any, **_kwargs: Any) -> IntentRouteDecision:
            return IntentRouteDecision(reasoning="test", rewritten_query="hello", route="react")

        monkeypatch.setattr("app.agents.agent_loop.router.parse_intent_and_route", _fake_parse_intent)
        context = make_context(llm=FakeChatModel())
        factory = PipesHubAgentFactory()

        agent, _runtime, _goal, _clarifying = await factory.create(context, context.llm, "auto", query="hello")

        assert isinstance(agent.spec.loop, ReActLoop)


class TestSandboxUnavailableFailsClosed:
    """With `SANDBOX_MODE` unset or invalid the chat must still build, but
    without `run_code`/`install_packages`/`read_sandbox_file`: the old
    behaviour silently fell back to executing generated code as a
    subprocess of the query service."""

    _SANDBOX_TOOLS = ("run_code", "install_packages", "read_sandbox_file")

    async def test_explicit_local_registers_sandbox_tools(self, monkeypatch) -> None:
        monkeypatch.setenv("SANDBOX_MODE", "local")
        monkeypatch.setenv("SANDBOX_ALLOW_LOCAL", "true")
        context = make_context(llm=FakeChatModel())

        _agent, runtime, _goal, _clarifying = await PipesHubAgentFactory().create(
            context, context.llm, "quick", query="hello",
        )

        assert all(runtime.tool_registry.has(n) for n in self._SANDBOX_TOOLS)
        assert context.sandbox_manager is not None

    @pytest.mark.parametrize("mode", [None, "", "docekr", "local"])
    async def test_unset_or_invalid_mode_skips_sandbox_tools_without_failing_chat(
        self, monkeypatch, caplog, mode,
    ) -> None:
        # `local` is in the list because without the dev flag it is refused too.
        monkeypatch.delenv("SANDBOX_ALLOW_LOCAL", raising=False)
        if mode is None:
            monkeypatch.delenv("SANDBOX_MODE", raising=False)
        else:
            monkeypatch.setenv("SANDBOX_MODE", mode)
        context = make_context(llm=FakeChatModel())
        from app.utils import logging_fields
        from app.utils.logger import log_record_fields

        monkeypatch.setattr(logging_fields, "_log_once_last", {})

        with caplog.at_level(logging.DEBUG):
            for _turn in range(2):
                _agent, runtime, _goal, _clarifying = await PipesHubAgentFactory().create(
                    context, context.llm, "quick", query="hello",
                )

        assert not any(runtime.tool_registry.has(n) for n in self._SANDBOX_TOOLS)
        assert getattr(context, "sandbox_manager", None) is None
        # A deployment fact: warned once per process, not per turn; each turn's build line says it.
        skipped = [r for r in caplog.records if r.getMessage() == "code_execution.unavailable"]
        assert [(r.levelno, log_record_fields(r)["error_type"]) for r in skipped] == [(logging.WARNING, "SandboxUnavailableError")]
        builds = [log_record_fields(r) for r in caplog.records if r.getMessage() == "agent.build.end"]
        assert [b["code_execution"] for b in builds] == ["unavailable", "unavailable"]


class TestRetrievedImagesHaveOneDeliveryPath:
    """Images a tool returns reach a provider that rejects them in a tool
    result through the transport alone (CE-17): no model gets a PRE_MODEL
    fallback that would deliver them a second time, and tools get no flag
    telling them to stash a copy for one."""

    async def test_no_fallback_hook_or_stash_flag_for_an_ollama_shaped_model(self) -> None:
        class ChatOllama(FakeChatModel):
            pass

        context = make_context(llm=ChatOllama())
        _agent, runtime, _goal, _clarifying = await PipesHubAgentFactory().create(
            context, context.llm, "quick", query="hello",
        )

        assert not any("retrieved_image" in name for name in _pre_model_qualnames(runtime.hooks))
        assert "supports_multipart_tool_result" not in context.tool_state


class TestOneBuildLinePerTurn:
    """P3b: one `agent.build.end` INFO per create, scalars only; the wiring's other lines are DEBUG."""

    _WIRING = (
        "app.agents.agent_loop.factory", "app.agents.agent_loop.tool_loader", "app.agents.agent_loop.lazy_tools_wiring",
        "app.agents.agent_loop.domain_agents", "app.agents.agent_loop.intent",
    )

    @pytest.mark.parametrize("mode", ["quick", "react", "deep"])
    async def test_one_info_line(self, mode: str, caplog: pytest.LogCaptureFixture) -> None:
        from app.utils.logger import log_record_fields

        caplog.set_level(logging.DEBUG)
        context = make_context(llm=FakeChatModel())

        await PipesHubAgentFactory().create(context, context.llm, mode, query="hello")

        info = [r for r in caplog.records if r.name in self._WIRING and r.levelno == logging.INFO]
        assert [r.getMessage() for r in info] == ["agent.build.end"]
        fields = log_record_fields(info[0])
        assert fields["mode"] == mode and fields["tool_disclosure"] in ("lazy", "eager")
        assert {"loop", "tools", "tools_registered", "code_execution", "duration_ms", "has_knowledge"} <= fields.keys()
        assert all(isinstance(v, (str, int, float, bool)) for v in fields.values())

    async def test_domain_agents_counts_the_agents_built_not_the_catalogue(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        from app.utils.logger import log_record_fields

        # Only the sandbox tools are registered, so of the catalogue only `coding_agent` claims any.
        monkeypatch.setenv("SANDBOX_MODE", "local")
        monkeypatch.setenv("SANDBOX_ALLOW_LOCAL", "true")
        caplog.set_level(logging.INFO)
        context = make_context(llm=FakeChatModel())

        agent, _runtime, _goal, _clarifying = await PipesHubAgentFactory().create(
            context, context.llm, "react", query="hello",
        )

        assert [n for n in agent.spec.tool_names if n.endswith("_agent")] == ["coding_agent"]
        builds = [log_record_fields(r) for r in caplog.records if r.getMessage() == "agent.build.end"]
        assert [b["domain_agents"] for b in builds] == [1]


class TestAPrivateTurnsWindow:
    """Whatever window a caller passes (a saved agent passes the model's stored context length), a Private turn's
    model is shaped for its profile's window; Cloud keeps the caller's."""

    @staticmethod
    def _profile(mode: str):  # noqa: ANN205
        import dataclasses

        from app.agents.chat_modes.private_mode import ChatProfile
        from app.ai_mode.budget import STARTING_BUDGETS
        from app.ai_mode.contract import load_contract
        from app.ai_mode.resolver import ResolvedMode

        contract = load_contract()
        budget = STARTING_BUDGETS[mode]
        if budget.max_prompt_tokens is None:  # gpu_large: the endpoint probe sets it (an 8K slot here)
            budget = dataclasses.replace(budget, max_prompt_tokens=6_000, max_output_tokens=2_000)
        return ChatProfile(
            ResolvedMode(mode, contract.policy(mode), "stored", False, None, contract.version, {}), budget,
        )

    @pytest.mark.parametrize("mode", ["cpu", "gpu_small", "gpu_large"])
    def test_a_stored_window_larger_than_the_budget_is_capped(self, mode: str) -> None:
        from app.agents.agent_loop.factory import _turn_window

        profile = self._profile(mode)
        assert _turn_window(profile, 131_072, 131_072) == profile.window(131_072) < 131_072
        assert _turn_window(profile, None, 131_072) == profile.window(131_072)

    def test_cloud_keeps_the_callers_window(self) -> None:
        from app.agents.agent_loop.factory import _turn_window
        from app.agents.chat_modes.private_mode import CLOUD_PROFILE

        assert _turn_window(CLOUD_PROFILE, 131_072, 64_000) == 131_072
        assert _turn_window(CLOUD_PROFILE, None, 64_000) is None
