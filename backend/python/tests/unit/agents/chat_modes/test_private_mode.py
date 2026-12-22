"""The chat profile a turn gets from its AI mode, and what each mode changes about the turn."""

from __future__ import annotations

import pytest

from app.agents.chat_modes.policy import (
    AGENT_POLICY,
    INTERNAL_SEARCH_POLICY,
    WEB_SEARCH_POLICY,
    AgentCapabilities,
    resolve_agent_policy,
)
from app.agents.chat_modes.private_mode import (
    CLOUD_PROFILE,
    FETCH_TOOL,
    SEARCH_TOOL,
    ChatProfile,
    bound_profile,
    private_mode_policy,
    side_call_allowed,
)
from app.ai_mode.budget import STARTING_BUDGETS, UNCHANGED
from app.ai_mode.contract import load_contract
from app.ai_mode.resolver import ResolvedMode


def _profile(mode: str) -> ChatProfile:
    contract = load_contract()
    resolved = ResolvedMode(mode, contract.policy(mode), "stored", False, None, contract.version, {})
    return ChatProfile(resolved, STARTING_BUDGETS[mode] if resolved.private else UNCHANGED)


class TestCloudIsToday:
    @pytest.mark.parametrize("profile", [CLOUD_PROFILE, _profile("cloud")])
    def test_cloud_changes_nothing(self, profile: ChatProfile) -> None:
        assert not profile.private and not profile.compact
        assert profile.tools is None and profile.web_search and profile.built_agents
        assert profile.reasoning_effort(None) is None and profile.reasoning_effort("max") == "max"
        assert profile.window(128_000) == 128_000
        assert all(profile.side_call(name) for name in ("grep", "rewrite", "expansion", "compaction", "intent"))
        for policy in (AGENT_POLICY, WEB_SEARCH_POLICY, INTERNAL_SEARCH_POLICY):
            assert private_mode_policy(policy, profile) is policy

    def test_with_nothing_bound_every_side_call_runs(self) -> None:
        assert side_call_allowed("grep") and side_call_allowed("rewrite")


class TestCpu:
    def test_the_compact_profile_with_two_tools_and_no_side_calls(self) -> None:
        cpu = _profile("cpu")
        assert cpu.private and cpu.compact
        assert cpu.tools == (SEARCH_TOOL, FETCH_TOOL)
        assert not any(cpu.side_call(n) for n in ("grep", "rewrite", "expansion", "compaction", "intent", "planner"))
        assert not cpu.web_search and not cpu.built_agents and cpu.agent_chat_as_quick
        # Off is "none" (not floored to "low"), and the asker's choice wins.
        assert cpu.reasoning_effort(None) == "none" and cpu.reasoning_effort("medium") == "medium"

    def test_the_window_is_never_more_than_the_call_budget(self) -> None:
        cpu = _profile("cpu")
        budget = STARTING_BUDGETS["cpu"]
        assert cpu.window(32_768) == budget.max_prompt_tokens + budget.max_output_tokens
        assert cpu.window(2_000) == 2_000

    def test_agent_chat_is_a_quick_search_and_web_search_is_off(self) -> None:
        cpu = _profile("cpu")
        import dataclasses

        quick = private_mode_policy(AGENT_POLICY, cpu)
        assert quick == dataclasses.replace(INTERNAL_SEARCH_POLICY, system_prompt_key="agent")
        assert quick.system_prompt_key == "agent", "the workspace's agent instructions still apply"
        assert private_mode_policy(WEB_SEARCH_POLICY, cpu) is INTERNAL_SEARCH_POLICY
        assert private_mode_policy(INTERNAL_SEARCH_POLICY, cpu) is INTERNAL_SEARCH_POLICY

    def test_an_agent_turn_with_internal_search_off_keeps_it_off(self) -> None:
        from app.agents.chat_modes.policy import AgentCapabilities, resolve_agent_policy

        no_search = resolve_agent_policy(AgentCapabilities(internal_search=False, web_search=True))
        # cpu runs agent chat as a quick search: still nothing searched.
        quick = private_mode_policy(no_search, _profile("cpu"))
        assert not quick.has_knowledge and not quick.prefetch_retrieval and not quick.include_web_search
        # gpu_large keeps agent chat but has web search off: no web, and internal search stays off.
        large = private_mode_policy(no_search, _profile("gpu_large"))
        assert not large.has_knowledge and not large.include_web_search

    def test_a_bound_profile_reaches_side_call_sites(self) -> None:
        with bound_profile(_profile("cpu")):
            assert not side_call_allowed("grep")
        assert side_call_allowed("grep")


class TestGpuSmall:
    def test_chats_as_cpu_does_a_quick_search_with_no_side_calls(self) -> None:
        small = _profile("gpu_small")
        assert private_mode_policy(AGENT_POLICY, small) == private_mode_policy(AGENT_POLICY, _profile("cpu"))
        assert private_mode_policy(WEB_SEARCH_POLICY, small) is INTERNAL_SEARCH_POLICY
        assert not small.side_call("intent") and not small.side_call("grep")
        assert small.compact and small.tools == _profile("cpu").tools and not small.built_agents


class TestGpuLarge:
    def test_agents_stay_but_web_search_is_left_out(self) -> None:
        large = _profile("gpu_large")
        policy = private_mode_policy(resolve_agent_policy(AgentCapabilities(web_search=True, deep_search=True)), large)
        assert policy.name == "agent" and not policy.include_web_search and not policy.deep_research


@pytest.mark.parametrize(("mode", "default"), [("cpu", "none"), ("gpu_small", "none"), ("gpu_large", "high")])
def test_with_no_choice_the_mode_decides_and_a_choice_always_wins(mode: str, default: str) -> None:
    profile = _profile(mode)
    assert profile.reasoning_effort(None) == default
    assert profile.reasoning_effort("") == default
    assert profile.reasoning_effort("low") == "low"
