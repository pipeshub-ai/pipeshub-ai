"""An effort an admin typed for a model: when it applies, and that each provider gets it as typed."""

# ruff: noqa: ANN401 - a stored value can be anything

from typing import Any

import pytest

from app.api.routes.agent import _stored_default_effort
from app.utils.aimodels import (
    _bedrock_additional_model_request_fields,
    _reasoning_effort_kwargs,
    custom_effort_problem,
    model_custom_reasoning_effort,
)
from app.utils.logger import create_logger


def entry(effort: Any, **configuration: Any) -> dict[str, Any]:
    return {"isReasoning": True, "configuration": {"customReasoningEffort": effort, **configuration}}


@pytest.mark.parametrize(
    ("provider", "model", "sent"),
    [
        ("openAICompatible", "some-model", {"reasoning_effort": "max"}),
        ("openAICompatible", "Qwen/Qwen3.8-27B", {"reasoning_effort": "max"}),
        ("openRouter", "deepseek/deepseek-v4", {"reasoning_effort": "max"}),
        ("litellmProxy", "m", {"reasoning_effort": "max"}),
        ("xai", "grok-4.5", {"reasoning_effort": "max"}),
        ("fireworks", "m", {"reasoning_effort": "max"}),
        ("minimax", "MiniMax-M3", {"reasoning_effort": "max"}),
        ("lmStudio", "m", {"reasoning_effort": "max"}),
        ("ollama", "m", {"reasoning": "max"}),
        ("gemini", "gemini-3.1-pro-preview", {"reasoning_effort": "max"}),
        ("anthropic", "claude-opus-4-6", {"reasoning_effort": "max", "thinking": {"type": "adaptive"}}),
    ],
)
def test_the_providers_own_translation_is_skipped(provider: str, model: str, sent: dict[str, Any]) -> None:
    assert _reasoning_effort_kwargs(None, entry("max"), provider=provider, model_name=model) == sent


def test_openai_gets_it_on_the_responses_api() -> None:
    sent = _reasoning_effort_kwargs(None, entry("max"), provider="openAI", model_name="gpt-6")
    assert sent["reasoning"] == {"effort": "max"}


@pytest.mark.parametrize(
    ("provider", "model", "sent"),
    [
        ("openai", "openai.gpt-oss-120b", {"reasoning_effort": "max"}),
        ("openai", "openai.gpt-6-luna", {"reasoning": {"effort": "max"}}),
        ("amazon", "amazon.nova-2-lite-v1:0", {"reasoningConfig": {"type": "enabled", "maxReasoningEffort": "max"}}),
    ],
)
def test_bedrock_gets_it_as_typed(provider: str, model: str, sent: dict[str, Any]) -> None:
    assert _bedrock_additional_model_request_fields(
        None, entry("max"), provider_in_bedrock=provider, model_name=model,
    ) == sent


def test_an_effort_chosen_in_chat_or_a_level_set_on_the_model_wins() -> None:
    def sent(effort: str | None, config: dict[str, Any]) -> Any:
        return _reasoning_effort_kwargs(effort, config, provider="openAICompatible", model_name="m")["reasoning_effort"]

    assert sent("low", entry("xhigh")) == "low"
    assert sent(None, entry("minimal", defaultReasoningEffort="medium")) == "medium"
    assert sent(None, entry("minimal", defaultReasoningEffort="")) == "minimal"
    assert sent(None, {**entry("minimal"), "defaultReasoningEffort": "medium"}) == "minimal"
    assert sent(None, entry(" ")) == "high"


def test_nothing_is_sent_with_reasoning_off() -> None:
    assert _reasoning_effort_kwargs(None, {**entry("xhigh"), "isReasoning": False}, provider="openAICompatible") == {}


@pytest.mark.parametrize("effort", ["a b", "x" * 33, "-high", "high\n", "none", "NONE", 5, ["high"]])
def test_a_value_that_is_not_one_is_refused_and_not_listed(effort: Any) -> None:
    if effort == "high\n":
        assert model_custom_reasoning_effort(entry(effort)) == "high"
        return
    with pytest.raises(ValueError, match="custom reasoning effort"):
        model_custom_reasoning_effort(entry(effort))
    assert _stored_default_effort(entry(effort), "k", create_logger("test")) == {}


def test_an_agents_models_list_the_effort_that_applies() -> None:
    logger = create_logger("test")
    assert _stored_default_effort(entry("xhigh"), "k", logger) == {"customReasoningEffort": "xhigh"}
    assert _stored_default_effort(entry("xhigh", defaultReasoningEffort="low"), "k", logger) == {
        "defaultReasoningEffort": "low"
    }


@pytest.mark.parametrize(
    ("provider", "model", "effort", "says"),
    [
        ("anthropic", "claude-opus-4-7", "ultra", "xhigh"),
        ("azureAI", "claude-opus-4-7", "ultra", "xhigh"),
        ("anthropic", "claude-sonnet-4-5", "xhigh", "takes no reasoning effort"),
        ("gemini", "gemini-3.1-pro-preview", "xhigh", "minimal"),
        ("gemini", "gemini-2.5-flash", "xhigh", "medium"),
        ("vertexAI", "gemini-2.0-flash", "low", "takes no reasoning effort"),
        ("groq", "openai/gpt-oss-120b", "low", "takes no reasoning effort"),
        ("bedrock", "us.deepseek.r1-v1:0", "low", "takes no reasoning effort"),
        ("bedrock", "anthropic.claude-sonnet-4-5-20250929-v1:0", "ultra", "medium"),
        ("anthropic", "claude-opus-4-7", "xhigh", None),
        ("gemini", "gemini-3.1-pro-preview", "minimal", None),
        ("gemini", "gemini-2.5-flash", "minimal", None),
        ("bedrock", "openai.gpt-6-luna", "ultra", None),
        ("openAI", "gpt-6", "ultra", None),
        ("openAICompatible", "m", "ultra", None),
    ],
)
def test_the_settings_check_says_when_a_model_cannot_get_it(
    provider: str, model: str, effort: str, says: str | None,
) -> None:
    problem = custom_effort_problem(provider, entry(effort, endpoint="https://models.example.com/v1"), model)
    assert problem is None if says is None else says in (problem or "")
