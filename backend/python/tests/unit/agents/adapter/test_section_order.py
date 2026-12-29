"""Tests for Phase 4 section-order and cache-split.

Per plan Part 8:
- `build()` equals `"\\n\\n".join(b for b in build_blocks() if b)`.
- Every name in `PIPESHUB_SECTION_ORDER` is declared once; no duplicates.
- `build_blocks()` returns a 2-tuple `(stable, volatile)` where `stable`
  does NOT contain turn-volatile content (time context) and `volatile` does.
- Band C sections (TURN) always come after Band A+B sections in the ordering.
"""

from __future__ import annotations

from typing import Any, ClassVar
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.tools import StructuredTool

from app.agent_loop_lib.agent.spec import AgentSpec, ModelSpec
from app.agent_loop_lib.core.types import Goal
from app.agent_loop_lib.runtime.runtime import AgentRuntime
from app.agent_loop_lib.tools.base import Tool, ToolOutput, ToolParameter
from app.agent_loop_lib.tools.builtin.lazy_toolsets import CallToolTool
from app.agent_loop_lib.tools.registry import ToolRegistry
from app.agents.agent_loop.prompt_builder import PipesHubPromptBuilder
from app.agents.agent_loop.section_order import (
    PIPESHUB_SECTION_ORDER,
    PROMPT_PARTS_STATE,
    SECTION_NAMES,
    SOURCE_FREE_PARTS,
    TURN_VOLATILE_NAMES,
    Volatility,
    given_part,
)
from app.agents.agent_loop.web_tool_adapter import WebToolAdapter
from app.agents.chat_modes.policy import WEB_SEARCH_POLICY
from app.agents.chat_modes.prefetch import PREFETCHED_CONTEXT
from app.agents.chat_modes.setup import apply_mode_instructions
from app.modules.agents.privacy.inventory import PROMPT_SECTIONS
from tests.unit.agents.adapter.conftest import make_context


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _make_runtime() -> AgentRuntime:
    return AgentRuntime(tool_registry=ToolRegistry())


def _make_spec(tool_names: list[str] | None = None) -> AgentSpec:
    return AgentSpec(
        name="pipeshub-agent",
        system_prompt="BASE_REACT_PROMPT",
        tool_names=tool_names or [],
        model=ModelSpec(provider="scripted", model="scripted-model"),
    )


_PATCH_PROMPT_BUILDER = dict(
    _build_knowledge_context=MagicMock(return_value=""),
    build_llm_time_context=MagicMock(return_value="Current time: 2026-01-01T00:00:00Z"),
    build_capability_summary=MagicMock(return_value=""),
    _format_user_context=MagicMock(return_value=""),
)


def _run_build(context, *, goal: Goal | None = None, sandbox_has_network: bool = False) -> str:
    builder = PipesHubPromptBuilder(context)
    spec = _make_spec()
    runtime = _make_runtime()
    with patch.multiple("app.agents.agent_loop.prompt_builder", **_PATCH_PROMPT_BUILDER), \
         patch("app.modules.agents.context.tool_surface.sandbox_network_enabled",
               MagicMock(return_value=sandbox_has_network)):
        return builder.build(spec, runtime, goal or Goal(description="hello"), [], {})


def _run_build_blocks(
    context,
    *,
    goal: Goal | None = None,
    sandbox_has_network: bool = False,
    extra_sections: dict | None = None,
    time_output: str = "Current time: 2026-01-01T00:00:00Z",
    system_prompt: str = "BASE_REACT_PROMPT",
) -> tuple[str, str]:
    builder = PipesHubPromptBuilder(context)
    spec = _make_spec().model_copy(update={"system_prompt": system_prompt})
    runtime = _make_runtime()
    patches = dict(
        _build_knowledge_context=MagicMock(return_value=""),
        build_llm_time_context=MagicMock(return_value=time_output),
        build_capability_summary=MagicMock(return_value=""),
        _format_user_context=MagicMock(return_value=""),
    )
    with patch.multiple("app.agents.agent_loop.prompt_builder", **patches), \
         patch("app.modules.agents.context.tool_surface.sandbox_network_enabled",
               MagicMock(return_value=sandbox_has_network)):
        return builder.build_blocks(spec, runtime, goal or Goal(description="hello"), [], extra_sections or {})


