"""`PipesHubAgentFactory.create()` wraps the request's transports to report
into the request's `UsageLedger` for every request: the turn's end line sums
it, and only a request that opted in also gets the `run_usage` frame."""

from __future__ import annotations

import pytest

from app.agents.agent_loop.agent_call_events import principal_key
from app.agents.agent_loop.factory import PipesHubAgentFactory
from tests.unit.agents.adapter.conftest import FakeChatModel, make_context


@pytest.fixture(autouse=True)
def _skills_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    # Skills would await real graph calls on make_context's MagicMock provider.
    monkeypatch.setenv("PIPESHUB_ENABLE_SKILLS", "false")
    monkeypatch.delenv("OPIK_API_KEY", raising=False)
    monkeypatch.delenv("OPIK_URL_OVERRIDE", raising=False)


async def _runtime(*, include_retrieval_context: bool):  # noqa: ANN202
    context = make_context(llm=FakeChatModel(), include_retrieval_context=include_retrieval_context)
    _agent, runtime, _goal, _clarifying = await PipesHubAgentFactory().create(
        context, context.llm, "react", query="hello",
    )
    return context, runtime


class TestUsageLedgerWiring:
    async def test_the_request_transports_report_when_opted_in(self) -> None:
        from app.agents.agent_loop.usage_transport import UsageReportingTransport

        context, runtime = await _runtime(include_retrieval_context=True)

        for provider in runtime.transport_registry.providers():
            assert isinstance(runtime.transport_registry.resolve(provider), UsageReportingTransport)
        # The intent call ran inside create() on these transports.
        assert [s for s, _ in context.usage_ledger.entries] == ["single_shot:intent.parse_intent_and_route"]
        assert context.tool_state["usage_ledger"] is context.usage_ledger

    async def test_a_normal_request_is_accounted_too(self) -> None:
        from app.agents.agent_loop.usage_transport import UsageReportingTransport

        context, runtime = await _runtime(include_retrieval_context=False)

        for provider in runtime.transport_registry.providers():
            assert isinstance(runtime.transport_registry.resolve(provider), UsageReportingTransport)
        assert [s for s, _ in context.usage_ledger.entries] == ["single_shot:intent.parse_intent_and_route"]
        assert context.tool_state["usage_ledger"] is context.usage_ledger


class TestCacheMetricIds:
    """The request's transports carry what the prompt-cache metrics need: without them the chat path's gaps and its
    shared-prefix count go silently dead."""

    @pytest.mark.parametrize("history", [[], [{"role": "user_query", "content": "earlier"}]])
    async def test_the_request_transports_carry_the_conversation_and_the_person(self, history: list) -> None:
        context = make_context(llm=FakeChatModel(), conversation_id="conv-7", previous_conversations=history)
        _agent, runtime, _goal, _clarifying = await PipesHubAgentFactory().create(
            context, context.llm, "react", query="hello",
        )
        requests = set()
        for provider in runtime.transport_registry.providers():
            request = runtime.transport_registry.resolve(provider)._calls
            assert (request.conversation_id, request.principal_key, request.opening) == (
                "conv-7", principal_key("org-1", context.cache_principal_id or "user:user-1"), not history,
            )
            requests.add(id(request))
        # Both registrations (LangChain and the provider's SDK): a request whose main calls use both has one first call.
        assert len(requests) == 1
