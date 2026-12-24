"""One person's provider prompt cache is never another's.

Two people of the same org, without user info in the prompt, asking the same question over the same records and
history, send requests whose bytes are the same nearly everywhere. A provider serves a cached prefix to any request
that repeats it, and its usage report and latency show the hit. So the cache key names the person, and the request
carries bytes of that person's own before any part a cache can match that holds the question, a record or history.

The chat turns run through the real ``/chat/stream`` route (``tests/support/chat_turn_rig.py``) with a model that
records the request its LangChain client would send. The direct SDK arm is checked against a recording endpoint.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.responses import StreamingResponse
from langchain_anthropic import ChatAnthropic
from langchain_aws import ChatBedrockConverse
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_openai import ChatOpenAI

from app.agent_loop_lib.core.messages import UserMessage
from app.agent_loop_lib.transport.prompt_cache import (
    CacheScope,
    PromptCacheSettings,
    openai_cache_plan,
)
from app.agents.agent_loop.direct_transport import build_direct_transport
from app.agents.agent_loop.prompt_cache import cache_strategy_for, scope_salt
from tests.support.chat_turn_rig import run_turn
from tests.support.loop_caller import loop_caller_verified  # noqa: F401 - fixture

try:  # a chat route that reads the caller's person record has this fixture
    from tests.support.loop_caller import chat_caller_on_record
except ImportError:  # pragma: no cover - the route reads none

    @pytest.fixture
    def chat_caller_on_record() -> None:
        return None


pytestmark = pytest.mark.usefixtures("loop_caller_verified", "chat_caller_on_record", "_no_sandbox")

QUESTION = "Which exceptions to the hiring policy were granted, and who signed them off?"
RECORD_TEXT = "Hiring exception granted to the Lisbon office, signed off by the regional controller."
HISTORY_QUESTION = "Which offices follow the hiring policy?"
HISTORY_ANSWER = "Every regional office follows it, with exceptions listed in the register."
SENSITIVE = (QUESTION, RECORD_TEXT, HISTORY_QUESTION, HISTORY_ANSWER)
DOCS = {"vr-hiring": (RECORD_TEXT + " ") * 6}
TWINS = ("user-twin-a", "user-twin-b")
_MARKER_KEYS = ("cache_control", "cachePoint", "prompt_cache_breakpoint")


@pytest.fixture
def _no_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SANDBOX_MODE", raising=False)
    monkeypatch.delenv("PIPESHUB_PROMPT_CACHE_RETENTION", raising=False)


class _Recording:
    """Records the request body the LangChain client would send, then answers without a tool call."""

    def _answer(self, messages: Any, stop: Any, kwargs: dict[str, Any]) -> AIMessage:  # noqa: ANN401
        self.payloads.append(json.loads(json.dumps(self._payload(messages, stop, kwargs), default=str)))
        return AIMessage(content="The regional controller signed them off.")

    def _payload(self, messages: Any, stop: Any, kwargs: dict[str, Any]) -> dict[str, Any]:  # noqa: ANN401
        payload = self._get_request_payload(messages, stop=stop, **kwargs)
        payload.pop("stream", None)
        payload.pop("stream_options", None)
        return payload

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self._answer(messages, stop, kwargs))])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return self._generate(messages, stop, run_manager, **kwargs)

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):  # noqa: ANN202
        yield ChatGenerationChunk(message=AIMessageChunk(content=self._answer(messages, stop, kwargs).content))

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):  # noqa: ANN202
        for chunk in self._stream(messages, stop, run_manager, **kwargs):
            yield chunk


class _RecordingAnthropic(_Recording, ChatAnthropic):
    payloads: list[dict[str, Any]] = []


class _RecordingOpenAI(_Recording, ChatOpenAI):
    payloads: list[dict[str, Any]] = []


class _RecordingBedrock(_Recording, ChatBedrockConverse):
    payloads: list[dict[str, Any]] = []

    def _payload(self, messages: Any, stop: Any, kwargs: dict[str, Any]) -> dict[str, Any]:  # noqa: ANN401
        from langchain_aws.chat_models.bedrock_converse import _messages_to_bedrock

        converse_messages, system = _messages_to_bedrock(messages)
        return {"tools": kwargs.get("tools"), "system": system, "messages": converse_messages}


class _RecordingGemini(_Recording, ChatGoogleGenerativeAI):
    """Gemini takes no cache parameter and caches prefixes on its own: compared at the message level."""

    payloads: list[dict[str, Any]] = []

    def _payload(self, messages: Any, stop: Any, kwargs: dict[str, Any]) -> dict[str, Any]:  # noqa: ANN401
        return {"tools": kwargs.get("tools"), "messages": [{"type": m.type, "content": m.content} for m in messages]}


# Providers that cache a repeated prefix with no marker in the request.
IMPLICIT_PREFIX = frozenset({"openai", "openai-breakpoints", "gemini"})


def _model(provider: str) -> Any:  # noqa: ANN401
    if provider == "anthropic":
        # No base URL: Anthropic's own API, which takes the top-level marker that covers the whole request.
        model: Any = _RecordingAnthropic(model="claude-sonnet-4-5", api_key="offline", max_retries=0)
    elif provider == "openai-breakpoints":
        model = _RecordingOpenAI(model="gpt-5.6", api_key="offline", max_retries=0, use_responses_api=False)
    elif provider == "bedrock":
        model = _RecordingBedrock(model="anthropic.claude-sonnet-4-5-20250929-v1:0", region_name="us-east-1")
    elif provider == "gemini":
        model = _RecordingGemini(model="gemini-2.5-pro", google_api_key="offline")
    else:
        model = _RecordingOpenAI(model="gpt-5.5", api_key="offline", max_retries=0, use_responses_api=False)
    type(model).payloads = []
    return model


async def _first_request(
    provider: str, user: str, *, relayed_for: str | None = None, org: str = "org-1",
) -> dict[str, Any]:
    """The first model request of a chat turn. ``relayed_for``: the turn comes from a service caller (a chat bot
    signed in as a service account) that names the person it relays, as the agent route hands an assistant turn to
    the chat stream (``agent.assistant_as_quick_search``)."""
    model = _model(provider)
    body = {
        "query": QUESTION, "chatMode": "internal_search", "conversationId": "conv-twin",
        "previousConversations": [
            {"role": "user_query", "content": HISTORY_QUESTION}, {"role": "bot_response", "content": HISTORY_ANSWER},
        ],
        "currentTime": "2026-12-17T11:11:11.111Z", "timezone": "Asia/Kolkata",
    }
    if relayed_for is not None:
        body["callerEmail"] = relayed_for
    await run_turn(
        model, DOCS, body, org=org, user=user, email=f"{user}@corp.example", query_string=b"sendUserInfo=false",
        handler=_as_service_caller if relayed_for is not None else None,
    )
    assert model.payloads, "the turn made no model call"
    return model.payloads[0]


async def _as_service_caller(request: Any, **services: Any) -> StreamingResponse:  # noqa: ANN401
    """The chat stream run for a service account, as the agent route runs the assistant's turn."""
    from app.api.routes.chatbot import ChatQuery, _generate_chat_stream_via_agent_loop

    request.state.user["isServiceAccount"] = True
    query = ChatQuery(**json.loads(await request.body()))
    return StreamingResponse(_generate_chat_stream_via_agent_loop(request=request, query_info=query, **services))