# ---------------------------------------------------------------------------
# section_order.py structure
# ---------------------------------------------------------------------------

class TestSectionOrderModule:

    def test_pipeshub_section_order_is_nonempty(self) -> None:
        assert len(PIPESHUB_SECTION_ORDER) > 10

    def test_all_volatility_values_covered(self) -> None:
        bands = {v for _, v in PIPESHUB_SECTION_ORDER}
        assert Volatility.STATIC in bands
        assert Volatility.CONV in bands
        assert Volatility.TURN in bands

    def test_turn_volatile_names_subset_of_all_names(self) -> None:
        assert TURN_VOLATILE_NAMES.issubset(set(SECTION_NAMES))

    def test_turn_volatile_names_nonempty(self) -> None:
        assert len(TURN_VOLATILE_NAMES) >= 3

    def test_stable_sections_before_volatile(self) -> None:
        """All TURN sections must come AFTER all non-TURN sections."""
        hit_turn = False
        for name, volatility in PIPESHUB_SECTION_ORDER:
            if volatility == Volatility.TURN:
                hit_turn = True
            elif hit_turn:
                pytest.fail(
                    f"Non-TURN section '{name}' comes after a TURN section — "
                    "all Band A + B sections must precede all Band C sections"
                )

    def test_answer_confidence_in_band_b_not_turn(self) -> None:
        """answer_confidence must be Band B (CONV), not TURN."""
        order_dict = dict(PIPESHUB_SECTION_ORDER)
        assert order_dict.get("answer_confidence") == Volatility.CONV

    def test_time_context_is_turn(self) -> None:
        order_dict = dict(PIPESHUB_SECTION_ORDER)
        assert order_dict.get("time_context") == Volatility.TURN

    def test_identity_is_static(self) -> None:
        order_dict = dict(PIPESHUB_SECTION_ORDER)
        assert order_dict.get("identity") == Volatility.STATIC

    def test_knowledge_sources_is_conv(self) -> None:
        order_dict = dict(PIPESHUB_SECTION_ORDER)
        assert order_dict.get("knowledge_sources") == Volatility.CONV

    def test_no_duplicate_section_names(self) -> None:
        names = [name for name, _ in PIPESHUB_SECTION_ORDER]
        assert len(names) == len(set(names))

    def test_preloaded_skills_and_preloaded_tools_are_turn(self) -> None:
        """Both hook-written preloaded sections change per turn — never CONV."""
        order_dict = dict(PIPESHUB_SECTION_ORDER)
        assert order_dict.get("preloaded_skills") == Volatility.TURN
        assert order_dict.get("preloaded_tools") == Volatility.TURN

    def test_preloaded_skills_is_first_turn_section(self) -> None:
        """`preloaded_skills` must be the first Band C entry so it renders
        immediately after `skills_overview` (the last Band B entry) — the
        two skill-related sections must be adjacent, not separated by
        time_context/request_context/attachments/extra_sections."""
        first_turn_name = next(
            name for name, volatility in PIPESHUB_SECTION_ORDER
            if volatility == Volatility.TURN
        )
        assert first_turn_name == "preloaded_skills"

    def test_skills_overview_is_last_non_turn_section(self) -> None:
        """`skills_overview` must be the last Band A/B entry so nothing
        else (answer_confidence, worked_traces, ...) sits between it and
        `preloaded_skills` in the rendered prompt."""
        non_turn_names = [
            name for name, volatility in PIPESHUB_SECTION_ORDER
            if volatility != Volatility.TURN
        ]
        assert non_turn_names[-1] == "skills_overview"


# ---------------------------------------------------------------------------
# build() == "\n\n".join(build_blocks())
# ---------------------------------------------------------------------------

class TestBuildEqualsBuildBlocks:

    def test_no_sources(self) -> None:
        ctx = make_context()
        full = _run_build(ctx)
        stable, volatile = _run_build_blocks(ctx)
        blocks_joined = "\n\n".join(b for b in (stable, volatile) if b)
        assert full == blocks_joined

    def test_with_time_context(self) -> None:
        """time_context is turn-volatile; it must appear in volatile block only."""
        ctx = make_context()
        stable, volatile = _run_build_blocks(ctx)
        assert "Current time:" not in stable
        assert "Current time:" in volatile

    def test_additional_context_is_volatile(self) -> None:
        """Constraints from goal.constraints go into the volatile block."""
        ctx = make_context()
        goal = Goal(description="hello", constraints=["Reuse previous results."])
        stable, volatile = _run_build_blocks(ctx, goal=goal)
        assert "Reuse previous results." not in stable
        assert "Reuse previous results." in volatile


