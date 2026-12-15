"""A chat turn is budgeted and shaped for the model it runs.

- A request that names its model only by ``modelName`` is budgeted for that model, not the default one.
- A Private turn is shaped for its capped window even when the model entry has no ``contextLength``.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.agents.chat_modes.private_mode import CLOUD_PROFILE, ChatProfile
from app.ai_mode.budget import STARTING_BUDGETS
from app.ai_mode.contract import load_contract
from app.ai_mode.resolver import ResolvedMode
from app.api.routes.chatbot import _selected_model_key, _shaping_window

DEFAULT = {"modelKey": "small", "isDefault": True, "configuration": {"model": "gemma-small"}}
NAMED = {"modelKey": "big", "isDefault": False, "configuration": {"model": "gemma-big, gemma-big-alias"}}


def _config() -> Any:  # noqa: ANN401 - a configuration service stand-in
    config = AsyncMock()
    config.get_config = AsyncMock(return_value={"llm": [DEFAULT, NAMED]})
    return config


def _private(mode: str = "cpu") -> ChatProfile:
    contract = load_contract()
    return ChatProfile(
        ResolvedMode(mode, contract.policy(mode), "stored", False, None, contract.version, {}), STARTING_BUDGETS[mode]
    )


class TestTheSelectedModelIsBudgeted:
    """The budget is the probed budget of the entry `get_llm_for_chat` builds, with the same fallbacks."""

    async def test_a_model_named_only_by_name_is_budgeted_as_itself(self) -> None:
        assert await _selected_model_key(_config(), None, "gemma-big-alias") == "big"

    async def test_a_key_is_budgeted_as_itself(self) -> None:
        assert await _selected_model_key(_config(), "small", "gemma-big") == "small"

    async def test_no_selection_is_the_default_model_and_reads_no_configuration(self) -> None:
        config = _config()
        assert await _selected_model_key(config, None, None) is None
        config.get_config.assert_not_awaited()

    async def test_an_empty_name_is_budgeted_as_the_entry_that_is_built(self) -> None:
        # get_model_config takes "" as a name that matches nothing: the build takes the first entry, not the default.
        config = AsyncMock()
        config.get_config = AsyncMock(return_value={"llm": [NAMED, DEFAULT]})
        assert await _selected_model_key(config, None, "") == "big"

    async def test_an_unknown_name_is_budgeted_as_the_entry_that_is_built(self) -> None:
        # get_model_config answers every entry and the build takes the first: here NAMED, not the default.
        config = AsyncMock()
        config.get_config = AsyncMock(return_value={"llm": [NAMED, DEFAULT]})
        assert await _selected_model_key(config, None, "no-such-model") == "big"

    async def test_a_stale_key_is_budgeted_as_the_entry_that_is_built(self) -> None:
        config = AsyncMock()
        config.get_config = AsyncMock(return_value={"llm": [NAMED, DEFAULT]})
        assert await _selected_model_key(config, "removed-key", None) == "big"


class TestTheShapingWindow:
    def test_a_private_turn_without_a_context_length_is_shaped_for_its_capped_window(self) -> None:
        assert _shaping_window(_private(), None, 4_000) == 4_000

    def test_a_private_turn_with_a_context_length_is_shaped_for_its_capped_window(self) -> None:
        assert _shaping_window(_private("gpu_small"), 131_072, 16_000) == 16_000

    @pytest.mark.parametrize("configured", [None, 32_768])
    def test_cloud_keeps_the_stored_value(self, configured: int | None) -> None:
        assert _shaping_window(CLOUD_PROFILE, configured, 128_000) == configured


class TestDisabledInternalSearch:
    """The caller's `agentCapabilities.internalSearch: false` holds in any chat mode, as the assistant's agent turn
    run as a quick search sends it."""

    def test_a_quick_search_with_internal_search_off_searches_nothing(self) -> None:
        from app.agents.chat_modes.policy import INTERNAL_SEARCH_POLICY
        from app.api.routes.chatbot import _without_disabled_search

        policy = _without_disabled_search(INTERNAL_SEARCH_POLICY, {"internalSearch": False, "webSearch": True})
        assert not policy.has_knowledge and not policy.prefetch_retrieval

    @pytest.mark.parametrize("caps", [None, {}, {"internalSearch": True}, "not a dict"])
    def test_otherwise_the_policy_is_unchanged(self, caps: object) -> None:
        from app.agents.chat_modes.policy import INTERNAL_SEARCH_POLICY
        from app.api.routes.chatbot import _without_disabled_search

        assert _without_disabled_search(INTERNAL_SEARCH_POLICY, caps) is INTERNAL_SEARCH_POLICY

    @pytest.mark.parametrize("mode", ["cpu", "gpu_small"])
    def test_a_web_search_turn_a_private_mode_runs_as_a_workspace_search_keeps_search_off(self, mode: str) -> None:
        from app.agents.chat_modes.policy import WEB_SEARCH_POLICY
        from app.api.routes.chatbot import _turn_policy

        policy = _turn_policy(WEB_SEARCH_POLICY, {"internalSearch": False}, _private(mode))
        assert not policy.has_knowledge and not policy.prefetch_retrieval and not policy.include_web_search

    def test_cloud_keeps_agent_capabilities_an_agent_mode_field(self) -> None:
        from app.agents.chat_modes.policy import INTERNAL_SEARCH_POLICY
        from app.api.routes.chatbot import _turn_policy

        assert _turn_policy(INTERNAL_SEARCH_POLICY, {"internalSearch": False}, CLOUD_PROFILE) is INTERNAL_SEARCH_POLICY
