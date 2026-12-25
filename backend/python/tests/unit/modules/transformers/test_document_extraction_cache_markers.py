"""Classifying a document never writes the document to the provider's prompt cache.

Each document is classified once, so a cache entry ending in or after its body is never read back: it costs the
cache-write premium on every record, and an identical body sent within the cache's lifetime would be served from it.
Only the fixed instructions, the same for every document of the org, may end in a cache marker, behind the org's salt.

Runs ``DocumentExtraction.extract_metadata`` with models of the real LangChain classes the cache strategy is chosen
by, recording what each call is sent (the messages and the call's keyword arguments) instead of calling a provider.
The recording model answers no classification, so the reflection turns run too.
"""

from __future__ import annotations

import contextlib
import json
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.models.blocks import Block, BlockType, DataFormat
from app.modules.transformers.document_extraction import DocumentExtraction

_MODULE = "app.modules.transformers.document_extraction"
BODY = "Quarterly VPN rollout plan for the Lisbon office: phase one replaces the edge routers."
_MARKERS = ("cache_control", "cachePoint", "prompt_cache_breakpoint")
Calls = list[tuple[list[BaseMessage], dict[str, Any]]]


class _Recording:
    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        type(self).calls.append((list(messages), dict(kwargs)))
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="not a classification"))])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return self._generate(messages, stop, run_manager, **kwargs)


def _model(family: str) -> Any:  # noqa: ANN401
    from langchain_anthropic import ChatAnthropic
    from langchain_aws import ChatBedrockConverse
    from langchain_google_genai import ChatGoogleGenerativeAI
    from langchain_openai import AzureChatOpenAI, ChatOpenAI

    def make(base: type, **kw: Any) -> Any:  # noqa: ANN401
        cls = type(f"{base.__name__}Recording", (_Recording, base), {"calls": [], "__annotations__": {"calls": ClassVar[list]}})
        return cls(**kw)

    return {
        "anthropic": lambda: make(ChatAnthropic, model="claude-sonnet-4-5", api_key="x", max_retries=0),
        "anthropic-proxy": lambda: make(ChatAnthropic, model="claude-sonnet-4-5", api_key="x", max_retries=0,
                                        anthropic_api_url="https://llm-proxy.corp.example"),
        "bedrock-claude": lambda: make(ChatBedrockConverse, model="anthropic.claude-sonnet-4-5-20250929-v1:0",
                                       region_name="us-east-1"),
        "bedrock-nova": lambda: make(ChatBedrockConverse, model="amazon.nova-pro-v1:0", region_name="us-east-1"),
        "openai-5.5": lambda: make(ChatOpenAI, model="gpt-5.5", api_key="x", max_retries=0),
        "openai-5.6": lambda: make(ChatOpenAI, model="gpt-5.6", api_key="x", max_retries=0),
        "azure": lambda: make(AzureChatOpenAI, azure_endpoint="https://corp.openai.azure.com", azure_deployment="gpt-5.6",
                              model="gpt-5.6", api_key="x", api_version="2025-04-01-preview", max_retries=0),
        "openrouter-claude": lambda: make(ChatOpenAI, model="anthropic/claude-sonnet-4.5", api_key="x", max_retries=0,
                                          base_url="https://openrouter.ai/api/v1"),
        "openrouter-gpt56": lambda: make(ChatOpenAI, model="openai/gpt-5.6", api_key="x", max_retries=0,
                                         base_url="https://openrouter.ai/api/v1"),
        "gemini": lambda: make(ChatGoogleGenerativeAI, model="gemini-2.5-pro", google_api_key="x"),
    }[family]()


FAMILIES = ["anthropic", "anthropic-proxy", "bedrock-claude", "bedrock-nova", "openai-5.5", "openai-5.6", "azure",
            "openrouter-claude", "openrouter-gpt56", "gemini"]


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.delenv("PIPESHUB_PROMPT_CACHE_RETENTION", raising=False)


async def _classify(family: str, org: str = "org-1") -> Calls:
    model = _model(family)
    graph = AsyncMock()
    graph.get_departments = AsyncMock(return_value=["Engineering"])
    extraction = DocumentExtraction(MagicMock(), graph, AsyncMock())
    name = getattr(model, "model", None) or getattr(model, "model_name", None) or getattr(model, "model_id", "")
    role = AsyncMock(return_value=(model, {"isMultimodal": False, "contextLength": 8000, "configuration": {"model": name}}))
    with patch(f"{_MODULE}.get_llm_for_role", role), contextlib.suppress(Exception):
        # The recorded requests are the subject, not the outcome.
        await extraction.extract_metadata(
            [Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data=BODY)], org, "Plan.docx", "FILE",
            allow_remote_image_uri=True,
        )
    assert model.calls, "no model call was made"
    return model.calls


def _blocks(messages: list[BaseMessage], kwargs: dict[str, Any]) -> list[tuple[str, bool]]:
    """(text without markers, carries a marker) per content block in wire order; a top-level marker is a last block."""
    out: list[tuple[str, bool]] = []
    for message in messages:
        for block in message.content if isinstance(message.content, list) else [message.content]:
            if isinstance(block, dict):
                marked = any(key in block for key in _MARKERS)
                text = json.dumps({k: v for k, v in block.items() if k not in _MARKERS}, ensure_ascii=False)
            else:
                marked, text = False, json.dumps(block, ensure_ascii=False)
            out.append((text, marked))
    if any(key in kwargs for key in _MARKERS):
        out.append(("<top-level>", True))
    return out