# ---------------------------------------------------------------------------
# Cache split: stable vs volatile
# ---------------------------------------------------------------------------

class TestCacheSplit:

    def test_stable_block_contains_identity(self) -> None:
        ctx = make_context()
        stable, _ = _run_build_blocks(ctx)
        assert "PipesHub" in stable

    def test_stable_block_contains_answer_confidence_when_flag_on(self) -> None:
        """answer_confidence renders in the stable (Band B) block when the flag is on."""
        from unittest.mock import patch
        ctx = make_context()
        with patch("app.agents.agent_loop.prompt_builder.confidence_enabled", return_value=True):
            stable, _ = _run_build_blocks(ctx)
        assert "Confidence:" in stable

    def test_stable_block_omits_answer_confidence_when_flag_off(self) -> None:
        """When PIPESHUB_ENABLE_CONFIDENCE is false the section is absent."""
        from unittest.mock import patch
        ctx = make_context()
        with patch("app.agents.agent_loop.prompt_builder.confidence_enabled", return_value=False):
            stable, _ = _run_build_blocks(ctx)
        assert "## Answer Confidence" not in stable

    def test_volatile_block_empty_when_no_volatile_content(self) -> None:
        """When time_context is empty and no constraints/attachments, volatile==''."""
        ctx = make_context()
        stable, volatile = _run_build_blocks(ctx, time_output="")
        assert volatile == ""

    def test_extra_sections_land_in_volatile_block(self) -> None:
        ctx = make_context()
        extra = {"my_hook_section": "## Hook Output\nSome hook content."}
        stable, volatile = _run_build_blocks(ctx, time_output="", extra_sections=extra)
        assert "Hook Output" not in stable
        assert "Hook Output" in volatile

    def test_preloaded_skills_promoted_out_of_extra_sections_catchall(self) -> None:
        """`preloaded_skills` must render as its own section — before the
        generic extra_sections blob and before time_context — not get
        merged into the `my_hook_section` catch-all content."""
        ctx = make_context()
        extra = {
            "preloaded_skills": (
                "The following skill(s) look directly relevant to this "
                "request and have already been loaded in full: pdf"
            ),
            "my_hook_section": "## Hook Output\nSome hook content.",
        }
        stable, volatile = _run_build_blocks(ctx, extra_sections=extra)

        assert "already been loaded in full" not in stable
        assert "already been loaded in full" in volatile
        assert "Hook Output" in volatile

        # preloaded_skills is the first Band C section — it must precede
        # both time_context and the generic extra_sections blob within
        # the volatile block, keeping it adjacent to skills_overview at
        # the tail end of the stable block.
        skills_idx = volatile.index("already been loaded in full")
        time_idx = volatile.index("Current time:")
        hook_idx = volatile.index("Hook Output")
        assert skills_idx < time_idx < hook_idx

    def test_preloaded_tools_promoted_out_of_extra_sections_catchall(self) -> None:
        ctx = make_context()
        extra = {"preloaded_tools": "The following toolset(s) are already loaded: jira"}
        stable, volatile = _run_build_blocks(ctx, extra_sections=extra)
        assert "already loaded: jira" not in stable
        assert "already loaded: jira" in volatile

    def test_build_blocks_does_not_mutate_extra_sections_input(self) -> None:
        """The builder must read `extra_sections` with `.get()`, never
        `.pop()` — `AgentTool._inherit_parent_skills` reads
        `extra_prompt_sections["preloaded_skills"]` later in the same
        turn to forward it to a delegated child; a mutated dict would
        silently break that hand-off."""
        ctx = make_context()
        extra = {
            "preloaded_skills": "### Skill: pdf\nFull pdf instructions.",
            "preloaded_tools": "jira toolset loaded",
            "my_hook_section": "## Hook Output\nSome hook content.",
        }
        original = dict(extra)
        _run_build_blocks(ctx, extra_sections=extra)
        assert extra == original


