"""Classifying a document never writes the document to the provider's prompt cache.

Each document is classified once, so a cache entry ending in its body is never read back: it costs the cache-write
premium on every record, and an identical body sent within the cache's lifetime would be served from it. Only the
fixed instructions, the same for every document of the org, may end in a cache marker.

Runs ``DocumentExtraction.extract_metadata`` with models of the real LangChain classes the cache strategy is chosen
by, recording what each call is sent (the messages and the call's keyword arguments) instead of calling a provider.
"""

from __future__ import annotations

import contextlib
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_anthropic import ChatAnthropic
from langchain_aws import ChatBedrockConverse
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_openai import ChatOpenAI

from app.models.blocks import Block, BlockType, DataFormat
from app.modules.transformers.document_extraction import DocumentExtraction

_MODULE = "app.modules.transformers.document_extraction"
BODY = "Quarterly VPN rollout plan for the Lisbon office: phase one replaces the edge routers."
_MARKERS = ("cache_control", "cachePoint", "prompt_cache_breakpoint")


class _Recording:
    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        self.calls.append((list(messages), dict(kwargs)))
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="not a classification"))])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return self._generate(messages, stop, run_manager, **kwargs)


class _Anthropic(_Recording, ChatAnthropic):
    calls: list = []


class _Bedrock(_Recording, ChatBedrockConverse):
    calls: list = []


class _OpenAI(_Recording, ChatOpenAI):
    calls: list = []


def _model(family: str) -> Any:  # noqa: ANN401
    if family == "anthropic":
        model: Any = _Anthropic(model="claude-sonnet-4-5", api_key="offline", max_retries=0)
    elif family == "bedrock":
        model = _Bedrock(model="anthropic.claude-sonnet-4-5-20250929-v1:0", region_name="us-east-1")
    else:
        # OpenRouter puts a breakpoint on the last message for Claude.
        model = _OpenAI(model="anthropic/claude-sonnet-4.5", api_key="offline", max_retries=0,
                        base_url="https://openrouter.ai/api/v1")
    type(model).calls = []
    return model


@pytest.fixture(autouse=True)
def _offline_aws(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


async def _classify(model: Any) -> list[tuple[list[BaseMessage], dict[str, Any]]]:  # noqa: ANN401
    graph = AsyncMock()
    graph.get_departments = AsyncMock(return_value=["Engineering"])
    extraction = DocumentExtraction(MagicMock(), graph, AsyncMock())
    role = AsyncMock(return_value=(model, {"isMultimodal": False, "contextLength": 8000,
                                           "configuration": {"model": model.model if hasattr(model, "model") else ""}}))
    with patch(f"{_MODULE}.get_llm_for_role", role):
        # The recorded requests are the subject, not the outcome (the recording model answers no classification).
        with contextlib.suppress(Exception):
            await extraction.extract_metadata(
                [Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data=BODY)], "org-1", "Plan.docx", "FILE",
                allow_remote_image_uri=True,
            )
    assert model.calls, "no model call was made"
    return model.calls


def marker_findings(calls: list[tuple[list[BaseMessage], dict[str, Any]]]) -> list[str]:
    """Each cache marker that ends at or after the document's text: on its message, or the top-level marker."""
    findings = []
    for index, (messages, kwargs) in enumerate(calls):
        if any(name in kwargs for name in _MARKERS):
            findings.append(f"call {index}: a top-level cache marker covers the whole request")
        for message in messages:
            text = json.dumps(message.content)
            if BODY in text and any(name in text for name in _MARKERS):
                findings.append(f"call {index}: a cache marker on the message that holds the document")
    return findings


@pytest.mark.parametrize("family", ["anthropic", "bedrock", "openrouter"])
async def test_no_cache_marker_reaches_the_document(family: str) -> None:
    calls = await _classify(_model(family))
    assert marker_findings(calls) == []
    # The instructions still end in one: they are the same for every document of the org.
    first = calls[0][0]
    assert isinstance(first[0], SystemMessage) and any(m in json.dumps(first[0].content) for m in _MARKERS)
    assert BODY not in json.dumps(first[0].content)


@pytest.mark.parametrize("family", ["anthropic", "bedrock", "openrouter"])
async def test_mutant_chat_strategy_is_caught(family: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Negative control: the strategy a chat turn gets (a marker on the request's last block) fails the check."""
    from app.agent_loop_lib.transport.prompt_cache import (
        CacheScope,
        PromptCacheSettings,
    )
    from app.agents.agent_loop.prompt_cache import cache_strategy_for

    def chat_style(llm: Any, *, family: str, org_id: str, shard_key: str | None, model_name: str = "") -> Any:  # noqa: ANN401
        return cache_strategy_for(llm, model_name=model_name, settings=PromptCacheSettings(),
                                  scope=CacheScope(org_id, shard_key, family))

    monkeypatch.setattr(f"{_MODULE}.family_cache_strategy", chat_style)
    assert marker_findings(await _classify(_model(family)))
