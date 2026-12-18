"""Prompt-cache counts per provider, on each SDK's own response models.

Every transport turns its provider's usage into one ``TokenUsage``: ``input_tokens`` is the whole prompt, cache reads
and writes are parts of it, the 1-hour part of the writes is kept apart, and a provider that says nothing about its
cache is recorded as unknown (``cache_known`` false), never as a cache miss. The LangChain path, fed by each library's
own converter, must agree with the direct transport on the same body.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from anthropic.types import CacheCreation
from anthropic.types import Usage as AnthropicUsage
from google.genai.types import GenerateContentResponseUsageMetadata
from langchain_anthropic.chat_models import (
    _create_usage_metadata as anthropic_usage_metadata,
)
from langchain_aws.chat_models.bedrock_converse import (
    _extract_usage_metadata as bedrock_usage_metadata,
)
from langchain_core.messages import AIMessage
from langchain_openai.chat_models.base import (
    _create_usage_metadata as openai_usage_metadata,
)
from openai.types import CompletionUsage
from openai.types.completion_usage import PromptTokensDetails
from openai.types.responses import ResponseUsage
from openai.types.responses.response_usage import (
    InputTokensDetails,
    OutputTokensDetails,
)

from app.agents.agent_loop.converters import token_usage_from_ai_message
from harness_core.kernel.core.responses import TokenUsage
from harness_core.models.transports.anthropic import AnthropicTransport
from harness_core.models.transports.azure_openai import AzureOpenAITransport
from harness_core.models.transports.bedrock_converse import BedrockConverseTransport
from harness_core.models.transports.gemini import GeminiTransport
from harness_core.models.transports.openai import OpenAITransport
from harness_core.models.transports.openai_responses import responses_usage_fields

if TYPE_CHECKING:
    from collections.abc import Callable


def _anthropic_body() -> AnthropicUsage:
    return AnthropicUsage(
        input_tokens=40,
        output_tokens=9,
        cache_read_input_tokens=1_000,
        cache_creation_input_tokens=300,
        cache_creation=CacheCreation(ephemeral_5m_input_tokens=100, ephemeral_1h_input_tokens=200),
    )


def _openai_body(*, details: bool = True) -> CompletionUsage:
    return CompletionUsage(
        prompt_tokens=2_000,
        completion_tokens=50,
        total_tokens=2_050,
        prompt_tokens_details=PromptTokensDetails(cached_tokens=1_536) if details else None,
    )


def _bedrock_body() -> dict[str, int]:
    return {"inputTokens": 40, "outputTokens": 9, "totalTokens": 1_349, "cacheReadInputTokens": 1_000, "cacheWriteInputTokens": 300}


def _gemini_body() -> GenerateContentResponseUsageMetadata:
    return GenerateContentResponseUsageMetadata(prompt_token_count=3_000, candidates_token_count=20, cached_content_token_count=2_048)


def assert_cache(usage: TokenUsage, *, read: int | None, write: int | None = 0, write_1h: int = 0, input_tokens: int) -> None:
    """``read=None``: the provider said nothing about its cache, so the counts are unknown, never a miss."""
    assert usage.input_tokens == input_tokens
    if read is None:
        assert not usage.cache_known, "a provider that reports no cache counts must read as unknown, not as 0"
        assert usage.cache_hit_rate is None
        return
    assert usage.cache_known
    assert (usage.cache_read_tokens, usage.cache_write_tokens, usage.cache_write_1h_tokens) == (read, write, write_1h)


class TestDirect:
    def test_anthropic_reports_the_ttl_split(self) -> None:
        usage = AnthropicTransport(api_key="x")._usage_from(SimpleNamespace(usage=_anthropic_body()))
        assert_cache(usage, read=1_000, write=300, write_1h=200, input_tokens=1_340)

    def test_anthropic_without_the_split_counts_writes_as_five_minutes(self) -> None:
        body = AnthropicUsage(input_tokens=40, output_tokens=9, cache_read_input_tokens=0, cache_creation_input_tokens=300)
        usage = AnthropicTransport(api_key="x")._usage_from(SimpleNamespace(usage=body))
        assert_cache(usage, read=0, write=300, write_1h=0, input_tokens=340)

    def test_anthropic_compatible_server_without_cache_fields_is_unknown(self) -> None:
        body = AnthropicUsage(input_tokens=40, output_tokens=9)
        assert_cache(AnthropicTransport(api_key="x")._usage_from(SimpleNamespace(usage=body)), read=None, input_tokens=40)

    @pytest.mark.parametrize("transport", [
        lambda: OpenAITransport(api_key="x"),
        lambda: AzureOpenAITransport(api_key="x", azure_endpoint="https://x.invalid", api_version="2024-10-21", deployment="d"),
    ], ids=["openai", "azure"])
    def test_openai_chat_cached_tokens(self, transport: Callable[[], OpenAITransport]) -> None:
        usage = transport()._usage_from(SimpleNamespace(usage=_openai_body()))
        assert_cache(usage, read=1_536, input_tokens=2_000)

    def test_openai_compatible_server_without_details_is_unknown(self) -> None:
        usage = OpenAITransport(api_key="x")._usage_from(SimpleNamespace(usage=_openai_body(details=False)))
        assert_cache(usage, read=None, input_tokens=2_000)

    def test_openai_responses_cached_tokens(self) -> None:
        body = ResponseUsage(
            input_tokens=2_000, output_tokens=50, total_tokens=2_050,
            input_tokens_details=InputTokensDetails(cached_tokens=1_024, cache_write_tokens=0),
            output_tokens_details=OutputTokensDetails(reasoning_tokens=0),
        )
        usage = OpenAITransport(api_key="x")._record_usage(*responses_usage_fields(SimpleNamespace(usage=body)))
        assert_cache(usage, read=1_024, input_tokens=2_000)

    def test_openai_responses_without_details_is_unknown(self) -> None:
        body = SimpleNamespace(input_tokens=2_000, output_tokens=50, input_tokens_details=None)
        usage = OpenAITransport(api_key="x")._record_usage(*responses_usage_fields(SimpleNamespace(usage=body)))
        assert_cache(usage, read=None, input_tokens=2_000)

    def test_bedrock_converse_counts_cache_apart_from_input(self) -> None:
        assert_cache(BedrockConverseTransport._usage(_bedrock_body()), read=1_000, write=300, input_tokens=1_340)

    def test_bedrock_converse_without_cache_keys_is_unknown(self) -> None:
        assert_cache(BedrockConverseTransport._usage({"inputTokens": 40, "outputTokens": 9}), read=None, input_tokens=40)

    def test_gemini_cached_content(self) -> None:
        usage = GeminiTransport(api_key="x")._record_usage_from(SimpleNamespace(usage_metadata=_gemini_body()))
        assert_cache(usage, read=2_048, input_tokens=3_000)

    def test_gemini_omits_a_zero_count_so_a_body_with_usage_is_a_miss(self) -> None:
        body = GenerateContentResponseUsageMetadata(prompt_token_count=3_000, candidates_token_count=20)
        usage = GeminiTransport(api_key="x")._record_usage_from(SimpleNamespace(usage_metadata=body))
        assert_cache(usage, read=0, input_tokens=3_000)

    def test_gemini_without_usage_is_unknown(self) -> None:
        usage = GeminiTransport(api_key="x")._record_usage_from(SimpleNamespace(usage_metadata=None))
        assert_cache(usage, read=None, input_tokens=0)


class TestLangChainMatchesDirect:
    """The same body through the LangChain integration's own converter and ``token_usage_from_ai_message``."""

    @staticmethod
    def _cache(usage: TokenUsage) -> tuple[int, int, int, int, bool]:
        return (usage.input_tokens, usage.cache_read_tokens, usage.cache_write_tokens, usage.cache_write_1h_tokens, usage.cache_known)

    def test_anthropic(self) -> None:
        lc = token_usage_from_ai_message(AIMessage(content="", usage_metadata=anthropic_usage_metadata(_anthropic_body())))
        direct = AnthropicTransport(api_key="x")._usage_from(SimpleNamespace(usage=_anthropic_body()))
        assert self._cache(lc) == self._cache(direct) == (1_340, 1_000, 300, 200, True)

    def test_openai(self) -> None:
        lc = token_usage_from_ai_message(AIMessage(content="", usage_metadata=openai_usage_metadata(_openai_body().model_dump())))
        direct = OpenAITransport(api_key="x")._usage_from(SimpleNamespace(usage=_openai_body()))
        assert self._cache(lc) == self._cache(direct) == (2_000, 1_536, 0, 0, True)

    def test_openai_compatible_server_without_details(self) -> None:
        body = _openai_body(details=False).model_dump()
        lc = token_usage_from_ai_message(AIMessage(content="", usage_metadata=openai_usage_metadata(body)))
        assert not lc.cache_known

    def test_bedrock(self) -> None:
        metadata = bedrock_usage_metadata({"usage": _bedrock_body()})
        lc = token_usage_from_ai_message(AIMessage(content="", usage_metadata=metadata), input_excludes_cached=True)
        assert self._cache(lc) == self._cache(BedrockConverseTransport._usage(_bedrock_body())) == (1_340, 1_000, 300, 0, True)

    def test_gemini(self) -> None:
        # langchain-google-genai builds its details inline (``chat_models.py``): cache_read = cached_content_token_count or 0.
        body = _gemini_body()
        metadata = {
            "input_tokens": body.prompt_token_count, "output_tokens": body.candidates_token_count,
            "total_tokens": 3_020, "input_token_details": {"cache_read": body.cached_content_token_count or 0},
        }
        lc = token_usage_from_ai_message(AIMessage(content="", usage_metadata=metadata))
        direct = GeminiTransport(api_key="x")._record_usage_from(SimpleNamespace(usage_metadata=body))
        assert self._cache(lc) == self._cache(direct) == (3_000, 2_048, 0, 0, True)

    def test_no_usage_metadata_is_unknown(self) -> None:
        assert not token_usage_from_ai_message(AIMessage(content="hi")).cache_known


def test_hit_rate_is_reads_over_the_whole_prompt() -> None:
    usage = TokenUsage(input_tokens=1_340, cache_read_tokens=1_000, cache_write_tokens=300, cache_reported=True)
    assert usage.cache_hit_rate == pytest.approx(1_000 / 1_340)
    # A zero is a miss when the provider said so ...
    assert TokenUsage(input_tokens=500, cache_reported=True).cache_hit_rate == 0.0
    # ... and unknown when it did not.
    assert TokenUsage(input_tokens=500).cache_hit_rate is None
    assert TokenUsage(cache_reported=True).cache_hit_rate is None


def test_mutant_missing_field_as_zero_is_caught() -> None:
    """The check in ``assert_cache`` must fail on the old behaviour: a missing field read as a reported 0."""
    old = TokenUsage(input_tokens=2_000, cache_reported=True)
    with pytest.raises(AssertionError, match="unknown, not as 0"):
        assert_cache(old, read=None, input_tokens=2_000)