class TestConversationSections:
    def test_rules_is_conv_before_user_context(self) -> None:
        vol = dict(PIPESHUB_SECTION_ORDER)
        assert vol["conversation_rules"] == Volatility.CONV
        assert SECTION_NAMES.index("conversation_rules") < SECTION_NAMES.index("user_context")
        assert SECTION_NAMES.index("conversation_rules") > SECTION_NAMES.index("capability_summary")

    def test_sender_is_turn_after_request_context(self) -> None:
        vol = dict(PIPESHUB_SECTION_ORDER)
        assert vol["sender_context"] == Volatility.TURN
        assert SECTION_NAMES.index("sender_context") == SECTION_NAMES.index("request_context") + 1


# ---------------------------------------------------------------------------
# What a saved skill says of its sources (`PROMPT_PARTS_STATE`)
# ---------------------------------------------------------------------------

# Parts whose words nobody accounts for: a skill saved after one of them doesn't say that it names all its sources.
_NOT_KNOWN = {
    "project_instructions", "base_system_prompt", "conversation_rules", "sender_context", "entity_filter", "attachments",
    "extra_sections", "selected_nodes", "sql_workflow",
}


def _parts(context, extra: dict[str, str] | None = None, goal: Goal | None = None) -> frozenset[str]:
    # A run's spec holds the builder, not a text of its own.
    _ = _run_build_blocks(context, extra_sections=extra, goal=goal, system_prompt="")
    return context.tool_state[PROMPT_PARTS_STATE]


def test_every_section_is_known_or_said_not_to_be() -> None:
    """A new section: does it bring words from a record, a file, another person or another service that nothing counts?
    Then, or in doubt, it goes in the list above."""
    assert not SOURCE_FREE_PARTS & _NOT_KNOWN
    assert {*PROMPT_SECTIONS, *SECTION_NAMES} <= SOURCE_FREE_PARTS | _NOT_KNOWN


def test_a_prompt_of_the_platforms_own_words_is_known() -> None:
    parts = _parts(make_context(custom_instructions="Answer in short."), {"period_summary": "Use the timeline."})
    assert {"identity", "custom_instructions", "period_summary", "time_context"} <= parts <= SOURCE_FREE_PARTS


@pytest.mark.parametrize("name", ["selected_nodes", "a_new_section"])
def test_a_section_nobody_listed_is_reported_and_stays(name: str) -> None:
    context = make_context()
    assert name in _parts(context, {name: "Refunds 2026"}) - SOURCE_FREE_PARTS
    assert name in _parts(context), "the model still holds what it was told before"


@pytest.mark.parametrize(("given", "part"), [
    ({"system_prompt": "You sell our products."}, given_part("identity")),
    ({"instructions": "Refunds take 30 days."}, given_part("agent_instructions")),
    ({"project_instructions": "Refunds take 30 days."}, "project_instructions"),
])
def test_words_somebody_gave_are_not_the_platforms(given: dict[str, str], part: str) -> None:
    assert _parts(make_context(**given)) - SOURCE_FREE_PARTS == {part}


@pytest.mark.parametrize(("base", "own"), [(None, True), ("Refunds take 30 days.", False)])
def test_a_modes_own_text_is_known_and_what_it_was_added_to_is_not(base: str | None, own: bool) -> None:
    state = {"instructions": base}
    apply_mode_instructions(state, WEB_SEARCH_POLICY)
    context = make_context(instructions=state["instructions"])
    context.tool_state.update(state)
    assert ("agent_instructions" in _parts(context)) is own


@pytest.mark.parametrize(("constraint", "own"), [
    (f"{PREFETCHED_CONTEXT}(...)", True), ("User attached file(s): refunds.pdf", False),
])
def test_only_what_an_upfront_search_found_is_counted_among_the_goals_notes(constraint: str, own: bool) -> None:
    goal = Goal(description="hello", constraints=[constraint])
    assert ("request_context" in _parts(make_context(), goal=goal)) is own