def marker_findings(calls: Calls) -> list[str]:
    """Every cache marker at or after the document's first byte, on any call (reflection turns included)."""
    findings = []
    for index, (messages, kwargs) in enumerate(calls):
        seen_body = False
        for text, marked in _blocks(messages, kwargs):
            seen_body = seen_body or BODY in text
            if seen_body and marked:
                findings.append(f"call {index}: a cache marker at or after the document: {text[:80]}")
    return findings


@pytest.mark.parametrize("family", FAMILIES)
async def test_no_cache_marker_at_or_after_the_document(family: str) -> None:
    assert marker_findings(await _classify(family)) == []


@pytest.mark.parametrize("family", ["anthropic", "bedrock-claude"])
async def test_the_instructions_keep_their_marker(family: str) -> None:
    """The instructions are the same for every document of the org: they are what the cache is for."""
    first = (await _classify(family))[0][0][0]
    assert any(marker in json.dumps(first.content) for marker in _MARKERS)
    assert BODY not in json.dumps(first.content)


@pytest.mark.parametrize("family", ["anthropic", "bedrock-claude", "openai-5.6", "openrouter-claude", "gemini"])
async def test_two_orgs_share_nothing_past_the_salt(family: str) -> None:
    a, b = [json.dumps([m.content for m in (await _classify(family, org))[0][0]], ensure_ascii=False)
            for org in ("org-1", "org-2")]
    common = next((i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), min(len(a), len(b)))
    salt_at = a.find("<cache-scope id=")
    assert 0 <= salt_at < 40, "the org salt does not open the system prompt"
    assert common < salt_at + 60, f"two orgs share {common} chars"


def _fallback_call(calls: Calls) -> list[BaseMessage]:
    """The plain summary call made once the structured attempts return no classification."""
    found = [messages for messages, _ in calls if "Provide a concise summary" in json.dumps([m.content for m in messages])]
    assert len(found) == 1, f"{len(found)} fallback calls"
    return found[0]


# The families whose structured attempt this rig lets fall through to the plain summary; the call is the same for all.
@pytest.mark.parametrize("family", ["anthropic", "bedrock-claude", "gemini"])
async def test_the_fallback_summary_opens_with_the_org_salt(family: str) -> None:
    """The fallback resends the document with no cache parameter; a provider that caches prefixes on its own would
    still serve it to another org sending the same departments, record name and body, unless the org's salt leads."""
    a, b = [json.dumps([m.content for m in _fallback_call(await _classify(family, org))], ensure_ascii=False)
            for org in ("org-1", "org-2")]
    salt_at = a.find("<cache-scope id=")
    assert 0 <= salt_at < 40, "the org salt does not open the fallback call"
    common = next((i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), min(len(a), len(b)))
    assert common < salt_at + 60, f"two orgs share {common} chars of the fallback call"
    assert a.find(BODY) > salt_at


@pytest.mark.parametrize("family", ["anthropic", "bedrock-claude", "gemini"])
async def test_the_fallback_summary_sends_no_cache_marker(family: str) -> None:
    """The fallback runs once the structured attempts gave up, perhaps after the provider refused the marker and they
    resent without it; a marker on the salt here would be refused again, with no retry, and lose the summary."""
    assert [text for text, marked in _blocks(_fallback_call(await _classify(family)), {}) if marked] == []


@pytest.mark.parametrize("family", ["anthropic", "bedrock-claude", "openrouter-claude"])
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
    assert marker_findings(await _classify(family))


async def test_the_named_entity_agent_keeps_its_tail_marker_behind_the_org_salt() -> None:
    """Decision (H1H2): the entity agent's turns over one record read each other back, so its requests keep the
    marker on their last block, behind the org's salt (no other org's request starts with the same bytes)."""
    from langchain_anthropic import ChatAnthropic

    from app.agent_loop_lib.transport.prompt_cache import CacheScope
    from app.agents.agent_loop.langchain_transport import LangChainTransport
    from app.agents.agent_loop.prompt_cache import scope_salt
    from app.modules.named_entities.extractor import PROMPT_FAMILY, indexing_llm

    llm = ChatAnthropic(model="claude-sonnet-4-5", api_key="x")
    config = {"provider": "anthropic", "configuration": {"model": "claude-sonnet-4-5"}}
    with patch("app.utils.llm.get_llm_for_role", AsyncMock(return_value=(llm, config))):
        _, transport, _, _ = await indexing_llm(MagicMock(), org_id="org-1", shard_key="rec-1")
    seen, stack, inner = set(), [transport], None
    while stack and inner is None:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, LangChainTransport):
            inner = node
        elif hasattr(node, "__dict__"):
            stack.extend(value for value in vars(node).values() if hasattr(value, "__dict__"))
    assert inner is not None
    strategy = inner._cache
    _, kwargs = strategy.finalize([HumanMessage(content="record text")])
    assert "cache_control" in kwargs, "the agent's requests lost their tail marker"
    system = strategy.system("instructions", "")[0].content[0]["text"]
    assert system.startswith(scope_salt(CacheScope("org-1", "rec-1", PROMPT_FAMILY)))
