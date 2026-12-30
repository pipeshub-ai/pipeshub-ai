"""What a Private mode turns off around the chat: the grep side call, the /search rewrite, and built agents."""

from __future__ import annotations

import contextlib
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.agents.chat_modes.private_mode import CLOUD_PROFILE, ChatProfile, bound_profile
from app.ai_mode.budget import STARTING_BUDGETS, UNCHANGED
from app.ai_mode.contract import load_contract
from app.ai_mode.resolver import ResolvedMode
from tests.support.ai_mode_config import resolver_ready
from tests.support.bound_org import bound_like_auth


def _profile(mode: str) -> ChatProfile:
    contract = load_contract()
    resolved = ResolvedMode(mode, contract.policy(mode), "stored", False, None, contract.version, {})
    return ChatProfile(resolved, STARTING_BUDGETS[mode] if resolved.private else UNCHANGED)


class TestGrepSideCall:
    async def _run(self, profile: ChatProfile) -> AsyncMock:
        from app.utils import pattern_match
        from harness_core.kernel.core.usage_source import current_llm_usage_source

        labels: list[str] = []

        async def generate_side_effect(**kwargs: object) -> None:
            labels.append(current_llm_usage_source())

        generate = AsyncMock(side_effect=generate_side_effect)
        generate.labels = labels
        with (
            patch.object(pattern_match, "check_pattern_match_eligible", new=AsyncMock(return_value=True)),
            patch.object(pattern_match, "_index_searcher", new=AsyncMock(return_value=None)),
            patch.object(pattern_match, "generate_grep_command_via_llm", new=generate),
            patch.object(pattern_match, "_grep_generation_llm", new=AsyncMock(return_value=object())),
            patch.object(pattern_match, "_grep_commands_cache", new={}),
            patch.object(pattern_match, "_run_commands", new=AsyncMock(return_value=[]), create=True),
            bound_profile(profile),
        ):
            # Only whether the model was asked matters here, not what the grep then finds.
            with contextlib.suppress(Exception):
                await pattern_match.run_pattern_match_with_llm_grep(
                    query="snapshot schedule", config_service=AsyncMock(), org_id="org-1", user_id="u1",
                    graph_provider=AsyncMock(), filters=None, logger_instance=logging.getLogger("t"), llm=object(),
                )
        return generate

    async def test_cloud_asks_the_model_for_grep_commands(self) -> None:
        assert (await self._run(CLOUD_PROFILE)).await_count == 1

    async def test_cpu_builds_them_from_the_query_without_a_model(self) -> None:
        assert (await self._run(_profile("cpu"))).await_count == 0

    async def test_where_a_private_mode_allows_it_the_call_is_never_labelled_main(self) -> None:
        assert (await self._run(_profile("gpu_large"))).labels == ["grep"]

    async def test_cloud_keeps_the_callers_label(self) -> None:
        assert (await self._run(CLOUD_PROFILE)).labels == ["main"]


class TestSearchRewrite:
    @pytest.mark.parametrize(("mode", "allowed"), [(None, True), ("cpu", False), ("gpu_small", False), ("gpu_large", True)])
    async def test_the_rewrite_runs_only_where_the_mode_allows_it(self, mode: str | None, allowed: bool) -> None:
        from app.api.routes.search import _model_rewrite_allowed

        config = AsyncMock()
        config.get_config.return_value = {}
        with bound_like_auth({"orgId": "org-1", "userId": "u1"}):
            assert await _model_rewrite_allowed(resolver_ready(config, ai_mode=mode)) is allowed

    async def test_an_unreadable_mode_searches_the_query_as_typed(self) -> None:
        from app.api.routes.search import _model_rewrite_allowed

        config = resolver_ready(AsyncMock())
        config.get_config.side_effect = ConnectionError("store down")
        with bound_like_auth({"orgId": "org-1", "userId": "u1"}):
            assert await _model_rewrite_allowed(config) is False

    async def test_a_private_deployment_floor_applies_with_no_org_bound(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.api.routes.search import _model_rewrite_allowed

        monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
        config = AsyncMock()
        config.get_config.return_value = {}
        assert await _model_rewrite_allowed(resolver_ready(config)) is False


class TestBuiltAgents:
    @pytest.mark.parametrize("mode", ["cpu", "gpu_small"])
    def test_cpu_and_gpu_small_refuse_an_agent_turn_with_its_code(self, mode: str) -> None:
        from app.api.routes.agent import refuse_agents_off_by_mode

        with pytest.raises(HTTPException) as refused:
            refuse_agents_off_by_mode(_profile(mode), "agent-key-1")
        # The shape Node relays as the refusal's code (`ai-stream.ts` `refusalFrom`): a 400 with `detail.code`.
        assert refused.value.status_code == 400
        detail: Any = refused.value.detail
        assert detail["code"] == "AI_MODE_AGENTS_OFF"
        assert detail["message"].startswith("Agents are turned off")

    @pytest.mark.parametrize("profile", [CLOUD_PROFILE, _profile("gpu_large")])
    def test_other_modes_run_agents(self, profile: ChatProfile) -> None:
        from app.api.routes.agent import refuse_agents_off_by_mode

        refuse_agents_off_by_mode(profile, "agent-key-1")

    def test_the_assistant_is_never_refused(self) -> None:
        from app.api.routes.agent import refuse_agents_off_by_mode

        refuse_agents_off_by_mode(_profile("cpu"), "agentIdPlaceholder")


class TestDurableRuns:
    def _services(self, mode: str | None) -> Any:  # noqa: ANN401
        config = AsyncMock()
        config.get_config.return_value = {}
        config = resolver_ready(config, ai_mode=mode)
        return SimpleNamespace(config_service=lambda: config)

    @pytest.mark.parametrize("mode", ["cpu", "gpu_small", "gpu_large"])
    @pytest.mark.parametrize("chat", [object(), None], ids=["assistant", "agent"])
    async def test_a_private_mode_refuses_every_durable_run_before_it_is_built(self, mode: str, chat: object) -> None:
        from app.harness.assembly import tool_environment
        from harness_core.driver.refusal import RunRefused

        built = AsyncMock()
        run = SimpleNamespace(org_id="org-1", chat=chat)
        with (
            patch("app.harness.assembly.chat.build_chat_environment", new=built),
            patch.object(tool_environment, "_agent_environment", new=built),
            pytest.raises(RunRefused) as refused,
        ):
            await tool_environment.build_tool_environment(run, self._services(mode), object())  # type: ignore[arg-type]
        assert refused.value.error_type == "AI_MODE_DURABLE_RUNS_OFF"
        built.assert_not_awaited()

    async def test_cloud_builds_the_run(self) -> None:
        from app.harness.assembly import tool_environment

        built = AsyncMock(return_value="environment")
        with patch.object(tool_environment, "_agent_environment", new=built):
            run = SimpleNamespace(org_id="org-1", chat=None)
            assert await tool_environment.build_tool_environment(run, self._services(None), object()) == "environment"  # type: ignore[arg-type]