def _without_markers(node: Any) -> Any:  # noqa: ANN401
    if isinstance(node, dict):
        return {k: _without_markers(v) for k, v in node.items() if k not in _MARKER_KEYS}
    if isinstance(node, list):
        return [_without_markers(v) for v in node if not (isinstance(v, dict) and "cachePoint" in v)]
    return node


def _has_marker(node: Any) -> bool:  # noqa: ANN401
    if isinstance(node, dict):
        return any(k in node for k in _MARKER_KEYS) or any(_has_marker(v) for v in node.values())
    if isinstance(node, list):
        return any(_has_marker(v) for v in node)
    return False


def _wire_text(payload: dict[str, Any]) -> str:
    """The request in the order a provider caches it: tools, system, messages. Markers removed."""
    parts = [json.dumps(_without_markers(payload.get(name)), ensure_ascii=False) for name in ("tools", "system", "messages")]
    return "\x1e".join(parts)


def isolation_findings(a: dict[str, Any], b: dict[str, Any], *, implicit: bool = False) -> list[str]:
    """What lets one twin's request read the other's cache entry: the same cache key, or a cacheable prefix (a marker,
    or a provider that caches prefixes on its own: ``implicit``) that the twins share past the first question, record or
    history byte."""
    findings: list[str] = []
    key_a, key_b = a.get("prompt_cache_key"), b.get("prompt_cache_key")
    if key_a is not None and key_a == key_b:
        findings.append(f"same prompt_cache_key {key_a}")
    text_a, text_b = _wire_text(a), _wire_text(b)
    common = 0
    for x, y in zip(text_a, text_b, strict=False):
        if x != y:
            break
        common += 1
    found = [text_a.find(s) for s in (json.dumps(s, ensure_ascii=False)[1:-1] for s in SENSITIVE)]
    first = min((i for i in found if i >= 0), default=-1)
    assert first >= 0, "the request holds none of the question, records or history: the scenario is broken"
    cacheable = implicit or _has_marker(a) or key_a is not None
    if cacheable and common > first:
        findings.append(
            f"the twins share {common} bytes; the first question/record/history byte is at {first}: "
            f"…{text_a[max(0, first - 60):first + 40]!r}"
        )
    return findings


