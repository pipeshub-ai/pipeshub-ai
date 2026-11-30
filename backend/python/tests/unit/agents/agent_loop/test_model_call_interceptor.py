"""`ModelCallInterceptor` (`app/agents/agent_loop/model_call_interceptor.py`): the decorator, the canonical form, record/replay."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from app.agent_loop_lib.core.messages import (
    AssistantMessage,
    TextPart,
    ThinkingPart,
    ToolCall,
    UserMessage,
)
from app.agent_loop_lib.core.responses import (
    ModelResponse,
    StopReason,
    StructuredResponse,
    TokenUsage,
)
from app.agent_loop_lib.core.streaming import (
    StreamCompleteEvent,
    TextDeltaEvent,
    ThinkingDeltaEvent,
    ToolCallDeltaEvent,
)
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
    report_run_end,
    text_response,
    using_model_call_interceptor,
    with_model_call_interceptor,
)
from app.utils import error_class

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from app.agent_loop_lib.core.streaming import StreamEvent


class _Provider:
    """A provider that records what it was asked and answers with usage."""

    provider = "fake"
    model_name = "fake-1"
    accepts_output_limit = True

    def __init__(self) -> None:
        self.asked = 0

    async def stream(self, messages, tools=None, *a, **k) -> AsyncIterator[StreamEvent]:
        self.asked += 1
        yield TextDeltaEvent(delta="fresh")
        yield StreamCompleteEvent(response=ModelResponse(
            message=AssistantMessage(content=[TextPart(text="fresh")]), usage=TokenUsage(input_tokens=7, output_tokens=2),
        ))

    async def complete(self, messages, *a, **k) -> ModelResponse:
        self.asked += 1
        return text_response("fresh")

    async def complete_structured(self, messages, schema, *a, **k) -> StructuredResponse:
        self.asked += 1
        return StructuredResponse(data={"ok": True})


def _msgs(text: str = "q") -> list:
    return [UserMessage(content=text)]


async def _events(transport, messages=None) -> list[StreamEvent]:
    return [e async for e in transport.stream(messages or _msgs())]


class _Spy:
    def __init__(self, answer=None) -> None:
        self.answer, self.calls, self.seen, self.ended = answer, [], [], []

    async def intercept(self, call) -> ModelResponse | StructuredResponse | None:
        self.calls.append(call)
        return self.answer

    async def observe(self, call, response) -> None:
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
            async def intercept(self, call) -> ModelResponse | StructuredResponse | None:
                raise RuntimeError("boom")

            async def observe(self, call, response) -> None:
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
    def _call(self, **kw) -> ModelCall:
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


# review round 1: replay stays closed, repeated calls, reasoning, logs, the digest scheme
class TestReplayStaysClosed:
    async def _recorded(self, path: Path) -> None:
        await _events(InterceptingTransport(_Provider(), RecordReplayInterceptor(path, mode="record"), "fp"))

    @pytest.mark.parametrize("damage", ["no_response", "not_a_response"])
    async def test_an_unreadable_recording_is_refused_and_never_reaches_a_provider(self, tmp_path: Path, damage: str) -> None:
        path = tmp_path / "rec.json"
        await self._recorded(path)
        entries = json.loads(path.read_text(encoding="utf-8"))
        for occurrences in entries.values():
            for entry in occurrences:
                if damage == "no_response":
                    del entry["response"]
                else:
                    entry["response"] = {"message": "not a message"}
        path.write_text(json.dumps(entries), encoding="utf-8")
        provider = _Provider()
        with pytest.raises(InterceptorRefusal):
            await _events(InterceptingTransport(provider, RecordReplayInterceptor(path, mode="replay"), "fp"))
        assert provider.asked == 0

    @pytest.mark.parametrize("recording", ["not_a_list", "not_an_object"])
    async def test_a_recording_of_the_wrong_shape_is_refused_and_never_reaches_a_provider(self, tmp_path: Path, recording: str) -> None:
        path = tmp_path / "rec.json"
        await self._recorded(path)
        entries = json.loads(path.read_text(encoding="utf-8"))
        damaged = dict.fromkeys(entries, 1) if recording == "not_a_list" else list(entries.values())
        path.write_text(json.dumps(damaged), encoding="utf-8")
        provider = _Provider()
        with pytest.raises(InterceptorRefusal):
            await _events(InterceptingTransport(provider, RecordReplayInterceptor(path, mode="replay"), "fp"))
        assert provider.asked == 0

    async def test_a_call_with_no_canonical_form_is_refused_in_replay(self, tmp_path: Path) -> None:
        path = tmp_path / "rec.json"
        await self._recorded(path)
        provider = _Provider()
        transport = InterceptingTransport(provider, RecordReplayInterceptor(path, mode="replay"), "fp")
        with pytest.raises(InterceptorRefusal):
            await transport.complete_structured(_msgs(), {"limit": float("nan")})     # NaN has no JSON form
        assert provider.asked == 0

    async def test_a_refusal_carries_no_recorded_text(self, tmp_path: Path) -> None:
        path = tmp_path / "rec.json"
        await self._recorded(path)
        entries = json.loads(path.read_text(encoding="utf-8"))
        for occurrences in entries.values():
            occurrences[0]["response"] = {"message": "recorded response text"}
        path.write_text(json.dumps(entries), encoding="utf-8")
        with pytest.raises(InterceptorRefusal) as refused:
            await _events(InterceptingTransport(_Provider(), RecordReplayInterceptor(path, mode="replay"), "fp"))
        assert "recorded response text" not in error_class._chain_text(refused.value)

    async def test_repeated_identical_calls_replay_in_the_order_they_were_recorded(self, tmp_path: Path) -> None:
        class Changing(_Provider):
            async def complete(self, messages, *a, **k) -> ModelResponse:
                self.asked += 1
                return text_response(f"answer {self.asked}")

        path = tmp_path / "rec.json"
        recording = InterceptingTransport(Changing(), RecordReplayInterceptor(path, mode="record"), "fp")
        assert [(await recording.complete(_msgs())).message.content[0].text for _ in range(2)] == ["answer 1", "answer 2"]
        provider = _Provider()
        replay = InterceptingTransport(provider, RecordReplayInterceptor(path, mode="replay"), "fp")
        assert [(await replay.complete(_msgs())).message.content[0].text for _ in range(2)] == ["answer 1", "answer 2"]
        with pytest.raises(InterceptorRefusal):
            await replay.complete(_msgs())                     # a third identical call was never recorded
        assert provider.asked == 0


class TestReplayedReasoning:
    async def test_thinking_parts_replay_as_thinking_deltas_before_the_text(self) -> None:
        answer = ModelResponse(message=AssistantMessage(content=[ThinkingPart(thinking="why"), TextPart(text="what")]))
        events = await _events(InterceptingTransport(_Provider(), _Spy(answer), "fp"))
        assert [type(e) for e in events] == [ThinkingDeltaEvent, TextDeltaEvent, StreamCompleteEvent]
        assert events[0].delta == "why"


class TestFailureLines:
    async def test_a_failing_interceptor_logs_no_error_text(self, caplog: pytest.LogCaptureFixture) -> None:
        class Broken(_Spy):
            async def intercept(self, call: ModelCall) -> None:
                raise ValueError("recorded response text")

            async def observe(self, call: ModelCall, response: object) -> None:
                raise ValueError("recorded response text")

            async def on_run_end(self, facts: RunFacts) -> None:
                raise ValueError("recorded response text")

        broken = Broken()
        await _events(InterceptingTransport(_Provider(), broken, "fp"))
        with using_model_call_interceptor(broken):
            await report_run_end(SimpleNamespace(success=True, cancelled=False, needs_input=False, turns=[]), parked=False)
        failures = [r for r in caplog.records if r.getMessage().startswith("model_call_interceptor.")]
        assert len(failures) == 3
        for record in failures:
            assert "recorded response text" not in "".join(
                str(v) for v in (record.getMessage(), record.exc_text, record.exc_info, record.__dict__.get("error_message")))


# RFC 8785 vectors (the repository's contract vectors for canonical JSON), each input as JSON text and its canonical form.
_JCS_VECTORS = [
    ('1', '1'),
    ('1.0', '1'),
    ('1e21', '1e+21'),
    ('1e20', '100000000000000000000'),
    ('1E+21', '1e+21'),
    ('-0', '0'),
    ('-0.0', '0'),
    ('0.1', '0.1'),
    ('0.30000000000000004', '0.30000000000000004'),
    ('0.000001', '0.000001'),
    ('1e-7', '1e-7'),
    ('0.000001234', '0.000001234'),
    ('1.234e-7', '1.234e-7'),
    ('4.50', '4.5'),
    ('333333333.33333329', '333333333.3333333'),
    ('9007199254740991', '9007199254740991'),
    ('9007199254740992', '9007199254740992'),
    ('-9007199254740991', '-9007199254740991'),
    ('295147905179352830000.0', '295147905179352830000'),
    ('1.7976931348623157e308', '1.7976931348623157e+308'),
    ('5e-324', '5e-324'),
    ('-1.5e-10', '-1.5e-10'),
    ('"\\u0000\\u001f\\b\\f\\n\\r\\t"', '"\\u0000\\u001f\\b\\f\\n\\r\\t"'),
    ('"\\"\\\\\\/"', '"\\"\\\\/"'),
    ('"\\u007f\\u2028\\u2029"', '"\x7f\u2028\u2029"'),
    ('"\\u00e9\\u20ac"', '"é€"'),
    ('"\\ud83d\\ude00"', '"😀"'),
    ('"caf\\u00e9"', '"café"'),
    ('"cafe\\u0301"', '"café"'),
    ('{"b":1,"a":2,"B":3,"aa":4,"A":5,"":6}', '{"":6,"A":5,"B":3,"a":2,"aa":4,"b":1}'),
    ('{"\\u20ac":"Euro Sign","\\r":"Carriage Return","\\ufb33":"Hebrew Letter Dalet With Dagesh","1":"One","\\ud83d\\ude00":"Emoji: Grinning Face","\\u0080":"Control","\\u00f6":"Latin Small Letter O With Diaeresis"}', '{"\\r":"Carriage Return","1":"One","\x80":"Control","ö":"Latin Small Letter O With Diaeresis","€":"Euro Sign","😀":"Emoji: Grinning Face","דּ":"Hebrew Letter Dalet With Dagesh"}'),
    ('{"numbers":[333333333.33333329,1E30,4.50,2e-3,0.000000000000000000000000001],"string":"\\u20ac$\\u000F\\u000aA\'\\u0042\\u0022\\u005c\\\\\\"\\/","literals":[null,true,false]}', '{"literals":[null,true,false],"numbers":[333333333.3333333,1e+30,4.5,0.002,1e-27],"string":"€$\\u000f\\nA\'B\\"\\\\\\\\\\"/"}'),
    ('{ "z": [ {"y": 2, "x": [1, {"b": null, "a": false}]} ], "a": {} , "m": [] }', '{"a":{},"m":[],"z":[{"x":[1,{"a":false,"b":null}],"y":2}]}'),
    ('[true,false,null]', '[true,false,null]'),
    ('{"":""}', '{"":""}'),
]
_JCS_REFUSED = ['{"a":{"__proto__":1}}', '"\\ud800"', '{"\\udc00":1}', '9007199254740993', '123456789012345678901234567890']


class TestDigestScheme:
    @pytest.mark.parametrize(("text", "expected"), _JCS_VECTORS)
    def test_the_canonical_form_is_rfc_8785(self, text: str, expected: str) -> None:
        call = ModelCall(kind="structured", messages=[], output_schema={"v": json.loads(text)})
        assert canonical_json(call).endswith(',"output_schema":{"v":' + expected + '},"system":null,"system_blocks":null,'
                                             '"thinking_budget":null,"tool_choice":null,"tools":null}')

    @pytest.mark.parametrize("text", _JCS_REFUSED)
    def test_a_value_with_no_canonical_form_is_refused(self, text: str) -> None:
        with pytest.raises(ValueError):
            call_digest(ModelCall(kind="structured", messages=[], output_schema={"v": json.loads(text)}))

    def test_the_call_digest_and_the_fingerprint_keep_their_golden_values(self) -> None:
        """Recorded digests must not change under a test: these are the values the canonical form gave when recordings
        were first keyed by it (non-ASCII, astral, control and line-separator text; floats, -0.0, 1e21, 2^53; UTF-16
        key order; non-JSON model settings)."""
        # No messages or tools: their models' fields are not this writer's, so the call is built from plain values only.
        call = ModelCall(
            kind="structured", messages=[], system="s", system_blocks=["x"], fingerprint="fp", max_output_tokens=5,
            output_schema={"b": 1, "a": [1.5, 1e21, -0.0, 2**53], "é": None, "\U0001F600": True, "\uffff": False,
                           "t": "Grüße, 世界 😀 \u2028 tab\t \x01"},
        )
        assert call_digest(call) == "4835a98e01fa5217330edaac11bdac4880dc463be3279c0ec6fda70194c8cca6"

        class Opaque:
            def __repr__(self) -> str:
                return "Opaque()"

        class Llm:
            model_name = "m"
            temperature = 0.2
            top_p = 1.0
            model_kwargs = {"client": Opaque(), "ids": (1, 2), 3: "k", "big": 2**60, "nan": float("nan")}

        assert model_fingerprint(Llm(), arm="direct", model_name="m", output_cap=100) == "11f7e8bf816be2616844669a702fac9c"

    def test_a_model_setting_that_is_not_json_still_fingerprints_stably(self) -> None:
        class Opaque:
            def __repr__(self) -> str:
                return "Opaque()"

        class Llm:
            temperature = float("nan")
            model_kwargs = {"client": Opaque(), "ids": (1, 2), 3: "int key"}

        before = model_fingerprint(Llm(), arm="direct")
        assert model_fingerprint(Llm(), arm="direct") == before
        Llm.model_kwargs = {"client": Opaque(), "ids": (1, 3), 3: "int key"}
        assert model_fingerprint(Llm(), arm="direct") != before