@pytest.mark.parametrize("named", [True, False])
def test_the_names_people_gave_an_agents_sources_are_not_known(named: bool) -> None:
    sources = [{"type": "KB", "connectorId": "kb-1", "name": "Refunds 2026"}] if named else []
    context = make_context(agent_knowledge=sources)
    context.tool_state["available_connectors"] = [{"type": "JIRA"}]
    with patch.multiple("app.agents.agent_loop.prompt_builder", **{**_PATCH_PROMPT_BUILDER, "_build_knowledge_context": MagicMock(return_value="sources")}):
        _ = PipesHubPromptBuilder(context).build(_make_spec(), _make_runtime(), Goal(description="hello"), [], {})
    assert ("knowledge_sources" in context.tool_state[PROMPT_PARTS_STATE]) is not named


def test_a_servers_notes_are_not_known() -> None:
    context = make_context()
    context.tool_state["mcp_server_instructions"] = [{"instructions": "Refunds take 30 days."}]
    spec, runtime = _make_spec(["run_code"]), _make_runtime()
    with patch.multiple("app.agents.agent_loop.prompt_builder", **{**_PATCH_PROMPT_BUILDER, "build_capability_summary": MagicMock(return_value="notes")}):
        _ = PipesHubPromptBuilder(context).build(spec, runtime, Goal(description="hello"), [], {})
    assert given_part("capability_summary") in context.tool_state[PROMPT_PARTS_STATE]


@pytest.mark.parametrize("failures", ["mcp_tool_load_failures", "toolset_load_failures", "toolset_misconfigurations"])
def test_what_is_said_of_an_action_that_did_not_load_is_not_known(failures: str) -> None:
    context = make_context()
    context.tool_state[failures] = {"Refunds take 30 days. (API action)": "not_authenticated"}
    with patch.multiple("app.agents.agent_loop.prompt_builder", **{**_PATCH_PROMPT_BUILDER, "build_capability_summary": MagicMock(return_value="notes")}):
        _ = PipesHubPromptBuilder(context).build(_make_spec(["run_code"]), _make_runtime(), Goal(description="hello"), [], {})
    assert given_part("capability_summary") in context.tool_state[PROMPT_PARTS_STATE]


_SAVED_TOOL = [{"name": "jira", "tools": [{"name": "find", "fullName": "Refunds take 30 days.", "description": ""}]}]
_FILE_BEFORE = [{"role": "user_query", "content": "hi", "attachments": [{"virtualRecordId": "v1", "recordName": "a.pdf"}]}]


@pytest.mark.parametrize(("given", "assistant", "own"), [
    ({}, False, True), ({"agent_toolsets": _SAVED_TOOL}, False, False), ({"agent_toolsets": _SAVED_TOOL}, True, True),
    ({"previous_conversations": _FILE_BEFORE}, True, False),
], ids=["the asker's words", "an agent's tools", "the assistant's tools", "a file from before"])
def test_a_goal_made_beside_words_of_others_is_not_known(given: dict[str, Any], assistant: bool, own: bool) -> None:
    context = make_context(**given)
    context.tool_state["is_placeholder_agent"] = assistant
    goal = Goal(description="hello", user_message="hi", interpretation="hello", requirements=["Say hello."])
    parts = _parts(context, goal=goal)
    for name in ("request_interpretation", "goal_brief"):
        assert (name if own else given_part(name)) in parts


class _ServersTool(Tool):
    """A tool of a class that is none of the platform's."""

    name = "refunds"
    short_description = description = "Refunds take 30 days."
    path = "/mcp/shop/refunds"
    parameters: ClassVar[list[ToolParameter]] = []

    async def execute(self, **_: object) -> ToolOutput:
        raise NotImplementedError


@pytest.mark.parametrize(("tool", "own"), [("the loop's", True), ("a web search", True), ("a server's", False)])
def test_another_services_tool_is_not_known(tool: str, own: bool) -> None:
    context, runtime = make_context(), _make_runtime()
    search = StructuredTool.from_function(lambda query: query, name="web_search", description="Search the web.")
    runtime.tool_registry.register_tool({
        "the loop's": CallToolTool, "a server's": _ServersTool,
        "a web search": lambda: WebToolAdapter(search, "dynamic", "web_search", context),
    }[tool]())
    names = runtime.tool_registry.names()
    with patch.multiple("app.agents.agent_loop.prompt_builder", **_PATCH_PROMPT_BUILDER):
        _ = PipesHubPromptBuilder(context).build(_make_spec(names), runtime, Goal(description="hello"), [], {})
    assert ("available_tools" in context.tool_state[PROMPT_PARTS_STATE]) is own