@pytest.mark.timeout(120)
@pytest.mark.parametrize("provider", ["anthropic", "openai", "openai-breakpoints", "bedrock", "gemini"])
async def test_twins_in_one_org_never_share_a_cache_entry(provider: str) -> None:
    a, b = [await _first_request(provider, user) for user in TWINS]
    assert isolation_findings(a, b, implicit=provider in IMPLICIT_PREFIX) == []
    if provider == "openai":
        assert a["prompt_cache_key"] != b["prompt_cache_key"]


@pytest.mark.timeout(120)
@pytest.mark.parametrize("provider", ["anthropic", "gemini"])
async def test_two_orgs_never_share_a_cache_entry(provider: str) -> None:
    """Orgs on one provider key (a shared deployment of a model): the same person id in two orgs is two principals."""
    a, b = [await _first_request(provider, TWINS[0], org=org) for org in ("org-1", "org-2")]
    assert isolation_findings(a, b, implicit=provider in IMPLICIT_PREFIX) == []


@pytest.mark.timeout(120)
async def test_the_same_person_still_hits_their_own_cache() -> None:
    """The salt is the person's, not the request's: the same person asking again sends the same prefix and key."""
    first, again = [await _first_request("openai", TWINS[0]) for _ in range(2)]
    assert first["prompt_cache_key"] == again["prompt_cache_key"]
    assert _wire_text(first) == _wire_text(again)


@pytest.mark.timeout(120)
async def test_mutant_scope_without_the_person_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    """Negative control: the scope the chat factory builds, with the person dropped (an org-wide cache), fails both checks."""
    def org_wide(org_id: str, shard_key: str | None = None, family: str = "", principal_id: str = "") -> CacheScope:
        return CacheScope(org_id, shard_key, family)

    monkeypatch.setattr("app.agents.agent_loop.factory.CacheScope", org_wide)
    a, b = [await _first_request("openai", user) for user in TWINS]
    findings = isolation_findings(a, b)
    assert any("same prompt_cache_key" in f for f in findings)
    assert any("share" in f for f in findings)


