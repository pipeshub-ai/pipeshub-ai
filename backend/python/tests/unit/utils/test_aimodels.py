"""Unit tests for pure functions in app.utils.aimodels."""

from unittest.mock import MagicMock, patch

import pytest

from app.config.constants.ai_models import DEFAULT_EMBEDDING_MODEL
from app.utils.aimodels import (
    MAX_OUTPUT_TOKENS,
    MAX_OUTPUT_TOKENS_CLAUDE_4_5,
    MAX_OUTPUT_TOKENS_CLAUDE_MODERN,
    EmbeddingProvider,
    LLMProvider,
    ModelSettingsError,
    _get_anthropic_max_tokens,
    _is_openai_gpt5_model,
    _is_qwen_38_or_later,
    _reasoning_effort_kwargs,
    get_default_embedding_model,
    get_embedding_model,
    get_generator_model,
    is_multimodal_llm,
    model_default_reasoning_effort,
)
from app.utils.llm_api_mode_store import REASONING_MANDATORY_FALLBACK_EFFORT, LLMApiMode


# ---------------------------------------------------------------------------
# is_multimodal_llm
# ---------------------------------------------------------------------------
class TestIsMultimodalLlm:
    """Tests for is_multimodal_llm(config)."""

    def test_top_level_true(self):
        config = {"isMultimodal": True}
        assert is_multimodal_llm(config) is True

    def test_top_level_false(self):
        config = {"isMultimodal": False}
        assert is_multimodal_llm(config) is False

    def test_nested_true(self):
        config = {"configuration": {"isMultimodal": True}}
        assert is_multimodal_llm(config) is True

    def test_nested_false(self):
        config = {"configuration": {"isMultimodal": False}}
        assert is_multimodal_llm(config) is False

    def test_missing_key_returns_false(self):
        config = {"otherKey": "value"}
        assert is_multimodal_llm(config) is False

    def test_nested_missing_returns_false(self):
        config = {"configuration": {"otherKey": "value"}}
        assert is_multimodal_llm(config) is False

    def test_empty_config(self):
        assert is_multimodal_llm({}) is False

    def test_top_level_takes_precedence(self):
        config = {"isMultimodal": True, "configuration": {"isMultimodal": False}}
        assert is_multimodal_llm(config) is True

    def test_missing_configuration_key(self):
        config = {"isMultimodal": False}
        # Should not raise even without 'configuration' key
        assert is_multimodal_llm(config) is False


# ---------------------------------------------------------------------------
# _get_anthropic_max_tokens
# ---------------------------------------------------------------------------
class TestGetAnthropicMaxTokens:
    """Tests for _get_anthropic_max_tokens(model_name)."""

    def test_claude_4_5_sonnet(self):
        assert _get_anthropic_max_tokens("claude-4.5-sonnet") == MAX_OUTPUT_TOKENS_CLAUDE_4_5

    def test_claude_4_5_opus(self):
        assert _get_anthropic_max_tokens("claude-4.5-opus") == MAX_OUTPUT_TOKENS_CLAUDE_4_5

    def test_claude_4_5_in_name(self):
        assert _get_anthropic_max_tokens("anthropic.claude-4.5-haiku-20260301") == MAX_OUTPUT_TOKENS_CLAUDE_4_5

    def test_claude_haiku_4_5(self):
        assert _get_anthropic_max_tokens("claude-haiku-4-5") == MAX_OUTPUT_TOKENS_CLAUDE_4_5

    def test_claude_haiku_4_5_dated(self):
        assert _get_anthropic_max_tokens("claude-haiku-4-5-20251001") == MAX_OUTPUT_TOKENS_CLAUDE_4_5

    def test_claude_sonnet_5(self):
        assert _get_anthropic_max_tokens("claude-sonnet-5") == MAX_OUTPUT_TOKENS_CLAUDE_MODERN

    def test_claude_opus_4_8(self):
        assert _get_anthropic_max_tokens("claude-opus-4-8") == MAX_OUTPUT_TOKENS_CLAUDE_MODERN

    def test_claude_sonnet_4_6(self):
        assert _get_anthropic_max_tokens("claude-sonnet-4-6") == MAX_OUTPUT_TOKENS_CLAUDE_MODERN

    def test_claude_opus_4_6(self):
        assert _get_anthropic_max_tokens("claude-opus-4-6") == MAX_OUTPUT_TOKENS_CLAUDE_MODERN

    def test_claude_3_5_sonnet(self):
        assert _get_anthropic_max_tokens("claude-3.5-sonnet") == MAX_OUTPUT_TOKENS

    def test_claude_3_opus(self):
        assert _get_anthropic_max_tokens("claude-3-opus") == MAX_OUTPUT_TOKENS

    def test_claude_3_7_sonnet_dated_bedrock_id(self):
        assert (
            _get_anthropic_max_tokens("anthropic.claude-3-7-sonnet-20250219-v1:0")
            == MAX_OUTPUT_TOKENS_CLAUDE_4_5
        )

    def test_claude_3_7_sonnet_inference_profile(self):
        assert (
            _get_anthropic_max_tokens("us.anthropic.claude-3-7-sonnet-20250219-v1:0")
            == MAX_OUTPUT_TOKENS_CLAUDE_4_5
        )

    def test_claude_sonnet_4_dated_snapshot_not_treated_as_4_6(self):
        assert (
            _get_anthropic_max_tokens("anthropic.claude-sonnet-4-20250514-v1:0")
            == MAX_OUTPUT_TOKENS_CLAUDE_4_5
        )

    def test_claude_sonnet_4_without_minor(self):
        assert _get_anthropic_max_tokens("claude-sonnet-4") == MAX_OUTPUT_TOKENS_CLAUDE_4_5

    def test_future_claude_family_major_5(self):
        assert _get_anthropic_max_tokens("anthropic.claude-spirit-5") == MAX_OUTPUT_TOKENS_CLAUDE_MODERN

    def test_non_claude_model(self):
        assert _get_anthropic_max_tokens("gpt-4") == MAX_OUTPUT_TOKENS

    def test_empty_string(self):
        assert _get_anthropic_max_tokens("") == MAX_OUTPUT_TOKENS

    def test_max_tokens_constant_values(self):
        assert MAX_OUTPUT_TOKENS == 4096
        assert MAX_OUTPUT_TOKENS_CLAUDE_4_5 == 64000
        assert MAX_OUTPUT_TOKENS_CLAUDE_MODERN == 16384


