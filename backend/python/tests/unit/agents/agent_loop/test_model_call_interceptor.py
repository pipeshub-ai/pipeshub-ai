"""`ModelCallInterceptor` (`app/agents/agent_loop/model_call_interceptor.py`): the decorator, the canonical form, record/replay."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from app.agent_loop_lib.core.messages import AssistantMessage, TextPart, ToolCall, UserMessage
from app.agent_loop_lib.core.responses import ModelResponse, StopReason, StructuredResponse, TokenUsage
from app.agent_loop_lib.core.streaming import StreamCompleteEvent, TextDeltaEvent, ToolCallDeltaEvent
from app.agent_loop_lib.core.tool_schema import ToolSchema
from app.agents.agent_loop.model_call_interceptor import (
    NO_INTERCEPTOR,
    InterceptingTransport,
    InterceptorRefusal,
    ModelCall,
    RecordReplayInterceptor,
    RunFacts,
    call_digest,
    canonical_json,
    current_model_call_interceptor,
    model_fingerprint,
    text_response,
    using_model_call_interceptor,
    with_model_call_interceptor,
)

if TYPE_CHECKING:
    from pathlib import Path


class _Provider:
    """A provider that records what it was asked and answers with usage."""

    provider = "fake"
    model_name = "fake-1"
    accepts_output_limit = True

    def __init__(self) -> None:
        self.asked = 0

    async def stream(self, messages, tools=None, *a, **k):  # noqa: ANN001, ANN002, ANN003, ANN201
        self.asked += 1
        yield TextDeltaEvent(delta="fresh")
        yield StreamCompleteEvent(response=ModelResponse(
            message=AssistantMessage(content=[TextPart(text="fresh")]), usage=TokenUsage(input_tokens=7, output_tokens=2),
        ))

    async def complete(self, messages, *a, **k):  # noqa: ANN001, ANN002, ANN003, ANN201
        self.asked += 1
        return text_response("fresh")

    async def complete_structured(self, messages, schema, *a, **k):  # noqa: ANN001, ANN002, ANN003, ANN201
        self.asked += 1
        return StructuredResponse(data={"ok": True})


def _msgs(text: str = "q") -> list:
    return [UserMessage(content=text)]


async def _events(transport, messages=None):  # noqa: ANN001, ANN202
    return [e async for e in transport.stream(messages or _msgs())]


class _Spy:
    def __init__(self, answer=None) -> None:  # noqa: ANN001
        self.answer, self.calls, self.seen, self.ended = answer, [], [], []

    async def intercept(self, call):  # noqa: ANN001, ANN201
        self.calls.append(call)
        return self.answer

    async def observe(self, call, response) -> None:  # noqa: ANN001
        self.seen.append((call, response))

    async def on_run_end(self, facts: RunFacts) -> None:
        self.ended.append(facts)


# with no interceptor installed nothing changes
class TestNoInterceptorIsNoChange:
    def test_default_is_the_no_op_and_wraps_nothing(self) -> None:
        assert current_model_call_interceptor() is NO_INTERCEPTOR
        factory = _Provider
        assert with_model_call_interceptor(factory, "fp") is factory

    async def test_no_op_answers_nothing_and_observes_nothing(self) -> None:
        call = ModelCall(kind="stream", messages=_msgs())
        assert await NO_INTERCEPTOR.intercept(call) is None
        assert await NO_INTERCEPTOR.observe(call, text_response("x")) is None
        assert await NO_INTERCEPTOR.on_run_end(RunFacts(success=True)) is None

    async def test_installed_interceptor_that_declines_leaves_the_stream_byte_identical(self) -> None:
        bare = await _events(_Provider())
        spy = _Spy(None)
        wrapped = await _events(InterceptingTransport(_Provider(), spy, "fp"))
        assert [e.model_dump() for e in wrapped] == [e.model_dump() for e in bare]
        assert len(spy.calls) == 1
        assert spy.seen[0][1].usage.input_tokens == 7

    async def test_a_failing_interceptor_does_not_cost_the_call(self) -> None:
        class Broken(_Spy):
            async def intercept(self, call):  # noqa: ANN001, ANN201
                raise RuntimeError("boom")

            async def observe(self, call, response) -> None:  # noqa: ANN001
                raise RuntimeError("boom")

        provider = _Provider()
        events = await _events(InterceptingTransport(provider, Broken(), "fp"))
        assert provider.asked == 1
        assert isinstance(events[-1], StreamCompleteEvent)

    def test_installed_interceptor_is_scoped_to_its_context(self) -> None:
        spy = _Spy()
        with using_model_call_interceptor(spy):
            assert current_model_call_interceptor() is spy
            assert with_model_call_interceptor(_Provider, "fp") is not _Provider
        assert current_model_call_interceptor() is NO_INTERCEPTOR


class TestServedCallsAreUsageRows:
    async def test_a_served_call_is_reported_with_the_interceptors_label_and_the_usage_it_carries(self) -> None:
        rows: list = []
        spy = _Spy(ModelResponse(message=AssistantMessage(content=[TextPart(text="stored")]), usage=TokenUsage()))
        spy.served_usage_source = "replayed:served"
        provider = _Provider()
        await _events(InterceptingTransport(provider, spy, "fp", lambda source, usage, **kw: rows.append((source, usage, kw))))
        assert provider.asked == 0
        assert rows == [("replayed:served", TokenUsage(), {"served": True})], "the flag is said, not read from the name"

    async def test_an_interceptor_without_a_label_is_reported_under_a_default_one(self) -> None:
        rows: list = []
        await _events(InterceptingTransport(_Provider(), _Spy(text_response("stored")), "fp", lambda source, usage, **kw: rows.append(source)))
        assert rows == ["interceptor:served"]

    async def test_a_call_that_reaches_the_provider_is_not_reported_here(self) -> None:
        rows: list = []
        await _events(InterceptingTransport(_Provider(), _Spy(None), "fp", lambda source, usage, **kw: rows.append(source)))
        assert rows == []

    async def test_a_failing_report_never_costs_the_answer(self) -> None:
        def boom(source: str, usage: TokenUsage, **kw: object) -> None:
            raise RuntimeError("ledger gone")

        events = await _events(InterceptingTransport(_Provider(), _Spy(text_response("stored")), "fp", boom))
        assert isinstance(events[-1], StreamCompleteEvent)

    def test_the_factory_hands_the_sink_to_each_transport(self) -> None:
        rows: list = []
        spy = _Spy(None)
        with using_model_call_interceptor(spy):
            transport = with_model_call_interceptor(_Provider, "fp", lambda source, usage, **kw: rows.append(source))()
        assert isinstance(transport, InterceptingTransport)

    async def test_the_transports_own_model_name_reaches_the_call_but_not_its_bytes(self) -> None:
        spy = _Spy(None)
        await _events(InterceptingTransport(_Provider(), spy, "fp"))
        call = spy.calls[0]
        assert call.model_name == "fake-1"
        assert "fake-1" not in canonical_json(call)


class TestServing:
    async def test_a_hit_is_a_normally_ending_stream_with_no_usage_and_no_provider_call(self) -> None:
        answer = ModelResponse(
            message=AssistantMessage(content=[TextPart(text="stored")]), usage=TokenUsage(input_tokens=99, output_tokens=9),
        )
        provider = _Provider()
        events = await _events(InterceptingTransport(provider, _Spy(answer), "fp"))
        assert provider.asked == 0
        assert [type(e) for e in events] == [TextDeltaEvent, StreamCompleteEvent]
        # The interceptor decides the usage it hands back; this one gave 99 and the decorator does not rewrite it.
        assert events[-1].response.stop_reason is StopReason.END_TURN

    async def test_tool_calls_replay_as_deltas_then_completion(self) -> None:
        answer = text_response("", stop=StopReason.TOOL_USE, tool_calls=[ToolCall(id="c1", name="final_answer", arguments={"a": 1})])
        events = await _events(InterceptingTransport(_Provider(), _Spy(answer), "fp"))
        assert isinstance(events[0], ToolCallDeltaEvent)
        assert json.loads(events[0].arguments_delta) == {"a": 1}
        assert isinstance(events[-1], StreamCompleteEvent)

    async def test_complete_and_structured_are_offered_too(self) -> None:
        spy = _Spy(None)
        t = InterceptingTransport(_Provider(), spy, "fp")
        await t.complete(_msgs())
        await t.complete_structured(_msgs(), {"type": "object"})
        assert [c.kind for c in spy.calls] == ["complete", "structured"]

    async def test_a_structured_call_only_takes_a_structured_answer(self) -> None:
        provider = _Provider()
        t = InterceptingTransport(provider, _Spy(text_response("wrong shape")), "fp")
        out = await t.complete_structured(_msgs(), {"type": "object"})
        assert provider.asked == 1
        assert out.data == {"ok": True}


# the canonical form of a call
class TestCanonicalForm:
    def _call(self, **kw):  # noqa: ANN003, ANN202
        return ModelCall(kind="stream", messages=kw.pop("messages", _msgs()), fingerprint="fp", **kw)

    def test_sorts_object_keys_only(self) -> None:
        a = ModelCall(kind="stream", messages=_msgs(), tools=[ToolSchema(name="t", description="d", input_schema={"b": 1, "a": 2})])
        b = ModelCall(kind="stream", messages=_msgs(), tools=[ToolSchema(name="t", description="d", input_schema={"a": 2, "b": 1})])
        assert canonical_json(a) == canonical_json(b)

    def test_list_order_is_kept(self) -> None:
        t1, t2 = (ToolSchema(name=n, description="d", input_schema={}) for n in "ab")
        assert call_digest(self._call(tools=[t1, t2])) != call_digest(self._call(tools=[t2, t1]))

    def test_text_is_never_normalised(self) -> None:
        assert call_digest(self._call(messages=_msgs("a b"))) != call_digest(self._call(messages=_msgs("a  b")))
        assert call_digest(self._call(messages=_msgs("ab"))) != call_digest(self._call(messages=_msgs("a​b")))

    def test_every_per_call_argument_is_part_of_the_digest(self) -> None:
        base = call_digest(self._call())
        for change in ({"system": "s"}, {"system_blocks": ["s"]}, {"model": "m"}, {"thinking_budget": 1}, {"effort": "low"},
                       {"tool_choice": "none"}, {"max_output_tokens": 5}):
            assert call_digest(self._call(**change)) != base, change

    def test_fingerprint_follows_the_model_configuration_and_never_includes_credentials(self) -> None:
        class Llm:
            temperature = 0.2
            openai_api_key = "sk-secret"  # not a fingerprint attribute

        a = model_fingerprint(Llm(), arm="langchain", model_name="m")
        Llm.temperature = 0.9
        assert model_fingerprint(Llm(), arm="langchain", model_name="m") != a
        assert model_fingerprint(Llm(), arm="direct", model_name="m") != model_fingerprint(Llm(), arm="langchain", model_name="m")
        Llm.temperature = 0.2
        assert a == model_fingerprint(Llm(), arm="langchain", model_name="m")
        Llm.openai_api_key = "sk-other"
        assert a == model_fingerprint(Llm(), arm="langchain", model_name="m")


# OSS value: deterministic chat tests
class TestRecordReplay:
    async def test_replay_answers_from_the_recording_with_no_provider_and_no_usage(self, tmp_path: Path) -> None:
        path = tmp_path / "rec.json"
        rec = RecordReplayInterceptor(path, mode="record")
        recorded = await _events(InterceptingTransport(_Provider(), rec, "fp"))
        provider = _Provider()
        replayed = await _events(InterceptingTransport(provider, RecordReplayInterceptor(path, mode="replay"), "fp"))
        assert provider.asked == 0
        assert replayed[-1].response.message == recorded[-1].response.message
        assert replayed[-1].response.usage == TokenUsage()

    async def test_replay_of_a_call_that_was_not_recorded_fails_and_never_reaches_a_provider(self, tmp_path: Path) -> None:
        path = tmp_path / "rec.json"
        await _events(InterceptingTransport(_Provider(), RecordReplayInterceptor(path, mode="record"), "fp"))
        provider = _Provider()
        transport = InterceptingTransport(provider, RecordReplayInterceptor(path, mode="replay"), "fp")
        with pytest.raises(InterceptorRefusal):
            await _events(transport, _msgs("a question the recording never saw"))
        with pytest.raises(InterceptorRefusal):
            await transport.complete(_msgs("another"))
        with pytest.raises(InterceptorRefusal):
            await transport.complete_structured(_msgs("and another"), {"t": 1})
        assert provider.asked == 0

    async def test_structured_calls_replay_too(self, tmp_path: Path) -> None:
        path = tmp_path / "rec.json"
        await InterceptingTransport(_Provider(), RecordReplayInterceptor(path, mode="record"), "fp").complete_structured(_msgs(), {"t": 1})
        provider = _Provider()
        out = await InterceptingTransport(provider, RecordReplayInterceptor(path, mode="replay"), "fp").complete_structured(_msgs(), {"t": 1})
        assert provider.asked == 0
        assert out.data == {"ok": True}