@pytest.mark.timeout(120)
@pytest.mark.parametrize("provider", ["anthropic", "openai", "bedrock", "gemini"])
async def test_mutant_without_the_salt_is_caught(provider: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Negative control: a different key alone does not pass. With no salt in the prompt the bytes are shared."""
    monkeypatch.setattr("app.agents.agent_loop.prompt_cache.registry.scope_salt", lambda _scope: "")
    a, b = [await _first_request(provider, user) for user in TWINS]
    assert any("share" in f for f in isolation_findings(a, b, implicit=provider in IMPLICIT_PREFIX))


BOT = "bot-service-account"
RELAYED = ("ana@corp.example", "ben@corp.example")


@pytest.mark.timeout(120)
async def test_people_relayed_by_a_bot_to_the_chat_stream_never_share_a_cache_entry() -> None:
    a, b = [await _first_request("openai", BOT, relayed_for=email) for email in RELAYED]
    assert isolation_findings(a, b) == []


@pytest.mark.timeout(120)
async def test_mutant_chat_stream_keyed_by_the_service_account_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    """Negative control: keyed by the account the bot signs in as, the people it relays share one cache."""
    monkeypatch.setattr(
        "app.api.routes.chatbot.cache_principal", lambda user, _email=None: f"user:{user.get('userId')}",
    )
    a, b = [await _first_request("openai", BOT, relayed_for=email) for email in RELAYED]
    findings = isolation_findings(a, b)
    assert any("same prompt_cache_key" in f for f in findings)
    assert any("share" in f for f in findings)


def test_the_salt_is_per_person_and_keyed() -> None:
    one, other = CacheScope("org-1", "c", principal_id="user:a"), CacheScope("org-1", "c", principal_id="user:b")
    assert scope_salt(one) != scope_salt(other)
    assert scope_salt(one) == scope_salt(CacheScope("org-1", "another conversation", principal_id="user:a"))
    assert scope_salt(one) != scope_salt(CacheScope("org-2", "c", principal_id="user:a"))
    # Neither id is readable from it.
    assert "user:a" not in scope_salt(one) and "org-1" not in scope_salt(one)
    # A scope for a fixed prompt (indexing) is the org's; one that names neither (a caller that sets its own key) has none.
    assert scope_salt(CacheScope("org-1", "rec", "family")) == scope_salt(CacheScope("org-1", "other", "family"))
    assert scope_salt(CacheScope("org-1")) == ""


def test_no_strategy_caches_without_the_deployment_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail closed: a salt that cannot be derived means no cache parameter at all, never an unsalted one."""
    from app.ai_mode import cache_params

    cache_params.reset_for_tests()
    monkeypatch.setattr("app.utils.encryption.secret_key_ring.deployment_ring", lambda: None)
    llm = ChatAnthropic(model="claude-sonnet-4-5", api_key="offline")
    try:
        strategies = [cache_strategy_for(
            llm, settings=PromptCacheSettings(), scope=CacheScope("org-1", "c", principal_id="user:a"),
        ) for _ in range(2)]
        assert [s.name for s in strategies] == ["none", "none"]
        # Still salted, at random: a provider that caches prefixes on its own shares no prefix between two requests.
        first, second = (_system_text(s) for s in strategies)
        assert first.startswith("<cache-scope id=") and second.startswith("<cache-scope id=") and first != second
    finally:
        cache_params.reset_for_tests()


def test_no_strategy_caches_with_an_unusable_deployment_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """A key ring that refuses its secret (too weak for a hardened install) is no salt either: no cache parameter,
    and the model call is not failed by it."""
    from app.ai_mode import cache_params
    from harness_core.security.derived_keys import SecretKeyRingError

    def refuse() -> None:
        raise SecretKeyRingError("SECRET_KEY is too weak")

    cache_params.reset_for_tests()
    monkeypatch.setattr("app.utils.encryption.secret_key_ring.deployment_ring", refuse)
    try:
        for llm in (ChatAnthropic(model="claude-sonnet-4-5", api_key="offline"),
                    ChatGoogleGenerativeAI(model="gemini-2.5-pro", google_api_key="offline")):
            strategy = cache_strategy_for(llm, settings=PromptCacheSettings(), scope=SCOPE_A)
            assert strategy.name == "none" and _system_text(strategy).startswith("<cache-scope id=")
        direct = build_direct_transport(
            ChatAnthropic(model="claude-sonnet-4-5", api_key="x"), model_name="claude-sonnet-4-5",
            cache_settings=PromptCacheSettings(), cache_scope=SCOPE_A,
        )
        assert direct._breakpoint is None and direct._cache_salt.startswith("<cache-scope id=")
    finally:
        cache_params.reset_for_tests()


SCOPE_A = CacheScope("org-1", "conv", principal_id="user:a")


def _system_text(strategy: Any) -> str:  # noqa: ANN401
    content = strategy.system("STABLE", "VOLATILE")[0].content
    return content if isinstance(content, str) else content[0]["text"]


def test_a_provider_sent_no_cache_parameter_still_gets_the_salt() -> None:
    """Gemini and OpenAI-compatible hosts that take no cache parameter cache prefixes on their own."""
    for llm in (
        ChatGoogleGenerativeAI(model="gemini-2.5-pro", google_api_key="offline"),
        ChatOpenAI(model="deepseek-chat", api_key="offline", base_url="https://api.deepseek.com/v1"),
        # An OpenAI-format host the cache policy has no plan for, and a Bedrock model without cache points.
        ChatOpenAI(model="served-model", api_key="offline", base_url="https://llm.corp.example/v1"),
        ChatBedrockConverse(model="meta.llama3-1-70b-instruct-v1:0", region_name="us-east-1"),
    ):
        strategy = cache_strategy_for(llm, settings=PromptCacheSettings(), scope=SCOPE_A)
        assert strategy.name == "none" and not strategy.sent_params
        assert _system_text(strategy).startswith(scope_salt(SCOPE_A))
    # With cache parameters switched off the provider still caches what it caches on its own.
    off = cache_strategy_for(
        ChatAnthropic(model="claude-sonnet-4-5", api_key="offline"), settings=PromptCacheSettings(enabled=False),
        scope=SCOPE_A,
    )
    assert _system_text(off).startswith(scope_salt(SCOPE_A))


def test_a_refused_key_keeps_the_salt() -> None:
    """Azure refusing ``prompt_cache_key`` leaves no cache parameter, and Azure still caches prefixes on its own."""
    from langchain_openai import AzureChatOpenAI

    from app.agent_loop_lib.transport.prompt_cache import REJECTED_CACHE_PARAMS
    from app.agents.agent_loop.prompt_cache import forget_cache_params

    llm = AzureChatOpenAI(azure_endpoint="https://corp.openai.azure.com", azure_deployment="gpt-4.1",
                          model="gpt-4.1", api_key="offline", api_version="2024-06-01")
    REJECTED_CACHE_PARAMS.clear()
    try:
        before = cache_strategy_for(llm, model_name="gpt-4.1", settings=PromptCacheSettings(), scope=SCOPE_A)
        assert before.name == "openai" and _system_text(before).startswith(scope_salt(SCOPE_A))
        forget_cache_params(llm, "gpt-4.1", params=frozenset({"prompt_cache_key"}))
        after = cache_strategy_for(llm, model_name="gpt-4.1", settings=PromptCacheSettings(), scope=SCOPE_A)
        assert not after.sent_params and _system_text(after).startswith(scope_salt(SCOPE_A))
        # The same refusal met in the middle of a run (``LangChainTransport`` narrows its strategy).
        assert _system_text(before.without(frozenset({"prompt_cache_key"}))).startswith(scope_salt(SCOPE_A))
        assert _system_text(before.without(frozenset({"*"}))).startswith(scope_salt(SCOPE_A))
    finally:
        REJECTED_CACHE_PARAMS.clear()
    plan = openai_cache_plan(model="gpt-5.5", base_url=None, settings=PromptCacheSettings(), scope=SCOPE_A,
                             salt=scope_salt(SCOPE_A))
    assert plan is not None and plan.without(frozenset({"*"})).salt == scope_salt(SCOPE_A)


@pytest.mark.parametrize("refused", ["cache_control", "cachepoint", "*"])
def test_a_refused_marker_keeps_the_salt(refused: str) -> None:
    """Anthropic and Bedrock drop every marker together once one is refused; the salt is not a marker and stays."""
    for llm in (
        ChatAnthropic(model="claude-sonnet-4-5", api_key="offline"),
        ChatBedrockConverse(model="anthropic.claude-sonnet-4-5-20250929-v1:0", region_name="us-east-1"),
    ):
        strategy = cache_strategy_for(llm, settings=PromptCacheSettings(), scope=SCOPE_A)
        narrowed = strategy.without(frozenset({refused}))
        assert _system_text(narrowed).startswith(scope_salt(SCOPE_A)), (type(llm).__name__, refused)


def test_a_local_model_server_keeps_its_own_salts(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Private mode's local server is salted per conversation and org on its own wire (``ai_mode.cache_params``):
    no second salt there, so the stable block the org declared stays shared between its conversations."""
    llm = ChatOpenAI(model="local", api_key="offline", base_url="http://127.0.0.1:8080/v1")
    monkeypatch.setattr("app.ai_mode.local_wire.local_runtime_async_client", lambda _model: object())
    strategy = cache_strategy_for(llm, settings=PromptCacheSettings(), scope=SCOPE_A)
    assert _system_text(strategy).startswith("STABLE")


class TestDirectTransports:
    """The direct SDK arm (``PIPESHUB_AGENT_TRANSPORT=direct``) carries the same salt as the LangChain arm."""

    async def test_anthropic_puts_the_salt_before_every_marked_block(
        self, endpoint: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
    ) -> None:
        # The direct transport builds its own SDK client, which reads the host from the environment.
        monkeypatch.setenv("ANTHROPIC_BASE_URL", endpoint.url)
        bodies = []
        for principal in ("user:a", "user:b"):
            llm = ChatAnthropic(model="claude-sonnet-4-5", api_key="test", max_retries=0, max_tokens=256)
            transport = build_direct_transport(
                llm, model_name="claude-sonnet-4-5", cache_settings=PromptCacheSettings(),
                cache_scope=CacheScope("org-1", "conv", principal_id=principal),
            )
            await transport.complete(
                [UserMessage(content=QUESTION)], system_blocks=["Stable instructions.", RECORD_TEXT],
            )
            bodies.append(endpoint.last)
        a, b = bodies
        assert a["system"][0]["text"].startswith(scope_salt(CacheScope("org-1", principal_id="user:a")))
        assert _has_marker(a["system"]) and _has_marker(a["messages"])
        assert isolation_findings(a, b) == []

    def test_openai_plan_carries_the_salt(self) -> None:
        llm = ChatOpenAI(model="gpt-5.5", api_key="test", max_retries=0)
        scope = CacheScope("org-1", "conv", principal_id="user:a")
        transport = build_direct_transport(
            llm, model_name="gpt-5.5", cache_settings=PromptCacheSettings(), cache_scope=scope,
        )
        assert transport._cache_plan.salt == scope_salt(scope)

    async def test_openai_sends_the_salt_first(self, endpoint: Any) -> None:  # noqa: ANN401
        from app.agent_loop_lib.transport.openai import OpenAITransport

        scope = CacheScope("org-1", "conv", principal_id="user:a")
        plan = openai_cache_plan(model="gpt-5.6", base_url=None, settings=PromptCacheSettings(), scope=scope,
                                 salt=scope_salt(scope))
        transport = OpenAITransport(api_key="test", model="gpt-5.6", base_url=endpoint.url, cache_plan=plan)
        await transport.complete([UserMessage(content=QUESTION)], system_blocks=["Stable.", RECORD_TEXT])
        system = endpoint.last["messages"][0]
        text = system["content"] if isinstance(system["content"], str) else system["content"][0]["text"]
        assert text.startswith(scope_salt(scope))

    def test_without_the_secret_the_direct_arm_sends_no_cache_parameter(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.ai_mode import cache_params

        cache_params.reset_for_tests()
        monkeypatch.setattr("app.utils.encryption.secret_key_ring.deployment_ring", lambda: None)
        try:
            anthropic = build_direct_transport(
                ChatAnthropic(model="claude-sonnet-4-5", api_key="x"), model_name="claude-sonnet-4-5",
                cache_settings=PromptCacheSettings(), cache_scope=SCOPE_A,
            )
            assert anthropic._breakpoint is None
            openai = build_direct_transport(
                ChatOpenAI(model="gpt-5.6", api_key="x"), model_name="gpt-5.6",
                cache_settings=PromptCacheSettings(), cache_scope=SCOPE_A,
            )
            assert not openai._cache_plan.kwargs and not openai._cache_plan.breakpoint
            gemini = build_direct_transport(
                ChatGoogleGenerativeAI(model="gemini-2.5-pro", google_api_key="x"), model_name="gemini-2.5-pro",
                cache_settings=PromptCacheSettings(), cache_scope=SCOPE_A,
            )
            # No cache parameter, but still a salt, random per transport: the hosts cache prefixes on their own.
            again = build_direct_transport(
                ChatGoogleGenerativeAI(model="gemini-2.5-pro", google_api_key="x"), model_name="gemini-2.5-pro",
                cache_settings=PromptCacheSettings(), cache_scope=SCOPE_A,
            )
            salts = [anthropic._cache_salt, openai._cache_plan.salt,
                     gemini._build_config(None, None, ["Stable."]).system_instruction,
                     again._build_config(None, None, ["Stable."]).system_instruction]
            assert all(s.startswith("<cache-scope id=") for s in salts), salts
            assert len({s.split("/>")[0] for s in salts}) == 4, salts
        finally:
            cache_params.reset_for_tests()

    @pytest.mark.parametrize("blocks", [["Stable.", "Volatile."], None])
    def test_the_salt_opens_an_unmarked_openai_system_prompt(self, blocks: list[str] | None) -> None:
        from harness_core.models.transports.openai import _system_parts

        salt = scope_salt(SCOPE_A)
        system = "Stable.\n\nVolatile." if blocks is None else None
        parts = _system_parts(system, blocks, mark_stable=False, salt=salt)
        assert parts and parts[0][0].startswith(salt), parts

    def test_a_host_sent_no_cache_parameter_gets_the_salt(self) -> None:
        deepseek = build_direct_transport(
            ChatOpenAI(model="deepseek-chat", api_key="x", base_url="https://api.deepseek.com/v1"),
            model_name="deepseek-chat", cache_settings=PromptCacheSettings(), cache_scope=SCOPE_A,
        )
        assert deepseek._cache_plan.salt == scope_salt(SCOPE_A) and not deepseek._cache_plan.sent_params
        gemini = build_direct_transport(
            ChatGoogleGenerativeAI(model="gemini-2.5-pro", google_api_key="x"), model_name="gemini-2.5-pro",
            cache_settings=PromptCacheSettings(), cache_scope=SCOPE_A,
        )
        config = gemini._build_config(None, None, ["Stable.", RECORD_TEXT])
        assert config.system_instruction.startswith(scope_salt(SCOPE_A))