# ---------------------------------------------------------------------------
# _reasoning_effort_kwargs
# ---------------------------------------------------------------------------
class TestReasoningEffortKwargs:
    """Tests for _reasoning_effort_kwargs(reasoning_effort, config)."""

    def test_returns_kwarg_when_reasoning_capable(self):
        config = {"isReasoning": True}
        assert _reasoning_effort_kwargs("high", config) == {"reasoning_effort": "high"}

    def test_returns_empty_when_not_reasoning_capable(self):
        """Passing reasoning_effort to a non-reasoning model integration raises
        UnsupportedParamsError in LangChain, so the kwarg must be omitted."""
        config = {"isReasoning": False}
        assert _reasoning_effort_kwargs("high", config) == {}

    def test_defaults_to_high_when_effort_is_none_and_reasoning_capable(self):
        """A reasoning-capable model with no explicit effort defaults to
        'high' rather than silently deferring to the provider's own default."""
        config = {"isReasoning": True}
        assert _reasoning_effort_kwargs(None, config) == {"reasoning_effort": "high"}

    def test_returns_empty_when_effort_is_none_and_not_reasoning(self):
        config = {"isReasoning": False}
        assert _reasoning_effort_kwargs(None, config) == {}

    def test_missing_is_reasoning_key_defaults_to_not_capable(self):
        assert _reasoning_effort_kwargs("max", {}) == {}

    def test_none_string_is_floored_to_low_not_forwarded_as_is(self):
        """'none' is distinct from Python None (let the provider decide), but
        is no longer offered as a UI choice and is silently floored to 'low'
        instead of actually disabling reasoning — see the docstring above."""
        config = {"isReasoning": True}
        assert _reasoning_effort_kwargs("none", config) == {"reasoning_effort": "low"}

    def test_max_mapped_to_xhigh_for_openai_provider(self):
        """Direct OpenAI routes through the Responses API to allow combining
        reasoning effort with bound function tools."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs("max", config, provider="openAI")
        assert result == {
            "reasoning": {"effort": "xhigh"},
            "use_responses_api": True,
        }

    def test_max_mapped_to_xhigh_for_azure_openai_provider(self):
        """Azure OpenAI has the same Chat Completions restriction as direct
        OpenAI, so it also routes through the Responses API."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs("max", config, provider="azureOpenAI")
        assert result == {
            "reasoning": {"effort": "xhigh"},
            "use_responses_api": True,
        }

    def test_max_passed_through_for_anthropic_provider(self):
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs("max", config, provider="anthropic")
        assert result == {"reasoning_effort": "max"}

    def test_none_mapped_to_low_for_anthropic(self):
        """'none' is floored to 'low' up front (Anthropic doesn't support
        'none' anyway; lowest valid is 'low')."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs("none", config, provider="anthropic")
        assert result == {"reasoning_effort": "low"}

    @pytest.mark.parametrize(
        ("model", "thinking", "temperature", "output_config"),
        [
            # langchain adds no thinking for 4.6, so it is sent explicitly
            ("claude-sonnet-4-6", {"type": "adaptive"}, None, {"effort": "high"}),
            ("claude-opus-4-6", {"type": "adaptive"}, None, {"effort": "high"}),
            # 4.5 and older 400 on adaptive; 5.x thinks by default
            ("claude-opus-4-5", None, 0.2, {"effort": "high"}),
            # Sonnet/Haiku 4.5 400 on `output_config.effort`
            ("claude-haiku-4-5", None, 0.2, None),
            ("claude-sonnet-4-5", None, 0.2, None),
            ("claude-sonnet-5-5", None, None, {"effort": "high"}),
        ],
    )
    def test_anthropic_request_payload_thinking(self, model, thinking, temperature, output_config) -> None:
        from langchain_core.messages import HumanMessage

        config = {"isReasoning": True, "configuration": {"apiKey": "k", "model": model}}
        llm = get_generator_model("anthropic", config, model, "high")
        payload = llm._get_request_payload([HumanMessage("hi")])
        assert payload.get("thinking") == thinking
        assert payload.get("temperature") == temperature
        assert payload.get("output_config") == output_config

    def test_claude_46_effort_off_sends_no_thinking(self) -> None:
        config = {"isReasoning": True, "allowDisabledReasoning": True}
        assert _reasoning_effort_kwargs(
            "none", config, provider="anthropic", model_name="claude-sonnet-4-6",
        ) == {}

    def test_claude_46_on_azure_drops_temperature(self) -> None:
        config = {
            "isReasoning": True,
            "configuration": {"apiKey": "k", "model": "claude-opus-4-6", "endpoint": "https://x.services.ai.azure.com/anthropic"},
        }
        with patch("langchain_anthropic.ChatAnthropic") as mock_cls:
            get_generator_model("azureAI", config, "claude-opus-4-6", "high")
        kwargs = mock_cls.call_args.kwargs
        assert kwargs["thinking"] == {"type": "adaptive"}
        assert "temperature" not in kwargs

    def test_max_mapped_to_high_for_gemini(self):
        """Gemini's highest thinking_level is 'high'."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs("max", config, provider="gemini")
        assert result == {"reasoning_effort": "high"}

    def test_none_floored_to_low_for_gemini(self):
        """'none' is floored to 'low' up front, before Gemini's own map ever
        sees it — Gemini's map only translates a genuine 'none' input to its
        'minimal' tier, which no caller can produce anymore."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs("none", config, provider="gemini")
        assert result == {"reasoning_effort": "low"}

    @pytest.mark.parametrize("provider", ["gemini", "vertexAI"])
    @pytest.mark.parametrize(
        "model_name", ["gemini-2.5-flash-image", "models/gemini-2.0-flash", "gemma-4-31b-it"]
    )
    def test_gemini_before_3_gets_no_thinking_level(
        self, provider: str, model_name: str
    ) -> None:
        config = {"isReasoning": True}
        assert (
            _reasoning_effort_kwargs(
                "high", config, provider=provider, model_name=model_name
            )
            == {}
        )

    @pytest.mark.parametrize("provider", ["gemini", "vertexAI"])
    @pytest.mark.parametrize("model_name", ["gemini-2.5-flash", "gemini-2.5-flash-lite", "models/gemini-2.5-pro"])
    @pytest.mark.parametrize(
        ("effort", "budget"), [("none", 1024), ("low", 1024), ("medium", 8192), ("high", 24576), ("max", 24576)]
    )
    def test_gemini_25_gets_a_budget_for_a_chosen_effort(
        self, provider: str, model_name: str, effort: str, budget: int
    ) -> None:
        def sent(chosen: str | None, **config: object) -> dict:
            return _reasoning_effort_kwargs(
                chosen, {"isReasoning": True, **config}, provider=provider, model_name=model_name
            )

        assert sent(effort) == {"thinking_budget": budget}
        assert sent(None, configuration={"defaultReasoningEffort": effort}) == {"thinking_budget": budget}

    @pytest.mark.parametrize("provider", ["gemini", "vertexAI"])
    def test_gemini_25_keeps_its_own_budget_when_no_effort_was_chosen(self, provider: str) -> None:
        assert _reasoning_effort_kwargs(
            None, {"isReasoning": True}, provider=provider, model_name="gemini-2.5-flash"
        ) == {}

    @pytest.mark.parametrize(("effort", "budget", "output"), [("high", 24576, 28672), (None, None, 4096)])
    def test_gemini_25_on_vertex_has_room_for_the_answer_after_thinking(
        self, effort: str | None, budget: int | None, output: int
    ) -> None:
        config = {"isReasoning": True, "configuration": {"project": "p", "model": "gemini-2.5-pro"}}
        with (
            patch("langchain_google_genai.ChatGoogleGenerativeAI") as mock_cls,
            patch("app.utils.aimodels._vertex_credentials"),
        ):
            get_generator_model("vertexAI", config, "gemini-2.5-pro", effort)
        kwargs = mock_cls.call_args.kwargs
        assert kwargs.get("thinking_budget") == budget
        assert kwargs["max_tokens"] == output

    def test_gemini_3_keeps_thinking_level(self) -> None:
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs(
            "high", config, provider="gemini", model_name="gemini-3.1-pro-preview"
        )
        assert result == {"reasoning_effort": "high"}

    def test_max_mapped_to_high_for_vertex_ai(self):
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs("max", config, provider="vertexAI")
        assert result == {"reasoning_effort": "high"}

    def test_high_passes_through_unchanged_for_openai(self):
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs("high", config, provider="openAI")
        assert result == {
            "reasoning": {"effort": "high"},
            "use_responses_api": True,
        }

    def test_max_mapped_for_openai_compatible(self):
        """Third-party OpenAI-compatible endpoints don't expose /v1/responses,
        so they keep the legacy reasoning_effort kwarg."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs("max", config, provider="openAICompatible")
        assert result == {"reasoning_effort": "xhigh"}

    def test_openai_compatible_pointed_at_openai_uses_responses_api(self):
        """OpenAI's own API is reachable through the generic OpenAI-compatible
        provider, and hits the same Chat Completions tools restriction, so the
        routing decision must be endpoint-aware and not provider-only."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs(
            "max", config, provider="openAICompatible",
            base_url="https://api.openai.com/v1",
        )
        assert result == {
            "reasoning": {"effort": "xhigh"},
            "use_responses_api": True,
        }

    def test_openai_compatible_self_hosted_keeps_legacy_kwarg(self):
        """An endpoint that merely speaks the OpenAI protocol has no
        /v1/responses, so it must not be switched over."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs(
            "max", config, provider="openAICompatible",
            base_url="https://vllm.internal.corp/v1",
        )
        assert result == {"reasoning_effort": "xhigh"}

    @pytest.mark.parametrize("base_url", [
        "https://us.api.openai.com/v1",
        "https://eu.api.openai.com/v1",
        "https://US.API.OPENAI.COM/v1/",
    ])
    @pytest.mark.parametrize("provider", ["openAI", "openAICompatible"])
    def test_openai_regional_host_uses_responses_api(self, provider, base_url) -> None:
        """Data-residency projects are served from regional subdomains of
        api.openai.com, which reject reasoning_effort with tools on Chat
        Completions exactly like the main host."""
        for model in ("gpt-5.6-luna", "o4-mini"):
            result = _reasoning_effort_kwargs(
                "high", {"isReasoning": True}, provider=provider,
                base_url=base_url, model_name=model,
            )
            assert result == {"reasoning": {"effort": "high"}, "use_responses_api": True}, model

    def test_openai_regional_host_keeps_responses_api_with_reasoning_off(self) -> None:
        result = _reasoning_effort_kwargs(
            None, {"isReasoning": False}, provider="openAI",
            base_url="https://us.api.openai.com/v1", model_name="gpt-6-luna",
            api_mode=LLMApiMode.RESPONSES.value,
        )
        assert result == {"use_responses_api": True}

    def test_host_match_is_exact_not_substring(self):
        """A lookalike host must not be mistaken for OpenAI's official API."""
        config = {"isReasoning": True}
        for spoof in (
            "https://api.openai.com.evil.example/v1",
            "https://not-api.openai.com/v1",
            "https://api.openai.company/v1",
            "https://us.api.openai.com.evil.example/v1",
            "https://evilapi.openai.com/v1",
        ):
            result = _reasoning_effort_kwargs(
                "high", config, provider="openAICompatible", base_url=spoof,
            )
            assert result == {"reasoning_effort": "high"}, spoof

    def test_router_proxying_gpt6_uses_responses_api(self) -> None:
        """A router forwarding to OpenAI's gpt-6 hits the same Chat
        Completions refusal of reasoning plus tools as gpt-5.x."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs(
            "high", config, provider="openRouter",
            base_url="https://openrouter.ai/api/v1", model_name="openai/gpt-6.1-sol",
        )
        assert result == {"reasoning": {"effort": "high"}, "use_responses_api": True}

    def test_learned_responses_mode_applies_with_reasoning_unticked(self) -> None:
        """A model that refused tools on Chat Completions and worked on the
        Responses API keeps using it, even with Reasoning unticked. No
        reasoning setting is added: the model uses its own default."""
        result = _reasoning_effort_kwargs(
            None, {"isReasoning": False}, provider="azureOpenAI",
            model_name="gpt-6.1-sol", api_mode=LLMApiMode.RESPONSES.value,
        )
        assert result == {"use_responses_api": True}

    def test_learned_responses_mode_unticked_skips_qwen38(self) -> None:
        """Qwen 3.8+ behind an OpenAI-compatible host has no /v1/responses."""
        result = _reasoning_effort_kwargs(
            None, {"isReasoning": False}, provider="openAICompatible",
            base_url="https://vllm.internal.corp/v1", model_name="qwen/qwen3.8-27b",
            api_mode=LLMApiMode.RESPONSES.value,
        )
        assert result == {}

    def test_learned_responses_mode_unticked_skips_openai_custom_endpoint(self) -> None:
        """The native OpenAI provider pointed at another server has no
        /v1/responses either."""
        result = _reasoning_effort_kwargs(
            None, {"isReasoning": False}, provider="openAI",
            base_url="https://llm-gateway.internal.corp/v1", model_name="gpt-6.1-sol",
            api_mode=LLMApiMode.RESPONSES.value,
        )
        assert result == {}

    def test_unticked_model_without_learned_mode_gets_nothing(self) -> None:
        result = _reasoning_effort_kwargs(
            None, {"isReasoning": False}, provider="azureOpenAI", model_name="gpt-6.1-sol",
        )
        assert result == {}

    def test_learned_responses_mode_ignored_for_non_openai_provider(self) -> None:
        """The learned fact is keyed by model, not provider: a non-OpenAI
        client has no Responses API switch to set."""
        result = _reasoning_effort_kwargs(
            None, {"isReasoning": False}, provider="anthropic",
            model_name="gpt-6.1-sol", api_mode=LLMApiMode.RESPONSES.value,
        )
        assert result == {}

    def test_base_url_host_match_is_case_insensitive(self):
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs(
            "high", config, provider="openAICompatible",
            base_url="https://API.OpenAI.COM/v1",
        )
        assert result["use_responses_api"] is True

    def test_malformed_base_url_does_not_raise(self):
        config = {"isReasoning": True}
        for bad in ("", "not-a-url", "://missing-scheme"):
            result = _reasoning_effort_kwargs(
                "high", config, provider="openAICompatible", base_url=bad,
            )
            assert result == {"reasoning_effort": "high"}, bad

    def test_max_clamped_to_high_for_xai(self):
        """xAI's Grok models don't document an 'xhigh' tier, so 'max' is
        clamped to 'high' instead of reusing OpenAI's map (see _XAI_EFFORT_MAP)."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs("max", config, provider="xai")
        assert result == {"reasoning_effort": "high"}

    @pytest.mark.parametrize("effort,sent", [("low", "low"), ("medium", "medium"), ("high", "xhigh"), ("max", "xhigh")])
    def test_qwen38_on_a_self_hosted_server_gets_what_its_chat_template_takes(self, effort: str, sent: str) -> None:
        """The template of the open weights raises on anything but low, medium and xhigh."""
        for model_name in ("nvidia/Qwen3.8-Flash-Next-FP4", "qwen/qwen3.8-27b"):
            assert _reasoning_effort_kwargs(
                effort, {"isReasoning": True}, provider="openAICompatible",
                base_url="https://vllm.internal.corp/v1", model_name=model_name,
            ) == {"reasoning_effort": sent}

    def test_qwen38_on_a_host_that_only_ends_like_groqs_is_not_groq(self) -> None:
        assert _reasoning_effort_kwargs(
            "high", {"isReasoning": True}, provider="openAICompatible",
            base_url="https://llm.notgroq.com/v1", model_name="qwen/qwen3.8-27b",
        ) == {"reasoning_effort": "xhigh"}

    def test_qwen38_clamps_max_to_high_on_other_hosts(self) -> None:
        """Groq documents none/default/low/medium/high for it, and a newer Qwen's own values are not known."""
        for provider, base_url, model_name in (
            ("openAICompatible", "https://api.groq.com/openai/v1", "qwen/qwen3.8-27b"),
            ("groq", None, "qwen/qwen3.8-27b"),
            ("openRouter", "https://openrouter.ai/api/v1", "qwen/qwen3.8-27b"),
            ("litellmProxy", "http://localhost:4000", "qwen/qwen3.8-27b"),
            ("openAICompatible", "https://vllm.internal.corp/v1", "qwen/qwen3.9-27b"),
            ("openAICompatible", "https://vllm.internal.corp/v1", "qwen4-plus"),
        ):
            result = _reasoning_effort_kwargs(
                "max", {"isReasoning": True}, provider=provider, base_url=base_url, model_name=model_name,
            )
            assert result == {"reasoning_effort": "high"}, (provider, base_url, model_name)

    def test_older_qwen_on_openai_compatible_host_keeps_openai_xhigh(self):
        """Qwen 3.6 / Qwen 3-32B are not 3.8+; an OpenAI-compatible host
        still gets the OpenAI family map (xhigh)."""
        config = {"isReasoning": True}
        for model_name in ("qwen/qwen3.6-27b", "qwen3-32b", "qwen3-8b"):
            result = _reasoning_effort_kwargs(
                "max", config, provider="openAICompatible",
                base_url="https://vllm.internal.corp/v1",
                model_name=model_name,
            )
            assert result == {"reasoning_effort": "xhigh"}, model_name

    def test_older_qwen_on_any_openai_compatible_host_uses_provider_map(self):
        """Older Qwen on any OpenAI-compatible host (including Groq) falls
        through to the provider's own effort map — error classification now
        surfaces any provider rejection clearly."""
        config = {"isReasoning": True}
        for base_url in (
            "https://api.groq.com/openai/v1",
            "https://openrouter.ai/api/v1",
            "https://vllm.internal.corp/v1",
        ):
            result = _reasoning_effort_kwargs(
                "max", config, provider="openAICompatible",
                base_url=base_url,
                model_name="qwen/qwen3.6-27b",
            )
            assert result == {"reasoning_effort": "xhigh"}, base_url

    def test_qwen38_ignores_learned_responses_api_mode(self):
        """Qwen 3.8+ has no /v1/responses — a stale RESPONSES fact must not
        flip the constructor onto use_responses_api."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs(
            "high", config, provider="openAICompatible",
            base_url="https://vllm.internal.corp/v1",
            model_name="qwen/qwen3.8-27b",
            api_mode=LLMApiMode.RESPONSES.value,
        )
        assert result == {"reasoning_effort": "xhigh"}
        assert "use_responses_api" not in result

    def test_azure_ai_openai_subpath_uses_responses_api(self):
        """Azure AI's OpenAI sub-path is called with provider=OPENAI.value
        (see get_generator_model), so it must also route through Responses."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs("high", config, provider="openAI")
        assert result["use_responses_api"] is True

    def test_reasoning_effort_key_absent_for_responses_api_providers(self):
        """The legacy reasoning_effort kwarg must not be sent alongside the
        Responses API kwargs, since ChatOpenAI would reject duplicate/
        conflicting reasoning configuration."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs("medium", config, provider="azureOpenAI")
        assert "reasoning_effort" not in result

    def test_responses_api_reasoning_dict_never_requests_a_summary(self):
        """`reasoning.summary` requires the caller's OpenAI organization to
        be Verified (400s otherwise: "Your organization must be verified to
        generate reasoning summaries...") and some Azure OpenAI / gateway
        (Requesty et al.) Responses API implementations reject the field
        outright even when verified ("Unknown parameter: 'reasoning_summary'."),
        so it must never be requested by default for any Responses-API-routed
        provider."""
        config = {"isReasoning": True}
        for provider, base_url, model_name in (
            ("openAI", None, None),
            ("azureOpenAI", None, None),
            ("openAICompatible", "https://router.requesty.ai/v1", "azure/gpt-5.6-luna@swedencentral"),
        ):
            result = _reasoning_effort_kwargs(
                "high", config, provider=provider, base_url=base_url, model_name=model_name,
            )
            assert result == {
                "reasoning": {"effort": "high"},
                "use_responses_api": True,
            }, (provider, base_url, model_name)

    # -- LM Studio: only low/medium/high are valid, unlike OpenAI itself -----

    def test_lm_studio_high_passes_through_unchanged(self):
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs("high", config, provider="lmStudio")
        assert result == {"reasoning_effort": "high"}

    def test_lm_studio_none_clamped_to_low(self):
        """'none' is floored to 'low' up front (LM Studio's reasoning_effort
        has no 'none' tier anyway; lowest is 'low')."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs("none", config, provider="lmStudio")
        assert result == {"reasoning_effort": "low"}

    def test_lm_studio_max_clamped_to_high(self):
        """LM Studio's reasoning_effort has no 'xhigh'/'max' tier; highest is 'high'."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs("max", config, provider="lmStudio")
        assert result == {"reasoning_effort": "high"}

    # -- Ollama: uses `reasoning` (bool | str), not `reasoning_effort` -------

    def test_ollama_returns_reasoning_key_not_reasoning_effort(self):
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs("high", config, provider="ollama")
        assert result == {"reasoning": "high"}
        assert "reasoning_effort" not in result

    def test_ollama_none_floored_to_low_thinking_stays_on(self):
        """'none' is floored to 'low' up front, so an explicit 'none' choice
        no longer disables Ollama's thinking via `reasoning=False` — it now
        enables it at the lowest tier, same as every other provider."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs("none", config, provider="ollama")
        assert result == {"reasoning": "low"}

    def test_ollama_max_clamped_to_high(self):
        """Ollama's `think` level has no 'max' tier yet; highest is 'high'."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs("max", config, provider="ollama")
        assert result == {"reasoning": "high"}

    def test_ollama_low_and_medium_pass_through_unchanged(self):
        config = {"isReasoning": True}
        assert _reasoning_effort_kwargs("low", config, provider="ollama") == {
            "reasoning": "low"
        }
        assert _reasoning_effort_kwargs("medium", config, provider="ollama") == {
            "reasoning": "medium"
        }

    def test_ollama_returns_empty_when_not_reasoning_capable(self):
        config = {"isReasoning": False}
        assert _reasoning_effort_kwargs("high", config, provider="ollama") == {}

    def test_ollama_defaults_to_high_when_effort_is_none_and_reasoning_capable(self):
        config = {"isReasoning": True}
        assert _reasoning_effort_kwargs(None, config, provider="ollama") == {
            "reasoning": "high"
        }

    # -- gpt-5.x model-name detection (routers/proxies fronting real OpenAI) -

    def test_openai_compatible_gpt5_model_name_uses_responses_api(self):
        """A router/proxy (Requesty, OpenRouter, LiteLLM proxy, ...) that
        transparently forwards to an actual OpenAI gpt-5.x model hits the
        same Chat Completions restriction as the direct provider, even
        though its base_url is the router's own host, not api.openai.com."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs(
            "high", config, provider="openAICompatible",
            base_url="https://router.requesty.ai/v1",
            model_name="gpt-5.6-luna",
        )
        assert result == {
            "reasoning": {"effort": "high"},
            "use_responses_api": True,
        }

    def test_litellm_proxy_gpt5_model_name_uses_responses_api(self):
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs(
            "medium", config, provider="litellmProxy",
            base_url="https://my-litellm-proxy.internal/v1",
            model_name="gpt-5-mini",
        )
        assert result["use_responses_api"] is True

    def test_openrouter_gpt5_model_name_uses_responses_api(self):
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs(
            "high", config, provider="openRouter", model_name="openai/gpt-5.4",
        )
        assert result["use_responses_api"] is True

    def test_gpt5_model_name_match_requires_openai_family_provider(self):
        """A non-OpenAI-protocol provider must never be switched to
        ChatOpenAI's Responses API kwargs, even if its model happens to be
        named like OpenAI's gpt-5.x — those constructors (ChatFireworks,
        ChatXAI, ...) don't accept `use_responses_api`."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs(
            "high", config, provider="fireworks", model_name="gpt-5-lookalike",
        )
        assert result == {"reasoning_effort": "high"}

    def test_non_gpt5_model_name_keeps_legacy_kwarg_on_proxy(self):
        """A proxy serving a non-OpenAI model (even one with 'gpt-5' as a
        substring elsewhere in an unrelated position) keeps the legacy
        kwarg — only the documented gpt-5.x naming pattern matches."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs(
            "high", config, provider="openAICompatible",
            base_url="https://router.requesty.ai/v1",
            model_name="some-other-model-50",
        )
        assert result == {"reasoning_effort": "high"}

    def test_gpt5_model_name_variants_all_match(self):
        config = {"isReasoning": True}
        for name in ("gpt-5", "gpt-5.1", "gpt-5.6-luna", "gpt-5-mini", "openai/gpt-5.4"):
            result = _reasoning_effort_kwargs(
                "high", config, provider="openAICompatible",
                base_url="https://router.requesty.ai/v1", model_name=name,
            )
            assert result["use_responses_api"] is True, name

    # -- reasoning "none" is floored to "low" and then routes like any real
    #    "low" effort choice (including through the Responses API when the
    #    provider/model needs it for reasoning + bound tools) -------------

    def test_reasoning_none_floored_then_routes_through_responses_api_for_direct_openai(self):
        """Once floored to 'low', a direct-OpenAI reasoning-capable model
        needs the Responses API for genuine reasoning + bound tools, same as
        any other non-'none' effort — 'none' no longer gets a free pass onto
        Chat Completions."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs("none", config, provider="openAI")
        assert result == {
            "reasoning": {"effort": "low"},
            "use_responses_api": True,
        }

    def test_reasoning_none_floored_then_routes_through_responses_api_for_gpt5_via_proxy(self):
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs(
            "none", config, provider="openAICompatible",
            base_url="https://router.requesty.ai/v1",
            model_name="gpt-5.6-luna",
        )
        assert result == {
            "reasoning": {"effort": "low"},
            "use_responses_api": True,
        }

    def test_reasoning_none_floored_then_routes_through_responses_api_for_azure_openai(self):
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs("none", config, provider="azureOpenAI")
        assert result == {
            "reasoning": {"effort": "low"},
            "use_responses_api": True,
        }

    def test_allow_disabled_reasoning_keeps_none_on_chat_completions(self) -> None:
        config = {"isReasoning": True, "allowDisabledReasoning": True}
        result = _reasoning_effort_kwargs(
            "none", config, provider="azureOpenAI", model_name="gpt-5.4-mini",
        )
        assert result == {"reasoning_effort": "none"}


# ---------------------------------------------------------------------------
# get_default_embedding_model
# ---------------------------------------------------------------------------
class TestGetDefaultEmbeddingModel:
    """Tests for get_default_embedding_model()."""

    @patch("app.utils.embedding_server_client.EmbeddingServerEmbeddings")
    def test_creates_embedding_server_client(self, mock_cls):
        """Default embeddings route through the local embedding server."""
        mock_cls.return_value = MagicMock()
        result = get_default_embedding_model()
        mock_cls.assert_called_once_with(
            model=DEFAULT_EMBEDDING_MODEL,
            trust_remote_code=False,
        )
        assert result is mock_cls.return_value


# ---------------------------------------------------------------------------
# get_embedding_model - provider branches
# ---------------------------------------------------------------------------

def _beneath_limiter(client):  # noqa: ANN202
    """The client a remote embedding model was built from: every remote client sits under the rate-limit wrapper."""
    from app.services.llm_gateway.embed_rate import unwrap_embeddings

    return unwrap_embeddings(client)


class TestGetEmbeddingModel:
    """Tests for get_embedding_model(provider, config) covering all provider branches."""

    def _base_config(self, model="test-model"):
        return {
            "configuration": {
                "model": model,
                "apiKey": "test-key",
                "endpoint": "https://test.endpoint.com",
                "organizationId": "test-org",
                "region": "us-east-1",
            },
            "isDefault": True,
        }

    @patch("langchain_openai.embeddings.OpenAIEmbeddings")
    def test_azure_ai(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_embedding_model(EmbeddingProvider.AZURE_AI.value, config)
        mock_cls.assert_called_once()
        assert _beneath_limiter(result) is mock_cls.return_value

    @patch("langchain_openai.embeddings.AzureOpenAIEmbeddings")
    def test_azure_openai(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_embedding_model(EmbeddingProvider.AZURE_OPENAI.value, config)
        mock_cls.assert_called_once()
        assert _beneath_limiter(result) is mock_cls.return_value

    @patch("langchain_cohere.CohereEmbeddings")
    def test_cohere(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_embedding_model(EmbeddingProvider.COHERE.value, config)
        mock_cls.assert_called_once()
        assert _beneath_limiter(result) is mock_cls.return_value

    @patch("app.utils.aimodels.get_embedding_server_embeddings")
    def test_default(self, mock_fn):
        # Builds the raw server client directly rather than reusing
        # get_default_embedding_model(): get_embedding_model decorates the
        # result once, so going through it here would decorate twice.
        mock_fn.return_value = MagicMock()
        config = self._base_config()
        result = get_embedding_model(EmbeddingProvider.DEFAULT.value, config)
        mock_fn.assert_called_once()
        assert _beneath_limiter(result) is mock_fn.return_value

    @patch("langchain_fireworks.FireworksEmbeddings")
    def test_fireworks(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_embedding_model(EmbeddingProvider.FIREWORKS.value, config)
        mock_cls.assert_called_once()
        assert _beneath_limiter(result) is mock_cls.return_value

    @patch("langchain_google_genai.GoogleGenerativeAIEmbeddings")
    def test_gemini(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config("text-embedding-004")
        result = get_embedding_model(EmbeddingProvider.GEMINI.value, config)
        mock_cls.assert_called_once()
        # Model name should be prefixed with "models/"
        call_kwargs = mock_cls.call_args
        assert call_kwargs.kwargs["model"] == "models/text-embedding-004"
        assert _beneath_limiter(result) is mock_cls.return_value

    @patch("langchain_google_genai.GoogleGenerativeAIEmbeddings")
    def test_gemini_already_prefixed(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config("models/text-embedding-004")
        result = get_embedding_model(EmbeddingProvider.GEMINI.value, config)
        call_kwargs = mock_cls.call_args
        # Should NOT double-prefix
        assert call_kwargs.kwargs["model"] == "models/text-embedding-004"

    @patch("app.utils.aimodels.get_embedding_server_embeddings")
    def test_hugging_face(self, mock_fn):
        mock_fn.return_value = MagicMock()
        config = self._base_config()
        result = get_embedding_model(EmbeddingProvider.HUGGING_FACE.value, config)
        mock_fn.assert_called_once_with("test-model", trust_remote_code=False)
        assert _beneath_limiter(result) is mock_fn.return_value

    @patch("app.utils.custom_embeddings._build_jina_embeddings")
    def test_jina_ai(self, mock_build):
        # The class built is the one that admits and counts its requests; the model name and key reach its constructor.
        mock_cls = mock_build.return_value
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_embedding_model(EmbeddingProvider.JINA_AI.value, config)
        mock_cls.assert_called_once_with(model_name="test-model", jina_api_key="test-key")
        assert _beneath_limiter(result) is mock_cls.return_value

    @patch("langchain_mistralai.MistralAIEmbeddings")
    def test_mistral(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_embedding_model(EmbeddingProvider.MISTRAL.value, config)
        mock_cls.assert_called_once()
        assert _beneath_limiter(result) is mock_cls.return_value

    @patch("langchain_ollama.OllamaEmbeddings")
    def test_ollama(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_embedding_model(EmbeddingProvider.OLLAMA.value, config)
        mock_cls.assert_called_once()
        assert _beneath_limiter(result) is mock_cls.return_value

    @patch("langchain_ollama.OllamaEmbeddings")
    def test_ollama_passes_configured_dimensions(self, mock_cls) -> None:
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        config["configuration"]["dimensions"] = 512
        get_embedding_model(EmbeddingProvider.OLLAMA.value, config)
        assert mock_cls.call_args.kwargs["dimensions"] == 512

    @patch("langchain_ollama.OllamaEmbeddings")
    def test_ollama_omits_dimensions_when_unset(self, mock_cls) -> None:
        mock_cls.return_value = MagicMock()
        get_embedding_model(EmbeddingProvider.OLLAMA.value, self._base_config())
        assert "dimensions" not in mock_cls.call_args.kwargs

    @patch("langchain_openai.embeddings.OpenAIEmbeddings")
    def test_openai(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_embedding_model(EmbeddingProvider.OPENAI.value, config)
        mock_cls.assert_called_once()
        assert _beneath_limiter(result) is mock_cls.return_value

    @patch("langchain_openai.embeddings.OpenAIEmbeddings")
    def test_openai_bounds_attempt_and_disables_sdk_retries(self, mock_cls):
        """The SDK's own retries at a 600s default timeout would otherwise sit
        inside the caller's per-batch budget and expire it silently."""
        from app.config.constants.ai_models import (
            REMOTE_EMBEDDING_REQUEST_TIMEOUT_SECONDS,
        )

        mock_cls.return_value = MagicMock()
        get_embedding_model(EmbeddingProvider.OPENAI.value, self._base_config())

        kwargs = mock_cls.call_args.kwargs
        assert kwargs["max_retries"] == 0
        assert kwargs["timeout"] == REMOTE_EMBEDDING_REQUEST_TIMEOUT_SECONDS

    @patch("app.utils.aimodels._create_bedrock_client")
    def test_bedrock(self, mock_create_client):
        from langchain_aws import BedrockEmbeddings

        client = MagicMock()
        mock_create_client.return_value = client
        config = self._base_config()
        result = get_embedding_model(EmbeddingProvider.AWS_BEDROCK.value, config, "amazon.titan-embed-text-v2:0")
        inner = _beneath_limiter(result)
        assert isinstance(inner, BedrockEmbeddings)
        assert inner.client is client
        assert inner.model_id == "amazon.titan-embed-text-v2:0"

    @patch("app.utils.aimodels.get_embedding_server_embeddings")
    def test_sentence_transformers(self, mock_fn):
        mock_fn.return_value = MagicMock()
        config = self._base_config()
        result = get_embedding_model(EmbeddingProvider.SENTENCE_TRANSFOMERS.value, config)
        mock_fn.assert_called_once_with("test-model", trust_remote_code=False)
        assert _beneath_limiter(result) is mock_fn.return_value

    @patch("langchain_openai.embeddings.OpenAIEmbeddings")
    def test_openai_compatible(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_embedding_model(EmbeddingProvider.OPENAI_COMPATIBLE.value, config)
        mock_cls.assert_called_once()
        assert _beneath_limiter(result) is mock_cls.return_value

    @patch("langchain_openai.embeddings.OpenAIEmbeddings")
    def test_openai_compatible_router_proxying_gemini_disables_ctx_length_check(self, mock_cls):
        """Regression: a router/gateway (e.g. Requesty) configured as an
        OpenAI-compatible entry that forwards to a Gemini embedding model
        must still disable `check_embedding_ctx_length` even though its
        base_url is the router's own host, not Google's -- otherwise
        langchain tiktoken-tokenizes the input into `list[list[int]]`,
        which such routers reject with "input: unsupported: only string,
        array of strings and array of objects are supported"."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("vertex/google/gemini-embedding-2-preview")
        config["configuration"]["endpoint"] = "https://router.eu.requesty.ai/v1"
        get_embedding_model(EmbeddingProvider.OPENAI_COMPATIBLE.value, config)
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["check_embedding_ctx_length"] is False

    @patch("langchain_openai.embeddings.OpenAIEmbeddings")
    def test_openai_compatible_generic_model_on_router_still_disables_ctx_length_check(
        self, mock_cls
    ):
        """The model name does not rescue a router host. tiktoken-encoded
        `input` is accepted only by OpenAI's own API (see
        `is_openai_api_url`); Requesty rejects it with a 400 no
        matter which upstream model it forwards to."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("openai/text-embedding-3-large")
        config["configuration"]["endpoint"] = "https://router.eu.requesty.ai/v1"
        get_embedding_model(EmbeddingProvider.OPENAI_COMPATIBLE.value, config)
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["check_embedding_ctx_length"] is False

    @patch("langchain_openai.embeddings.OpenAIEmbeddings")
    def test_openai_compatible_direct_openai_endpoint_keeps_ctx_length_check(self, mock_cls):
        """api.openai.com is the one host that does accept token arrays."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("text-embedding-3-large")
        config["configuration"]["endpoint"] = "https://api.openai.com/v1"
        get_embedding_model(EmbeddingProvider.OPENAI_COMPATIBLE.value, config)
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["check_embedding_ctx_length"] is True

    @patch("langchain_openai.embeddings.OpenAIEmbeddings")
    def test_openai_regional_endpoint_keeps_ctx_length_check(self, mock_cls) -> None:
        """A regional OpenAI host is OpenAI's own API and accepts token arrays."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("text-embedding-3-large")
        config["configuration"]["endpoint"] = "https://eu.api.openai.com/v1"
        get_embedding_model(EmbeddingProvider.OPENAI_COMPATIBLE.value, config)
        assert mock_cls.call_args.kwargs["check_embedding_ctx_length"] is True

    @patch("app.utils.custom_embeddings.TogetherEmbeddings")
    def test_together(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_embedding_model(EmbeddingProvider.TOGETHER.value, config)
        mock_cls.assert_called_once()
        assert _beneath_limiter(result) is mock_cls.return_value

    @patch("app.utils.custom_embeddings.VoyageEmbeddings")
    def test_voyage(self, mock_cls):
        from app.config.constants.ai_models import (
            REMOTE_EMBEDDING_REQUEST_TIMEOUT_SECONDS,
        )
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_embedding_model(EmbeddingProvider.VOYAGE.value, config)
        mock_cls.assert_called_once()
        assert _beneath_limiter(result) is mock_cls.return_value
        # Its requests run in a thread that a cancel waits for: only the transport timeout bounds a stalled one.
        assert mock_cls.call_args.kwargs["request_timeout"] == REMOTE_EMBEDDING_REQUEST_TIMEOUT_SECONDS
        assert "max_retries" not in mock_cls.call_args.kwargs  # no sdk_retries: the client keeps its own retries

    def test_unknown_provider_raises(self):
        config = self._base_config()
        with pytest.raises(ModelSettingsError, match="support this embedding provider"):
            get_embedding_model("nonexistent_provider", config)

    def test_model_name_override(self):
        """Providing a model_name argument should use that instead of config's model."""
        config = self._base_config("config-model, other-model")
        config["isDefault"] = False
        with patch("langchain_openai.embeddings.OpenAIEmbeddings") as mock_cls:
            mock_cls.return_value = MagicMock()
            result = get_embedding_model(
                EmbeddingProvider.OPENAI.value, config, model_name="other-model"
            )
            call_kwargs = mock_cls.call_args
            assert call_kwargs.kwargs["model"] == "other-model"

    def test_model_name_not_in_list_raises(self):
        config = self._base_config("model-a, model-b")
        config["isDefault"] = False
        with pytest.raises(ValueError, match="not found"):
            get_embedding_model(EmbeddingProvider.OPENAI.value, config, model_name="model-c")


# Regression: GoogleGenerativeAIEmbeddings.embed_documents must return one
# vector per input text (not a single aggregated vector for the whole batch).
# https://github.com/langchain-ai/langchain/issues/37728 — `embed_documents`
# returned len(texts) == 1 regardless of batch size because the SDK's content
# transformer merged a bare `list[str]` into a single multi-part `Content`.
# Fixed in `google-genai>=1.72.0` / `t_contents_for_embed` (each string becomes
# its own `Content`) and shipped in `langchain-google-genai==4.3.2` (pinned in
# pyproject.toml). This test exercises the real embedding class (not the
# factory) with a stubbed `embed_content` call so a dependency downgrade or
# SDK regression is caught.
class TestGeminiEmbedDocumentsBatchCountRegression:
    """Guards against the Gemini SDK collapsing N texts into 1 embedding."""

    def test_embed_documents_returns_one_vector_per_text(self) -> None:
        from langchain_google_genai import GoogleGenerativeAIEmbeddings

        texts = ["hello world", "foo bar", "lorem ipsum"]

        embeddings = GoogleGenerativeAIEmbeddings(
            model="models/gemini-embedding-001",
            google_api_key="fake-api-key",
        )

        fake_embeddings = [MagicMock(values=[float(i)] * 8) for i in range(len(texts))]
        fake_result = MagicMock(embeddings=fake_embeddings)
        embeddings.client = MagicMock()
        embeddings.client.models.embed_content.return_value = fake_result

        result = embeddings.embed_documents(texts)

        assert len(result) == len(texts), (
            f"Expected {len(texts)} embeddings (one per text), got {len(result)}. "
            "This indicates the Gemini batch-embedding bug has regressed — "
            "check google-genai / langchain-google-genai pinned versions."
        )
        # `langchain-google-genai` 4.3.2 sends one Content per text (each as its
        # own `{"parts": [{"text": ...}]}` dict) rather than a bare list of
        # strings — the shape that used to get merged into a single multi-part
        # Content. Extract the text back out regardless of the exact dict/str
        # shape, since that's an internal-library detail this test shouldn't pin.
        call_kwargs = embeddings.client.models.embed_content.call_args.kwargs
        contents = call_kwargs["contents"]
        assert len(contents) == len(texts)

        def _content_text(content: object) -> str:
            if isinstance(content, str):
                return content
            if isinstance(content, dict):
                return content["parts"][0]["text"]
            raise AssertionError(f"Unexpected content shape: {content!r}")

        assert [_content_text(c) for c in contents] == texts


# ---------------------------------------------------------------------------
# get_generator_model - provider branches
# ---------------------------------------------------------------------------
class TestGetGeneratorModel:
    """Tests for get_generator_model(provider, config) covering all provider branches."""

    def _base_config(self, model="test-model"):
        return {
            "configuration": {
                "model": model,
                "apiKey": "test-key",
                "endpoint": "https://test.endpoint.com",
                "organizationId": "test-org",
                "region": "us-east-1",
                "deploymentName": "test-deployment",
                "provider": None,
            },
            "isDefault": True,
        }

    @patch("langchain_anthropic.ChatAnthropic")
    def test_anthropic(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_generator_model(LLMProvider.ANTHROPIC.value, config)
        mock_cls.assert_called_once()
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["model"] == "test-model"
        assert call_kwargs["temperature"] == 0.2
        assert call_kwargs["max_tokens"] == MAX_OUTPUT_TOKENS
        assert result is mock_cls.return_value

    @patch("langchain_anthropic.ChatAnthropic")
    def test_anthropic_claude_4_5(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config("claude-4.5-sonnet")
        result = get_generator_model(LLMProvider.ANTHROPIC.value, config)
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["max_tokens"] == MAX_OUTPUT_TOKENS_CLAUDE_4_5

    @patch("app.utils.aimodels._create_bedrock_client")
    @patch("langchain_aws.ChatBedrockConverse")
    def test_bedrock(self, mock_cls, mock_create_client):
        mock_cls.return_value = MagicMock()
        mock_create_client.return_value = MagicMock()
        config = self._base_config("anthropic.claude-3-sonnet")
        result = get_generator_model(LLMProvider.AWS_BEDROCK.value, config)
        mock_cls.assert_called_once()
        assert result is mock_cls.return_value

    @patch("app.utils.aimodels._create_bedrock_client")
    @patch("langchain_aws.ChatBedrockConverse")
    def test_bedrock_auto_detects_mistral(self, mock_cls, mock_create_client):
        mock_cls.return_value = MagicMock()
        mock_create_client.return_value = MagicMock()
        config = self._base_config("mistral-large-2")
        config["configuration"]["provider"] = None
        result = get_generator_model(LLMProvider.AWS_BEDROCK.value, config)
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["provider"] == LLMProvider.MISTRAL.value

    @patch("langchain_anthropic.ChatAnthropic")
    def test_azure_ai_claude(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config("claude-3.5-sonnet")
        result = get_generator_model(LLMProvider.AZURE_AI.value, config)
        mock_cls.assert_called_once()
        assert result is mock_cls.return_value

    @patch("langchain_openai.ChatOpenAI")
    def test_azure_ai_non_claude(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config("gpt-4o")
        result = get_generator_model(LLMProvider.AZURE_AI.value, config)
        mock_cls.assert_called_once()
        assert result is mock_cls.return_value

    @patch("langchain_openai.ChatOpenAI")
    def test_azure_ai_reasoning_model(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config("gpt-5")
        result = get_generator_model(LLMProvider.AZURE_AI.value, config)
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["temperature"] == 1

    @patch("langchain_openai.ChatOpenAI")
    def test_azure_ai_is_reasoning_flag_alone_does_not_force_temperature(self, mock_cls):
        """Azure AI Foundry also hosts non-OpenAI reasoning models (Llama,
        Mistral, DeepSeek, ...) under `isReasoning=True` — only an actual
        `_is_openai_gpt5_model`-matching name should force temperature=1,
        not the flag alone, since this provider is not guaranteed to be
        talking to OpenAI's own API (see `_default_temperature`)."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("deepseek-v3")
        config["isReasoning"] = True
        config["configuration"]["temperature"] = 0.3
        get_generator_model(LLMProvider.AZURE_AI.value, config)
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["temperature"] == 0.3

    @patch("langchain_openai.AzureChatOpenAI")
    def test_azure_openai(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_generator_model(LLMProvider.AZURE_OPENAI.value, config)
        mock_cls.assert_called_once()
        assert result is mock_cls.return_value

    @patch("langchain_cohere.ChatCohere")
    def test_cohere(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_generator_model(LLMProvider.COHERE.value, config)
        mock_cls.assert_called_once()
        assert result is mock_cls.return_value

    @patch("langchain_fireworks.ChatFireworks")
    def test_fireworks(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_generator_model(LLMProvider.FIREWORKS.value, config)
        mock_cls.assert_called_once()
        assert result is mock_cls.return_value

    @patch("langchain_google_genai.ChatGoogleGenerativeAI")
    def test_gemini(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_generator_model(LLMProvider.GEMINI.value, config)
        mock_cls.assert_called_once()
        assert result is mock_cls.return_value

    @patch("langchain_groq.ChatGroq")
    def test_groq(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_generator_model(LLMProvider.GROQ.value, config)
        mock_cls.assert_called_once()
        assert result is mock_cls.return_value

    @patch("langchain_mistralai.ChatMistralAI")
    def test_mistral(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_generator_model(LLMProvider.MISTRAL.value, config)
        mock_cls.assert_called_once()
        assert result is mock_cls.return_value

    @patch("langchain_ollama.ChatOllama")
    def test_ollama(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_generator_model(LLMProvider.OLLAMA.value, config)
        mock_cls.assert_called_once()
        call_kwargs = mock_cls.call_args.kwargs
        # Non-reasoning models keep thinking disabled so <think> tags never
        # leak into the main response content.
        assert call_kwargs["reasoning"] is False
        assert result is mock_cls.return_value

    @patch("langchain_ollama.ChatOllama")
    def test_ollama_reasoning_effort_passed_as_think_level(self, mock_cls):
        """Reasoning-capable Ollama models forward the platform reasoning
        effort as ChatOllama's `reasoning` kwarg (Ollama's native `think`
        field), not the OpenAI-style `reasoning_effort` kwarg."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("gpt-oss:20b")
        config["isReasoning"] = True
        get_generator_model(LLMProvider.OLLAMA.value, config, reasoning_effort="medium")
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["reasoning"] == "medium"
        assert "reasoning_effort" not in call_kwargs

    @patch("langchain_ollama.ChatOllama")
    def test_ollama_reasoning_effort_none_is_floored_to_low(self, mock_cls):
        """An explicit 'none' choice no longer disables Ollama's thinking —
        it's floored to 'low' before reaching the provider map."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("gpt-oss:20b")
        config["isReasoning"] = True
        get_generator_model(LLMProvider.OLLAMA.value, config, reasoning_effort="none")
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["reasoning"] == "low"

    @patch("langchain_ollama.ChatOllama")
    def test_ollama_reasoning_effort_max_clamped_to_high(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config("gpt-oss:20b")
        config["isReasoning"] = True
        get_generator_model(LLMProvider.OLLAMA.value, config, reasoning_effort="max")
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["reasoning"] == "high"

    @patch("langchain_ollama.ChatOllama")
    def test_ollama_reasoning_effort_defaults_to_high_mode(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config("gpt-oss:20b")
        config["isReasoning"] = True
        get_generator_model(LLMProvider.OLLAMA.value, config, reasoning_effort=None)
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["reasoning"] == "high"

    @patch("langchain_openai.ChatOpenAI")
    def test_openai(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_generator_model(LLMProvider.OPENAI.value, config)
        mock_cls.assert_called_once()
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["stream_usage"] is True
        assert result is mock_cls.return_value

    @patch("langchain_openai.ChatOpenAI")
    def test_openai_reasoning_model(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config("gpt-5")
        result = get_generator_model(LLMProvider.OPENAI.value, config)
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["temperature"] == 1

    @patch("langchain_openai.ChatOpenAI")
    def test_openai_is_reasoning_flag(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config("o1")
        config["isReasoning"] = True
        result = get_generator_model(LLMProvider.OPENAI.value, config)
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["temperature"] == 1

    @patch("langchain_xai.ChatXAI")
    def test_xai(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_generator_model(LLMProvider.XAI.value, config)
        mock_cls.assert_called_once()
        assert result is mock_cls.return_value

    @patch("app.utils.custom_chat_model.ChatTogether")
    def test_together(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_generator_model(LLMProvider.TOGETHER.value, config)
        mock_cls.assert_called_once()
        assert result is mock_cls.return_value

    @patch("langchain_openai.ChatOpenAI")
    def test_openai_compatible(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        result = get_generator_model(LLMProvider.OPENAI_COMPATIBLE.value, config)
        mock_cls.assert_called_once()
        assert result is mock_cls.return_value

    @patch("langchain_openai.ChatOpenAI")
    def test_minimax(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config("MiniMax-M3")
        result = get_generator_model(LLMProvider.MINIMAX.value, config)
        mock_cls.assert_called_once()
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["model"] == "MiniMax-M3"
        assert call_kwargs["base_url"] == "https://api.minimax.io/v1"
        assert call_kwargs["stream_usage"] is True
        assert result is mock_cls.return_value

    @patch("langchain_openai.ChatOpenAI")
    def test_minimax_temperature_clamping(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config("MiniMax-M3")
        config["configuration"]["temperature"] = 0.0
        result = get_generator_model(LLMProvider.MINIMAX.value, config)
        call_kwargs = mock_cls.call_args.kwargs
        # MiniMax requires temperature > 0, so 0.0 should be clamped to 0.01
        assert call_kwargs["temperature"] == 0.01

    @patch("langchain_openai.ChatOpenAI")
    def test_minimax_temperature_upper_bound(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config("MiniMax-M3")
        config["configuration"]["temperature"] = 2.0
        result = get_generator_model(LLMProvider.MINIMAX.value, config)
        call_kwargs = mock_cls.call_args.kwargs
        # MiniMax requires temperature <= 1.0
        assert call_kwargs["temperature"] == 1.0

    def test_unknown_provider_raises(self):
        config = self._base_config()
        with pytest.raises(ValueError, match="Unsupported provider type"):
            get_generator_model("nonexistent_provider", config)

    def test_model_name_override(self):
        config = self._base_config("model-a, model-b")
        config["isDefault"] = False
        with patch("langchain_openai.ChatOpenAI") as mock_cls:
            mock_cls.return_value = MagicMock()
            result = get_generator_model(
                LLMProvider.OPENAI.value, config, model_name="model-b"
            )
            call_kwargs = mock_cls.call_args.kwargs
            assert call_kwargs["model"] == "model-b"

    def test_model_name_not_in_list_raises(self):
        config = self._base_config("model-a, model-b")
        config["isDefault"] = False
        with pytest.raises(ValueError, match="not found"):
            get_generator_model(LLMProvider.OPENAI.value, config, model_name="model-c")

    # -- reasoning_effort plumbing -----------------------------------------

    @patch("langchain_openai.ChatOpenAI")
    def test_openai_reasoning_effort_passed_when_reasoning_capable(self, mock_cls):
        """Direct OpenAI routes through the Responses API (`reasoning` +
        `use_responses_api=True`) rather than the legacy `reasoning_effort`
        kwarg, since gpt-5.x rejects reasoning_effort + tools on Chat
        Completions."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("gpt-5")
        config["configuration"].pop("endpoint", None)
        config["isReasoning"] = True
        get_generator_model(LLMProvider.OPENAI.value, config, reasoning_effort="high")
        call_kwargs = mock_cls.call_args.kwargs
        assert "reasoning_effort" not in call_kwargs
        assert call_kwargs["reasoning"] == {"effort": "high"}
        assert call_kwargs["use_responses_api"] is True

    @patch("langchain_openai.ChatOpenAI")
    def test_openai_reasoning_effort_omitted_when_not_reasoning_capable(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        config["isReasoning"] = False
        get_generator_model(LLMProvider.OPENAI.value, config, reasoning_effort="high")
        call_kwargs = mock_cls.call_args.kwargs
        assert "reasoning_effort" not in call_kwargs
        assert "reasoning" not in call_kwargs
        assert "use_responses_api" not in call_kwargs

    @patch("langchain_openai.ChatOpenAI")
    def test_openai_reasoning_effort_defaults_to_high_when_none(self, mock_cls):
        """Absent reasoning_effort on a reasoning-capable model now defaults to
        'high' (via the Responses API for direct OpenAI) instead of silently
        deferring to the provider's own default."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("gpt-5")
        config["configuration"].pop("endpoint", None)
        config["isReasoning"] = True
        get_generator_model(LLMProvider.OPENAI.value, config, reasoning_effort=None)
        call_kwargs = mock_cls.call_args.kwargs
        assert "reasoning_effort" not in call_kwargs
        assert call_kwargs["reasoning"] == {"effort": "high"}
        assert call_kwargs["use_responses_api"] is True

    @patch("langchain_openai.AzureChatOpenAI")
    def test_azure_openai_reasoning_effort_uses_responses_api(self, mock_cls):
        """Azure OpenAI has the same Chat Completions restriction as direct
        OpenAI, so it must also route through the Responses API."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("gpt-5")
        config["isReasoning"] = True
        get_generator_model(LLMProvider.AZURE_OPENAI.value, config, reasoning_effort="max")
        call_kwargs = mock_cls.call_args.kwargs
        assert "reasoning_effort" not in call_kwargs
        assert call_kwargs["reasoning"] == {"effort": "xhigh"}
        assert call_kwargs["use_responses_api"] is True

    @patch("langchain_openai.ChatOpenAI")
    def test_azure_ai_openai_subpath_reasoning_effort_uses_responses_api(self, mock_cls):
        """Azure AI's non-Claude sub-path constructs a ChatOpenAI instance and
        must also route through the Responses API for the same reason."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("gpt-5")
        config["isReasoning"] = True
        get_generator_model(LLMProvider.AZURE_AI.value, config, reasoning_effort="medium")
        call_kwargs = mock_cls.call_args.kwargs
        assert "reasoning_effort" not in call_kwargs
        assert call_kwargs["reasoning"] == {"effort": "medium"}
        assert call_kwargs["use_responses_api"] is True

    @patch("langchain_openai.ChatOpenAI")
    def test_openai_compatible_reasoning_effort_keeps_legacy_kwarg(self, mock_cls):
        """Third-party OpenAI-compatible endpoints don't expose /v1/responses,
        so they must keep using the legacy reasoning_effort kwarg."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("some-reasoning-model")
        config["isReasoning"] = True
        get_generator_model(LLMProvider.OPENAI_COMPATIBLE.value, config, reasoning_effort="max")
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["reasoning_effort"] == "xhigh"
        assert "reasoning" not in call_kwargs
        assert "use_responses_api" not in call_kwargs

    @patch("langchain_openai.ChatOpenAI")
    def test_openai_compatible_pointed_at_openai_uses_responses_api(self, mock_cls):
        """Adding an OpenAI gpt-5.x model under the OpenAI-compatible provider
        with endpoint https://api.openai.com/v1 is a supported setup, and hits
        the same Chat Completions tools restriction as the direct provider."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("gpt-5.6-luna")
        config["configuration"]["endpoint"] = "https://api.openai.com/v1"
        config["isReasoning"] = True
        get_generator_model(LLMProvider.OPENAI_COMPATIBLE.value, config, reasoning_effort="max")
        call_kwargs = mock_cls.call_args.kwargs
        assert "reasoning_effort" not in call_kwargs
        assert call_kwargs["reasoning"] == {"effort": "xhigh"}
        assert call_kwargs["use_responses_api"] is True

    @patch("langchain_openai.ChatOpenAI")
    def test_openai_compatible_router_proxying_gpt5_uses_responses_api(self, mock_cls):
        """A router/gateway (e.g. Requesty, `router.requesty.ai`) configured
        as an OpenAI-compatible entry that forwards to a real OpenAI gpt-5.x
        model must also route through the Responses API, even though its
        base_url is the router's own host rather than api.openai.com."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("gpt-5.6-luna")
        config["configuration"]["endpoint"] = "https://router.requesty.ai/v1"
        config["isReasoning"] = True
        get_generator_model(LLMProvider.OPENAI_COMPATIBLE.value, config, reasoning_effort="high")
        call_kwargs = mock_cls.call_args.kwargs
        assert "reasoning_effort" not in call_kwargs
        assert call_kwargs["reasoning"] == {"effort": "high"}
        assert call_kwargs["use_responses_api"] is True

    @patch("langchain_openai.ChatOpenAI")
    def test_openai_compatible_router_proxying_gpt5_with_reasoning_requested_off(self, mock_cls):
        """Requesting 'none' on the same router/proxy setup is floored to
        'low' up front, so it now routes through the Responses API exactly
        like any other real reasoning effort for this gpt-5.x model."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("gpt-5.6-luna")
        config["configuration"]["endpoint"] = "https://router.requesty.ai/v1"
        config["isReasoning"] = True
        get_generator_model(LLMProvider.OPENAI_COMPATIBLE.value, config, reasoning_effort="none")
        call_kwargs = mock_cls.call_args.kwargs
        assert "reasoning_effort" not in call_kwargs
        assert call_kwargs["reasoning"] == {"effort": "low"}
        assert call_kwargs["use_responses_api"] is True

    @patch("langchain_openai.ChatOpenAI")
    def test_lm_studio_local_endpoint_keeps_legacy_kwarg(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config("qwen3.5:9b")
        config["configuration"]["endpoint"] = "http://localhost:1234/v1"
        config["isReasoning"] = True
        get_generator_model(LLMProvider.LM_STUDIO.value, config, reasoning_effort="high")
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["reasoning_effort"] == "high"
        assert "use_responses_api" not in call_kwargs

    @patch("langchain_openai.ChatOpenAI")
    def test_lm_studio_none_clamped_to_low(self, mock_cls):
        """LM Studio's OpenAI-compatible endpoint only documents low/medium/high
        for reasoning_effort; 'none' has no equivalent, so it clamps to 'low'."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("openai/gpt-oss-20b")
        config["configuration"]["endpoint"] = "http://localhost:1234/v1"
        config["isReasoning"] = True
        get_generator_model(LLMProvider.LM_STUDIO.value, config, reasoning_effort="none")
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["reasoning_effort"] == "low"

    @patch("langchain_openai.ChatOpenAI")
    def test_lm_studio_max_clamped_to_high(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config("openai/gpt-oss-20b")
        config["configuration"]["endpoint"] = "http://localhost:1234/v1"
        config["isReasoning"] = True
        get_generator_model(LLMProvider.LM_STUDIO.value, config, reasoning_effort="max")
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["reasoning_effort"] == "high"

    @patch("langchain_openai.ChatOpenAI")
    def test_lm_studio_is_reasoning_flag_alone_does_not_force_temperature(self, mock_cls):
        """LM Studio only ever serves locally-hosted models (Qwen, DeepSeek,
        ...), never OpenAI's own API — `isReasoning=True` must not force
        temperature=1 for it (see `_default_temperature`)."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("qwen3.5:9b")
        config["configuration"]["endpoint"] = "http://localhost:1234/v1"
        config["configuration"]["temperature"] = 0.4
        config["isReasoning"] = True
        get_generator_model(LLMProvider.LM_STUDIO.value, config)
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["temperature"] == 0.4

    @patch("langchain_anthropic.ChatAnthropic")
    def test_anthropic_reasoning_effort_passed_when_reasoning_capable(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config("claude-opus-4-5")
        config["isReasoning"] = True
        get_generator_model(LLMProvider.ANTHROPIC.value, config, reasoning_effort="medium")
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["reasoning_effort"] == "medium"

    @patch("langchain_anthropic.ChatAnthropic")
    def test_anthropic_reasoning_effort_omitted_when_not_reasoning_capable(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        config["isReasoning"] = False
        get_generator_model(LLMProvider.ANTHROPIC.value, config, reasoning_effort="medium")
        call_kwargs = mock_cls.call_args.kwargs
        assert "reasoning_effort" not in call_kwargs

    @patch("langchain_google_genai.ChatGoogleGenerativeAI")
    def test_gemini_reasoning_effort_passed_when_reasoning_capable(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        config["isReasoning"] = True
        get_generator_model(LLMProvider.GEMINI.value, config, reasoning_effort="low")
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["reasoning_effort"] == "low"

    @patch("langchain_google_genai.ChatGoogleGenerativeAI")
    def test_gemini_reasoning_effort_omitted_when_not_reasoning_capable(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = self._base_config()
        config["isReasoning"] = False
        get_generator_model(LLMProvider.GEMINI.value, config, reasoning_effort="low")
        call_kwargs = mock_cls.call_args.kwargs
        assert "reasoning_effort" not in call_kwargs


# ---------------------------------------------------------------------------
# _is_openai_gpt5_model — gpt-5-chat variants are non-reasoning models and
# must never be routed to the Responses API.
# ---------------------------------------------------------------------------
class TestIsOpenaiGpt5Model:
    def test_matches_plain_gpt5(self):
        assert _is_openai_gpt5_model("gpt-5") is True

    def test_matches_dotted_minor_version(self):
        assert _is_openai_gpt5_model("gpt-5.6-luna") is True

    def test_matches_with_router_prefix(self):
        assert _is_openai_gpt5_model("openai/gpt-5") is True

    def test_excludes_gpt5_chat_latest(self):
        """gpt-5-chat-latest is a non-reasoning chat variant — it must never
        be routed to the Responses API."""
        assert _is_openai_gpt5_model("gpt-5-chat-latest") is False

    def test_excludes_dotted_minor_version_chat_variant(self):
        assert _is_openai_gpt5_model("gpt-5.3-chat-latest") is False

    def test_none_model_name_returns_false(self):
        assert _is_openai_gpt5_model(None) is False

    def test_empty_model_name_returns_false(self):
        assert _is_openai_gpt5_model("") is False

    def test_unrelated_model_returns_false(self):
        assert _is_openai_gpt5_model("gpt-4o") is False

    @pytest.mark.parametrize("name", [
        "gpt-6", "gpt-6-luna", "gpt-6.1-sol", "GPT-6.1-Sol", "openai/gpt-6.1-sol", "gpt-7",
    ])
    def test_matches_later_generations(self, name) -> None:
        """gpt-6, gpt-6.1 and later carry the same restriction as gpt-5.x:
        they refuse any temperature but 1 while reasoning is on."""
        assert _is_openai_gpt5_model(name) is True

    def test_excludes_later_generation_chat_variant(self) -> None:
        assert _is_openai_gpt5_model("gpt-6-chat-latest") is False

    @pytest.mark.parametrize("name", ["gpt-50", "gpt-4.1", "my-gpt-6-compatible", "gpt6-luna"])
    def test_does_not_match_lookalikes(self, name) -> None:
        assert _is_openai_gpt5_model(name) is False


class TestIsQwen38OrLater:
    def test_matches_dotted_qwen_style_id(self):
        assert _is_qwen_38_or_later("qwen/qwen3.8-27b") is True

    def test_matches_official_max_id(self):
        assert _is_qwen_38_or_later("Qwen3.8-Max") is True

    def test_matches_later_minor_and_next_major(self):
        assert _is_qwen_38_or_later("qwen/qwen3.9-27b") is True
        assert _is_qwen_38_or_later("qwen4-plus") is True
        assert _is_qwen_38_or_later("qwen/qwen4.0-max") is True

    def test_excludes_older_dotted_and_param_size_ids(self):
        assert _is_qwen_38_or_later("qwen/qwen3.6-27b") is False
        assert _is_qwen_38_or_later("qwen3.5:9b") is False
        assert _is_qwen_38_or_later("qwen3-32b") is False
        assert _is_qwen_38_or_later("qwen3-8b") is False

    def test_none_and_non_qwen_return_false(self):
        assert _is_qwen_38_or_later(None) is False
        assert _is_qwen_38_or_later("openai/gpt-oss-120b") is False


# ---------------------------------------------------------------------------
# _reasoning_effort_kwargs — api_mode override (learned facts, see
# app/utils/llm_api_mode_store.py)
# ---------------------------------------------------------------------------
class TestReasoningEffortKwargsApiMode:
    def test_api_mode_none_falls_back_to_heuristic(self):
        """No learned fact yet — behaves exactly like today."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs(
            "high", config, provider="openAICompatible", model_name="some-random-alias",
            api_mode=None,
        )
        assert result == {"reasoning_effort": "high"}

    def test_api_mode_responses_forces_responses_branch(self):
        """A learned RESPONSES fact routes through the Responses API even
        though neither the provider nor the model name would trigger it on
        their own — this is exactly what a gateway alias the upfront
        heuristic can't classify needs."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs(
            "high", config, provider="openAICompatible", model_name="some-random-alias",
            api_mode=LLMApiMode.RESPONSES.value,
        )
        assert result == {"reasoning": {"effort": "high"}, "use_responses_api": True}

    def test_api_mode_responses_ignored_for_non_openai_family_provider(self):
        """`api_mode` is looked up only by (model_key, model_name), with no
        provider check — if a stale/reused fact says RESPONSES for a
        provider that isn't ChatOpenAI-based (e.g. Anthropic, reached after
        a model entry was reconfigured to a different provider under the
        same key), it must not force `use_responses_api`/`reasoning` onto
        that provider's constructor kwargs, which don't understand them."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs(
            "high", config, provider="anthropic", model_name="claude-x",
            api_mode=LLMApiMode.RESPONSES.value,
        )
        assert result == {"reasoning_effort": "high"}
        assert "use_responses_api" not in result

    def test_api_mode_responses_applies_even_to_a_floored_none_effort(self):
        """'none' is floored to 'low' before api_mode is even consulted, so a
        learned RESPONSES fact applies to it exactly like any other effort —
        there's no longer a "none stays on Chat Completions" exemption."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs(
            "none", config, provider="openAICompatible", model_name="some-random-alias",
            api_mode=LLMApiMode.RESPONSES.value,
        )
        assert result == {"reasoning": {"effort": "low"}, "use_responses_api": True}

    def test_api_mode_no_reasoning_with_tools_drops_reasoning_entirely(self):
        """A learned NO_REASONING_WITH_TOOLS fact means the gateway rejects
        reasoning + tools on both API shapes — the only safe result is to
        skip reasoning altogether."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs(
            "high", config, provider="openAI", model_name="gpt-5.6-luna",
            api_mode=LLMApiMode.NO_REASONING_WITH_TOOLS.value,
        )
        assert result == {}

    def test_api_mode_no_reasoning_with_tools_overrides_gpt5_heuristic(self):
        """Even a model the name heuristic would otherwise route through
        the Responses API defers to the learned fact."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs(
            "high", config, provider="openAI", model_name="gpt-5",
            api_mode=LLMApiMode.NO_REASONING_WITH_TOOLS.value,
        )
        assert result == {}

    def test_api_mode_reasoning_mandatory_bumps_explicit_none(self):
        """A learned REASONING_MANDATORY fact used to be the only thing that
        bumped an explicit "none" effort to the fallback tier; now the
        unconditional floor above does it for every request regardless of
        api_mode, so this exercises that this api_mode's own dedicated
        handling remains a harmless no-op rather than double-processing."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs(
            "none", config, provider="openRouter", model_name="google/gemini-3.6-flash",
            api_mode=LLMApiMode.REASONING_MANDATORY.value,
        )
        assert result == {"reasoning_effort": REASONING_MANDATORY_FALLBACK_EFFORT}

    def test_api_mode_reasoning_mandatory_leaves_non_none_effort_untouched(self):
        """Only an explicit "none" is affected — a real effort choice
        (low/medium/high/...) is passed through unchanged since the
        provider never rejected those."""
        config = {"isReasoning": True}
        result = _reasoning_effort_kwargs(
            "high", config, provider="openRouter", model_name="google/gemini-3.6-flash",
            api_mode=LLMApiMode.REASONING_MANDATORY.value,
        )
        assert result == {"reasoning_effort": "high"}


# ---------------------------------------------------------------------------
# get_generator_model — a non-OpenAI model hosted on Azure AI Foundry must
# stay on the legacy `reasoning_effort` kwarg, not the Responses API, even
# though this provider branch used to force `provider=LLMProvider.OPENAI`.
# ---------------------------------------------------------------------------
class TestGetGeneratorModelAzureAiPassthroughFix:
    def _base_config(self, model="test-model"):
        return {
            "configuration": {
                "model": model,
                "apiKey": "test-key",
                "endpoint": "https://my-deployment.services.ai.azure.com/models",
            },
            "isDefault": True,
        }

    @patch("langchain_openai.ChatOpenAI")
    def test_azure_ai_non_openai_reasoning_model_keeps_legacy_kwarg(self, mock_cls):
        """A non-OpenAI model (e.g. Llama/Mistral/DeepSeek) hosted on Azure
        AI Foundry has no /v1/responses endpoint — flagging it as
        `isReasoning` must NOT route it through the Responses API just
        because the old code forced `provider=LLMProvider.OPENAI.value`
        for this branch."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("Meta-Llama-3.1-70B-Instruct")
        config["isReasoning"] = True
        get_generator_model(LLMProvider.AZURE_AI.value, config, reasoning_effort="high")
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["reasoning_effort"] == "high"
        assert "reasoning" not in call_kwargs
        assert "use_responses_api" not in call_kwargs

    @patch("langchain_openai.ChatOpenAI")
    def test_azure_ai_actual_gpt5_model_still_uses_responses_api(self, mock_cls):
        """An actual gpt-5.x deployment on Azure AI Foundry must still be
        detected via the gpt-5.x name heuristic even with the real
        `azureAI` provider passed through."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("gpt-5")
        config["isReasoning"] = True
        get_generator_model(LLMProvider.AZURE_AI.value, config, reasoning_effort="high")
        call_kwargs = mock_cls.call_args.kwargs
        assert "reasoning_effort" not in call_kwargs
        assert call_kwargs["reasoning"] == {"effort": "high"}
        assert call_kwargs["use_responses_api"] is True

    @patch("langchain_openai.ChatOpenAI")
    def test_azure_ai_non_openai_reasoning_model_keeps_configured_temperature(self, mock_cls):
        """The same non-OpenAI Azure AI Foundry deployment must also keep
        its configured temperature — `isReasoning=True` alone doesn't imply
        OpenAI's temperature=1 restriction for a provider that isn't
        guaranteed to be OpenAI's own API (see `_default_temperature`)."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("Meta-Llama-3.1-70B-Instruct")
        config["configuration"]["temperature"] = 0.5
        config["isReasoning"] = True
        get_generator_model(LLMProvider.AZURE_AI.value, config, reasoning_effort="high")
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["temperature"] == 0.5


# ---------------------------------------------------------------------------
# get_generator_model — isReasoning temperature=1 override, provider-gated:
# only providers guaranteed to be OpenAI's own API (see
# `_RESPONSES_API_PROVIDERS`) trust `isReasoning` alone; gateways/local
# providers need an actual gpt-5.x name match.
# ---------------------------------------------------------------------------
class TestDefaultTemperatureProviderGating:
    def _base_config(self, model="test-model"):
        return {
            "configuration": {
                "model": model,
                "apiKey": "test-key",
                "endpoint": "https://router.requesty.ai/v1",
                "temperature": 0.6,
            },
            "isDefault": True,
        }

    @patch("langchain_openai.AzureChatOpenAI")
    def test_azure_openai_is_reasoning_flag_alone_still_forces_temperature(self, mock_cls):
        """Direct Azure OpenAI is guaranteed to be OpenAI's own API, so
        `isReasoning=True` alone (e.g. for an o-series model whose name
        doesn't match the gpt-5.x pattern) must still force temperature=1."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("o3-mini")
        config["configuration"]["deploymentName"] = "test-deployment"
        config["isReasoning"] = True
        get_generator_model(LLMProvider.AZURE_OPENAI.value, config)
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["temperature"] == 1

    @patch("langchain_openai.ChatOpenAI")
    def test_litellm_proxy_is_reasoning_flag_alone_does_not_force_temperature(self, mock_cls):
        """A LiteLLM proxy can forward `isReasoning=True` to any backing
        model (Qwen, DeepSeek, ...), not just OpenAI's — the flag alone
        must not force temperature=1 without a gpt-5.x name match."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("qwen-plus")
        config["isReasoning"] = True
        get_generator_model(LLMProvider.LITELLM_PROXY.value, config)
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["temperature"] == 0.6

    @pytest.mark.parametrize("model", [
        "bedrock/us.anthropic.claude-opus-5-5",
        "us.anthropic.claude-fable-5-2",
        "claude-haiku-5-5",
        "bedrock/us.openai.gpt-6.2-astra",
        "openai.gpt-6-luna",
        "gpt-6.1-sol",
        # OpenRouter's names.
        "anthropic/claude-haiku-5.5",
        "anthropic/claude-opus-5.5",
    ])
    @pytest.mark.parametrize("provider", [
        LLMProvider.LITELLM_PROXY.value, LLMProvider.OPENAI_COMPATIBLE.value, LLMProvider.OPENROUTER.value,
    ])
    def test_a_gateway_sends_no_temperature_to_models_that_refuse_it(self, model, provider) -> None:
        """LiteLLM answers 400 UnsupportedParamsError for temperature=0.2 on these, also behind OpenAI Compatible."""
        from langchain_core.messages import HumanMessage

        llm = get_generator_model(provider, self._base_config(model))

        assert "temperature" not in llm._get_request_payload([HumanMessage(content="hi")])

    @pytest.mark.parametrize("model", [
        "claude-sonnet-4-5",
        "bedrock/us.openai.gpt-oss-120b",
        "qwen-plus",
        # Non-reasoning chat variants take a temperature.
        "gpt-5-chat-latest",
        "openai/gpt-5.2-chat-latest",
        "openai.gpt-5-chat-latest",
        "anthropic/claude-sonnet-4.5",
        "meta-llama/llama-4-maverick",
    ])
    @pytest.mark.parametrize("provider", [
        LLMProvider.LITELLM_PROXY.value, LLMProvider.OPENAI_COMPATIBLE.value, LLMProvider.OPENROUTER.value,
    ])
    def test_a_gateway_keeps_the_configured_temperature_for_other_models(self, model, provider) -> None:
        from langchain_core.messages import HumanMessage

        llm = get_generator_model(provider, self._base_config(model))

        assert llm._get_request_payload([HumanMessage(content="hi")])["temperature"] == 0.6

    @patch("langchain_openai.ChatOpenAI")
    def test_openrouter_is_reasoning_flag_alone_does_not_force_temperature(self, mock_cls):
        """Same for OpenRouter: it proxies arbitrary reasoning models
        (Gemini, DeepSeek, ...), so `isReasoning=True` alone must not force
        temperature=1 without a gpt-5.x name match."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("google/gemini-3.6-flash")
        config["isReasoning"] = True
        get_generator_model(LLMProvider.OPENROUTER.value, config)
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["temperature"] == 0.6

    @pytest.mark.parametrize("model", ["gpt-6-luna", "gpt-6.1-sol"])
    @patch("langchain_openai.AzureChatOpenAI")
    def test_azure_openai_gpt6_name_forces_temperature_without_flag(self, mock_cls, model) -> None:
        """Azure answers 400 ("'temperature' does not support 0.2 with this
        model") for gpt-6 models, so an entry added without the reasoning
        flag must still send temperature=1, as gpt-5.x entries already do."""
        mock_cls.return_value = MagicMock()
        config = self._base_config(model)
        config["configuration"]["deploymentName"] = model
        get_generator_model(LLMProvider.AZURE_OPENAI.value, config)
        assert mock_cls.call_args.kwargs["temperature"] == 1

    @pytest.mark.parametrize("model", ["gpt-6-luna", "gpt-6.1-sol"])
    @pytest.mark.parametrize("is_reasoning", [False, True])
    def test_azure_openai_gpt6_request_body(self, model, is_reasoning) -> None:
        """The body that reaches Azure, not just the constructor kwargs.

        Azure accepts temperature=1 for these models on both shapes: Chat
        Completions with the model's own default reasoning (Reasoning
        unticked) and the Responses API with reasoning effort "high"
        (Reasoning ticked). gpt-6.1-sol cannot turn reasoning off, so its
        unticked request is already a reasoning request."""
        from langchain_core.messages import HumanMessage

        config = self._base_config(model)
        config["configuration"]["deploymentName"] = model
        config["configuration"]["endpoint"] = "https://example.openai.azure.com"
        config["isReasoning"] = is_reasoning
        llm = get_generator_model(LLMProvider.AZURE_OPENAI.value, config)
        payload = llm._get_request_payload([HumanMessage(content="hi")])

        assert payload["temperature"] == 1
        if is_reasoning:
            assert "input" in payload  # Responses API
            assert payload["reasoning"] == {"effort": "high"}
        else:
            assert "messages" in payload  # Chat Completions
            assert "reasoning" not in payload
            assert "reasoning_effort" not in payload

    @patch("langchain_openai.AzureChatOpenAI")
    def test_azure_openai_older_model_keeps_configured_temperature(self, mock_cls) -> None:
        mock_cls.return_value = MagicMock()
        config = self._base_config("gpt-4.1")
        config["configuration"]["deploymentName"] = "gpt-4.1"
        get_generator_model(LLMProvider.AZURE_OPENAI.value, config)
        assert mock_cls.call_args.kwargs["temperature"] == 0.6

    @patch("langchain_openai.ChatOpenAI")
    def test_openai_compatible_gpt5_name_sends_no_temperature_regardless_of_flag(self, mock_cls):
        """The gpt-5.x name heuristic is independent of the provider gate. Behind a gateway the model may be Bedrock's,
        which refuses any temperature, so none is sent and OpenAI's own takes its default of 1."""
        mock_cls.return_value = MagicMock()
        config = self._base_config("gpt-5.6-luna")
        get_generator_model(LLMProvider.OPENAI_COMPATIBLE.value, config)
        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["temperature"] is None


# ---------------------------------------------------------------------------
# get_generator_model — a missing/blank/comma-only 'model' field must raise
# a clear ValueError instead of resolving an unguarded, possibly-empty name.
# ---------------------------------------------------------------------------
class TestGetGeneratorModelNameGuards:
    def test_missing_model_field_raises_value_error(self):
        config = {"configuration": {"apiKey": "test-key"}, "isDefault": True}
        with pytest.raises(ValueError, match="missing a 'model'"):
            get_generator_model(LLMProvider.OPENAI.value, config)

    def test_empty_model_field_raises_value_error(self):
        config = {"configuration": {"model": "", "apiKey": "test-key"}, "isDefault": True}
        with pytest.raises(ValueError, match="missing a 'model'"):
            get_generator_model(LLMProvider.OPENAI.value, config)

    def test_blank_comma_only_model_field_raises_value_error(self):
        config = {"configuration": {"model": " , ,", "apiKey": "test-key"}, "isDefault": True}
        with pytest.raises(ValueError, match="empty 'model' field"):
            get_generator_model(LLMProvider.OPENAI.value, config)

    @patch("langchain_openai.ChatOpenAI")
    def test_default_model_name_none_still_resolves_first_entry(self, mock_cls):
        mock_cls.return_value = MagicMock()
        config = {
            "configuration": {"model": "model-a, model-b", "apiKey": "test-key"},
            "isDefault": True,
        }
        get_generator_model(LLMProvider.OPENAI.value, config)
        assert mock_cls.call_args.kwargs["model"] == "model-a"

    def test_non_default_model_name_not_in_list_raises(self):
        config = {
            "configuration": {"model": "model-a, model-b", "apiKey": "test-key"},
            "isDefault": False,
        }
        with pytest.raises(ValueError, match="not found"):
            get_generator_model(LLMProvider.OPENAI.value, config, model_name="model-c")


# ---------------------------------------------------------------------------
# get_generator_model — end-to-end wiring of the learned-mode snapshot
# (app/utils/llm_api_mode_store.py) into the read path
# ---------------------------------------------------------------------------
class TestGetGeneratorModelApiModeWiring:
    def _base_config(self, model="gpt-5.6-luna"):
        return {
            "configuration": {
                "model": model,
                "apiKey": "test-key",
                "endpoint": "https://router.requesty.ai/v1",
            },
            "isDefault": True,
            "isReasoning": True,
            "modelKey": "abc-123",
        }

    @patch("langchain_openai.ChatOpenAI")
    @patch("app.utils.aimodels.get_llm_api_mode_store")
    def test_learned_no_reasoning_mode_is_applied(self, mock_get_store, mock_cls):
        mock_cls.return_value = MagicMock()
        mock_store = MagicMock()
        mock_store.get.return_value = LLMApiMode.NO_REASONING_WITH_TOOLS.value
        mock_get_store.return_value = mock_store

        config = self._base_config()
        get_generator_model(LLMProvider.OPENAI_COMPATIBLE.value, config, reasoning_effort="high")

        mock_store.get.assert_called_once_with("abc-123", "gpt-5.6-luna")
        call_kwargs = mock_cls.call_args.kwargs
        assert "reasoning_effort" not in call_kwargs
        assert "reasoning" not in call_kwargs
        assert "use_responses_api" not in call_kwargs

    @patch("langchain_openai.ChatOpenAI")
    @patch("app.utils.aimodels.get_llm_api_mode_store")
    def test_no_store_loaded_yet_falls_back_to_heuristic(self, mock_get_store, mock_cls):
        """`get_llm_api_mode_store()` returns `None` until a service has
        called it once with a `ConfigurationService` (see that module's
        docstring) — the read path must degrade to today's heuristic
        rather than raise."""
        mock_cls.return_value = MagicMock()
        mock_get_store.return_value = None

        config = self._base_config()
        get_generator_model(LLMProvider.OPENAI_COMPATIBLE.value, config, reasoning_effort="high")

        call_kwargs = mock_cls.call_args.kwargs
        assert call_kwargs["reasoning"] == {"effort": "high"}
        assert call_kwargs["use_responses_api"] is True


    @patch("app.utils.aimodels.get_llm_api_mode_store")
    def test_azure_unticked_model_with_learned_responses_mode_request_body(self, mock_get_store) -> None:
        """Once a gpt-6 model has been seen to need the Responses API for
        tools, later requests go there from the start, with Reasoning
        unticked and no reasoning setting in the body."""
        from langchain_core.messages import HumanMessage

        mock_store = MagicMock()
        mock_store.get.return_value = LLMApiMode.RESPONSES.value
        mock_get_store.return_value = mock_store
        config = {
            "configuration": {
                "model": "gpt-6.1-sol", "apiKey": "test-key", "deploymentName": "gpt-6.1-sol",
                "endpoint": "https://example.openai.azure.com",
            },
            "isDefault": True,
            "isReasoning": False,
            "modelKey": "abc-123",
        }

        llm = get_generator_model(LLMProvider.AZURE_OPENAI.value, config)
        payload = llm._get_request_payload([HumanMessage(content="hi")])

        assert "input" in payload  # Responses API
        assert "reasoning" not in payload
        assert payload["temperature"] == 1


class TestModelDefaultReasoningEffort:
    """The admin's per-model default sits between an explicit request effort
    and the platform default. The settings API saves it under
    ``configuration``; a top-level key is read only as a fallback."""

    def test_nested_default_is_read(self) -> None:
        config = {"configuration": {"defaultReasoningEffort": "medium"}}
        assert model_default_reasoning_effort(config) == "medium"

    def test_top_level_default_is_read_when_configuration_has_none(self) -> None:
        assert model_default_reasoning_effort({"defaultReasoningEffort": "low"}) == "low"

    def test_nested_default_wins_over_top_level(self) -> None:
        config = {"defaultReasoningEffort": "high", "configuration": {"defaultReasoningEffort": "low"}}
        assert model_default_reasoning_effort(config) == "low"

    @pytest.mark.parametrize("value", [None, "", "  "])
    def test_absent_or_blank_means_no_default(self, value) -> None:
        assert model_default_reasoning_effort({"configuration": {"defaultReasoningEffort": value}}) is None

    def test_unknown_value_is_rejected_with_a_plain_message(self) -> None:
        config = {"configuration": {"defaultReasoningEffort": "extreme"}}
        with pytest.raises(ValueError, match="default reasoning effort is 'extreme', which isn't a valid choice"):
            model_default_reasoning_effort(config)

    def test_model_default_is_used_when_request_gives_none(self) -> None:
        config = {"isReasoning": True, "configuration": {"defaultReasoningEffort": "low"}}
        assert _reasoning_effort_kwargs(None, config) == {"reasoning_effort": "low"}

    def test_request_effort_overrides_model_default(self) -> None:
        config = {"isReasoning": True, "configuration": {"defaultReasoningEffort": "low"}}
        assert _reasoning_effort_kwargs("medium", config) == {"reasoning_effort": "medium"}

    def test_model_default_goes_through_the_provider_map(self) -> None:
        config = {"isReasoning": True, "configuration": {"defaultReasoningEffort": "max"}}
        assert _reasoning_effort_kwargs(None, config, provider=LLMProvider.LM_STUDIO.value) == {
            "reasoning_effort": "high"
        }

    def test_model_default_none_is_floored_like_a_request_none(self) -> None:
        config = {"isReasoning": True, "configuration": {"defaultReasoningEffort": "none"}}
        assert _reasoning_effort_kwargs(None, config) == {
            "reasoning_effort": REASONING_MANDATORY_FALLBACK_EFFORT
        }

    def test_non_reasoning_model_ignores_the_default(self) -> None:
        config = {"isReasoning": False, "configuration": {"defaultReasoningEffort": "extreme"}}
        assert _reasoning_effort_kwargs(None, config) == {}

    def test_no_default_still_means_high(self) -> None:
        config = {"isReasoning": True, "configuration": {"model": "m"}}
        assert _reasoning_effort_kwargs(None, config) == {"reasoning_effort": "high"}

    def test_bedrock_uses_the_model_default(self) -> None:
        from app.utils.aimodels import _bedrock_additional_model_request_fields

        config = {"isReasoning": True, "configuration": {"defaultReasoningEffort": "low"}}
        fields = _bedrock_additional_model_request_fields(
            None, config, provider_in_bedrock="openai", model_name="openai.gpt-oss-120b-1:0",
        )
        assert fields == {"reasoning_effort": "low"}

    @pytest.mark.parametrize(
        ("provider", "model_name", "expected"),
        [
            ("anthropic", "anthropic.claude-3-7-sonnet-20250219-v1:0", {}),
            ("anthropic", "anthropic.claude-opus-4-8", {}),
            ("anthropic", "anthropic.claude-sonnet-5", {"thinking": {"type": "disabled"}}),
            ("anthropic", "anthropic.claude-sonnet-5-5", {"thinking": {"type": "between_tools"}}),
            (
                "anthropic",
                "anthropic.claude-opus-5-5",
                {"thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}},
            ),
            ("openai", "global.openai.gpt-5.4", {"reasoning": {"effort": "none"}}),
            ("openai", "openai.gpt-oss-120b-1:0", {"reasoning_effort": "low"}),
        ],
    )
    def test_bedrock_none_with_reasoning_allowed_off(
        self, provider: str, model_name: str, expected: dict
    ) -> None:
        from app.utils.aimodels import _bedrock_additional_model_request_fields

        config = {"isReasoning": True, "allowDisabledReasoning": True}
        fields = _bedrock_additional_model_request_fields(
            "none", config, provider_in_bedrock=provider, model_name=model_name,
        )
        assert fields == expected

    @pytest.mark.parametrize(
        ("model_name", "expected"),
        [
            # Claude 4.8 and older only think when asked.
            ("claude-sonnet-4-5", {}),
            ("claude-opus-4-8", {}),
            # Claude 5 thinks when the field is left out, so it is turned off explicitly.
            ("claude-opus-5", {"thinking": {"type": "disabled"}}),
            ("claude-haiku-5-5", {"thinking": {"type": "disabled"}}),
            ("claude-sonnet-5-5", {"thinking": {"type": "between_tools"}}),
            # These always think; the lowest effort is the closest to none.
            ("claude-opus-5-5", {"reasoning_effort": "low"}),
            ("claude-fable-5-1", {"reasoning_effort": "low"}),
        ],
    )
    def test_anthropic_none_with_reasoning_allowed_off(self, model_name: str, expected: dict) -> None:
        config = {"isReasoning": True, "allowDisabledReasoning": True}
        assert _reasoning_effort_kwargs(
            "none", config, provider="anthropic", model_name=model_name,
        ) == expected

    def test_bedrock_request_effort_overrides_model_default(self) -> None:
        from app.utils.aimodels import _bedrock_additional_model_request_fields

        config = {"isReasoning": True, "configuration": {"defaultReasoningEffort": "low"}}
        fields = _bedrock_additional_model_request_fields(
            "medium", config, provider_in_bedrock="openai", model_name="openai.gpt-oss-120b-1:0",
        )
        assert fields == {"reasoning_effort": "medium"}


def test_a_local_lm_studio_model_with_thinking_off_asks_for_no_effort() -> None:
    # LM Studio has no "none" effort: mapping it to "low" would ask the model to think.
    local = {"provider": "lmStudio", "locality": "local", "isReasoning": True,
             "configuration": {"model": "qwen3-4b", "endpoint": "http://10.0.0.5:1234/v1"}}
    assert _reasoning_effort_kwargs(None, local, provider="lmStudio", base_url="http://10.0.0.5:1234/v1",
                                    model_name="qwen3-4b") == {}
    asked = _reasoning_effort_kwargs("medium", local, provider="lmStudio", base_url="http://10.0.0.5:1234/v1",
                                     model_name="qwen3-4b")
    assert asked.get("reasoning_effort") == "medium"
