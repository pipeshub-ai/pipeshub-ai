"""`ModelCallInterceptor`: a place to observe, or answer, the model calls of one request.

Every model call a request makes (the main loop, sub-agents, the intent and goal calls, compaction) goes through the
request's transport registry. `with_model_call_interceptor` wraps each transport the registry builds, outside usage
reporting, so a call that an interceptor answers is not counted as a model call. With no interceptor installed
(`NO_INTERCEPTOR`, the default) the transport is returned unchanged: nothing is wrapped and nothing is read.

What an interceptor gets is the call as the provider's transport would see it: the messages, the tools, the system
blocks, the per-call arguments, and a fingerprint of how the model is configured (decoding parameters live on the
`llm` object, not in the call). It may:

* answer a `stream` or `complete` call itself (`intercept` returns a `ModelResponse`); a stream is then replayed as
  text, tool-call and completion events that end normally with no usage, so the answer streamer, the finalizer and
  the citation code treat it as any other reply;
* watch a call that was made (`observe`);
* be told how the run ended (`on_run_end`), after the answer was finalized.

The first use is `RecordReplayInterceptor`: record every call of a run to a file once, then replay the run with no
provider, which makes a chat turn a deterministic test.

`canonical_json` is how a call becomes bytes: the RFC 8785 canonical form (the one `harness_core.contracts.canonical_json`
writes, written here so this module needs nothing outside `app` and the standard library; golden values in its tests pin
the two together), so object keys are sorted and numbers have one spelling. Lists keep their order and text is never
normalised, because order and every character reach the model.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import re
from collections.abc import Mapping, Sequence
from contextvars import ContextVar, Token
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from app.agent_loop_lib.core.messages import (
    AssistantMessage,
    TextPart,
    ThinkingPart,
    ToolCall,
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
from app.agent_loop_lib.transport.base import LLMTransport
from app.utils import error_class

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator
    from pathlib import Path

    from app.agent_loop_lib.core.messages import Message
    from app.agent_loop_lib.core.streaming import StreamEvent
    from app.agent_loop_lib.core.tool_schema import ToolChoice, ToolSchema

logger = logging.getLogger(__name__)

CallKind = Literal["stream", "complete", "structured"]

# Fields of a call that the model never reads and a canonical form may leave out. None today: the call is taken at the
# transport boundary, after every per-request hook, so what is here is what the provider adapter is given.
DROPPED_FIELDS: frozenset[str] = frozenset()

# Model attributes that decide what a provider is asked for. Credentials are never among them.
_FINGERPRINT_ATTRS = (
    "model_name", "model", "deployment_name", "azure_deployment", "openai_api_base", "base_url", "azure_endpoint",
    "temperature", "max_tokens", "max_completion_tokens", "top_p", "top_k", "frequency_penalty", "presence_penalty",
    "seed", "stop", "reasoning_effort", "reasoning", "thinking", "model_kwargs", "extra_body", "streaming",
)


class InterceptorRefusal(Exception):
    """Raised by an interceptor to refuse a call outright: it reaches the caller, and the provider is not asked.

    Any other error from an interceptor is treated as "no answer" and the provider is asked as usual."""


@dataclass(frozen=True)
class ModelCall:
    """One model call, as the transport was asked for it."""

    kind: CallKind
    messages: list[Message]
    tools: list[ToolSchema] | None = None
    system: str | None = None
    system_blocks: list[str] | None = None
    model: str | None = None
    thinking_budget: int | None = None
    effort: str | None = None
    tool_choice: str | None = None
    max_output_tokens: int | None = None
    output_schema: dict[str, Any] | None = None
    fingerprint: str = ""
    # The name the transport reports for its model: for an interceptor's own records, never part of the canonical bytes.
    model_name: str = ""

    def payload(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "fingerprint": self.fingerprint,
            "messages": [m.model_dump(mode="json") for m in self.messages],
            "tools": None if self.tools is None else [t.model_dump(mode="json") for t in self.tools],
            "system": self.system,
            "system_blocks": self.system_blocks,
            "model": self.model,
            "thinking_budget": self.thinking_budget,
            "effort": self.effort,
            "tool_choice": self.tool_choice,
            "max_output_tokens": self.max_output_tokens,
            "output_schema": self.output_schema,
        }

    def images(self) -> Iterator[Any]:
        """Every image part the messages carry."""
        for message in self.messages:
            content = getattr(message, "content", None)
            if isinstance(content, list):
                for part in content:
                    if getattr(part, "type", None) == "image":
                        yield part


_ESCAPES = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t"}
_NEEDS_ESCAPE = re.compile(r'["\\\x00-\x1f]')
_SURROGATE = re.compile(r"[\ud800-\udfff]")
_MAX_SAFE_INT = 2**53


def _jcs_string(value: str) -> str:
    if _SURROGATE.search(value):
        raise ValueError("a lone surrogate has no canonical form")
    return '"' + _NEEDS_ESCAPE.sub(lambda m: _ESCAPES.get(m.group()) or f"\\u{ord(m.group()):04x}", value) + '"'


def _jcs_number(value: float) -> str:
    """ECMAScript Number::toString, which RFC 8785 section 3.2.2.3 mandates."""
    if not math.isfinite(value):
        raise ValueError("NaN and Infinity are not JSON numbers")
    if value == 0:
        return "0"
    if value < 0:
        return "-" + _jcs_number(-value)
    _sign, digit_tuple, exponent = Decimal(repr(value)).normalize().as_tuple()
    if not isinstance(exponent, int):
        raise ValueError(f"{value!r} is not finite")
    digits = "".join(map(str, digit_tuple))
    k = len(digits)
    n = k + exponent
    if k <= n <= 21:
        return digits + "0" * (n - k)
    if 0 < n <= 21:
        return digits[:n] + "." + digits[n:]
    if -6 < n <= 0:
        return "0." + "0" * -n + digits
    e = n - 1
    mantissa = digits[0] + ("." + digits[1:] if k > 1 else "")
    return f"{mantissa}e{'+' if e >= 0 else '-'}{abs(e)}"


def _jcs(value: object, out: list[str]) -> None:
    """Appends the RFC 8785 form of a JSON value; raises ValueError for one that has none."""
    if value is None or value is True or value is False:
        out.append("null" if value is None else "true" if value else "false")
    elif isinstance(value, int):
        as_float = float(value) if abs(value).bit_length() <= 1024 else math.inf
        if as_float != value:
            raise ValueError("an integer that is not exactly a double has no canonical form")
        out.append(_jcs_number(as_float))
    elif isinstance(value, float):
        out.append(_jcs_number(value))
    elif isinstance(value, str):
        out.append(_jcs_string(value))
    elif isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise ValueError("an object key is not a string")
        if "__proto__" in value:
            raise ValueError("the __proto__ key is reserved")         # as harness_core's writer, so both refuse alike
        # UTF-16 code unit order; encoding a lone surrogate raises (UnicodeEncodeError is a ValueError).
        keys = sorted(value, key=lambda key: key.encode("utf-16-be"))
        out.append("{")
        for i, key in enumerate(keys):
            out.append(("," if i else "") + _jcs_string(key) + ":")
            _jcs(value[key], out)
        out.append("}")
    elif isinstance(value, Sequence) and not isinstance(value, bytes | bytearray):
        out.append("[")
        for i, item in enumerate(value):
            if i:
                out.append(",")
            _jcs(item, out)
        out.append("]")
    else:
        raise ValueError(f"{type(value).__name__} is not a JSON value")


def _canonical_text(value: object) -> str:
    out: list[str] = []
    _jcs(value, out)
    return "".join(out)


def _canonical_sha256(value: object) -> str:
    return hashlib.sha256(_canonical_text(value).encode("utf-8")).hexdigest()


def _canonical_payload(call: ModelCall) -> dict[str, Any]:
    return {k: v for k, v in call.payload().items() if k not in DROPPED_FIELDS}


def canonical_json(call: ModelCall) -> str:
    """The call as the model sees it, in the canonical JSON form (RFC 8785): sorted object keys, no other change."""
    return _canonical_text(_canonical_payload(call))


def _output_limit(limit: int | None) -> dict[str, int]:
    """The `max_output_tokens` keyword, only when one was given: a transport that predates it is never passed it."""
    return {} if limit is None else {"max_output_tokens": limit}


def call_digest(call: ModelCall) -> str:
    return _canonical_sha256(_canonical_payload(call))


def _jsonable(value: object) -> object:
    """`value` as a JSON value for a fingerprint: a value JSON has no form for (an object, NaN, a key that is not text) is
    its `repr`, so any model configuration fingerprints, and the same configuration the same way."""
    if value is None or isinstance(value, bool | str):
        return value
    if isinstance(value, int):
        return value if -_MAX_SAFE_INT <= value <= _MAX_SAFE_INT else repr(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, dict):
        return {k if isinstance(k, str) else repr(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    return repr(value)


def model_fingerprint(llm: object, *, arm: str, model_name: str = "", output_cap: int | None = None) -> str:
    """A digest of how the model behind `llm` is configured (never its credentials), the transport arm and the output cap."""
    seen: dict[str, Any] = {}
    for attr in _FINGERPRINT_ATTRS:
        value = getattr(llm, attr, None)
        if value is not None and not callable(value):
            seen[attr] = value
    seen["_type"] = type(llm).__name__
    seen["_arm"] = arm
    seen["_model_name"] = model_name
    seen["_output_cap"] = output_cap
    return _canonical_sha256(_jsonable(seen))[:32]


@dataclass(frozen=True)
class RunFacts:
    """How a run ended, as the bridge knows it after the answer was finalized."""

    success: bool
    cancelled: bool = False
    awaiting_approval: bool = False
    needs_input: bool = False
    tool_calls: tuple[str, ...] = ()
    # The answer as the finalizer completed it (what the person was shown), empty when the run had none.
    answer: str = ""


@runtime_checkable
class ModelCallInterceptor(Protocol):
    async def intercept(self, call: ModelCall) -> ModelResponse | StructuredResponse | None:
        """A response to give instead of calling the provider, or None to call it."""
        ...

    async def observe(self, call: ModelCall, response: ModelResponse | StructuredResponse) -> None:
        """A call that was made and answered by the provider."""
        ...

    async def on_run_end(self, facts: RunFacts) -> None:
        """The run ended and its answer was finalized. A run that ends without one (the client went away, or the
        finalizer raised) is not reported: there is no outcome to give, and the bridge's cleanup must not wait on it."""
        ...


class _NoInterceptor:
    async def intercept(self, call: ModelCall) -> None:
        return None

    async def observe(self, call: ModelCall, response: ModelResponse | StructuredResponse) -> None:
        return None

    async def on_run_end(self, facts: RunFacts) -> None:
        return None


NO_INTERCEPTOR: ModelCallInterceptor = _NoInterceptor()
_current: ContextVar[ModelCallInterceptor] = ContextVar("model_call_interceptor", default=NO_INTERCEPTOR)


def current_model_call_interceptor() -> ModelCallInterceptor:
    return _current.get()


def set_model_call_interceptor(interceptor: ModelCallInterceptor) -> Token[ModelCallInterceptor]:
    """Install `interceptor` for this context and the tasks started from it (a request task, for one request)."""
    return _current.set(interceptor)


@contextlib.contextmanager
def using_model_call_interceptor(interceptor: ModelCallInterceptor) -> Iterator[ModelCallInterceptor]:
    token = _current.set(interceptor)
    try:
        yield interceptor
    finally:
        with contextlib.suppress(ValueError):
            _current.reset(token)


def replay_events(response: ModelResponse) -> list[StreamEvent]:
    """The events a provider stream that produced `response` would have yielded, ending in one normal completion."""
    # Reasoning first, as providers stream it: the loop turns these into its reasoning events, which are persisted.
    events: list[StreamEvent] = [
        ThinkingDeltaEvent(delta=part.thinking)
        for part in response.message.content if isinstance(part, ThinkingPart) and part.thinking
    ]
    events.extend(
        TextDeltaEvent(delta=part.text) for part in response.message.content if isinstance(part, TextPart) and part.text
    )
    for index, call in enumerate(response.message.tool_calls or ()):
        events.append(ToolCallDeltaEvent(
            index=index, id=call.id, name=call.name, arguments_delta=json.dumps(call.arguments, ensure_ascii=False),
        ))
    events.append(StreamCompleteEvent(response=response))
    return events


def _log_failure(event: str, exc: Exception) -> None:
    # Without the error text: a validation error quotes its input, which here is a recorded or live model response.
    error_class.log_failure(logger, event, exc, level=logging.WARNING, include_error_text=False)


def zero_usage(response: ModelResponse) -> ModelResponse:
    """`response` as a call that cost nothing."""
    return response.model_copy(update={"usage": TokenUsage()})


async def report_run_end(result: Any, *, parked: bool, answer: str = "") -> None:  # noqa: ANN401 - an `AgentResult`
    """Tells the installed interceptor how a finished run ended. A failure here never touches the turn."""
    interceptor = current_model_call_interceptor()
    if interceptor is NO_INTERCEPTOR:
        return
    try:
        await interceptor.on_run_end(RunFacts(
            success=bool(result.success),
            cancelled=bool(result.cancelled),
            awaiting_approval=parked,
            needs_input=bool(result.needs_input),
            tool_calls=tuple(call.name for turn in result.turns for call in turn.tool_calls),
            answer=answer,
        ))
    except Exception as exc:
        _log_failure("model_call_interceptor.on_run_end_failed", exc)


class InterceptingTransport(LLMTransport):
    """Decorates any `LLMTransport`, offering each call to `interceptor` first."""

    def __init__(
        self, inner: LLMTransport, interceptor: ModelCallInterceptor, fingerprint: str,
        report: Callable[..., None] | None = None,
    ) -> None:
        self._inner = inner
        self._interceptor = interceptor
        self._fingerprint = fingerprint
        self._report = report

    @property
    def provider(self) -> str:
        return self._inner.provider

    @property
    def model_name(self) -> str:
        return self._inner.model_name

    @property
    def accepts_output_limit(self) -> bool:
        return self._inner.accepts_output_limit

    def _call(self, kind: CallKind, messages: list[Message], **fields: Any) -> ModelCall:  # noqa: ANN401
        return ModelCall(kind=kind, messages=messages, fingerprint=self._fingerprint, model_name=self._inner.model_name, **fields)

    async def _offer(self, call: ModelCall) -> ModelResponse | StructuredResponse | None:
        try:
            return await self._interceptor.intercept(call)
        except InterceptorRefusal:
            raise
        except Exception as exc:
            # An interceptor that fails is no interceptor for this call: the provider is asked as usual.
            _log_failure("model_call_interceptor.intercept_failed", exc)
            return None

    def _served(self, response: ModelResponse | StructuredResponse) -> None:
        """A call an interceptor answered is a row in the request's usage: the interceptor's label, the usage it carries, and
        `served=True`, so the ledger lists it but does not count it as an LLM call."""
        if self._report is None:
            return
        try:
            self._report(getattr(self._interceptor, "served_usage_source", "interceptor:served"), response.usage, served=True)
        except Exception:
            logger.warning("served call could not be reported", exc_info=True)

    async def _seen(self, call: ModelCall, response: ModelResponse | StructuredResponse) -> None:
        try:
            await self._interceptor.observe(call, response)
        except Exception as exc:
            _log_failure("model_call_interceptor.observe_failed", exc)

    async def complete(
        self,
        messages: list[Message],
        tools: list[ToolSchema] | None = None,
        system: str | None = None,
        model: str | None = None,
        thinking_budget: int | None = None,
        effort: str | None = None,
        system_blocks: list[str] | None = None,
        max_output_tokens: int | None = None,
        *,
        tool_choice: ToolChoice | None = None,
    ) -> ModelResponse:
        call = self._call(
            "complete", messages, tools=tools, system=system, system_blocks=system_blocks, model=model,
            thinking_budget=thinking_budget, effort=effort, tool_choice=tool_choice, max_output_tokens=max_output_tokens,
        )
        served = await self._offer(call)
        if isinstance(served, ModelResponse):
            self._served(served)
            return served
        response = await self._inner.complete(
            messages, tools, system, model, thinking_budget, effort, system_blocks,
            **_output_limit(max_output_tokens),
            **({"tool_choice": tool_choice} if tool_choice else {}),
        )
        await self._seen(call, response)
        return response

    async def complete_structured(
        self,
        messages: list[Message],
        output_schema: dict[str, Any],
        system: str | None = None,
        model: str | None = None,
        max_output_tokens: int | None = None,
    ) -> StructuredResponse:
        call = self._call(
            "structured", messages, system=system, model=model, output_schema=output_schema,
            max_output_tokens=max_output_tokens,
        )
        served = await self._offer(call)
        if isinstance(served, StructuredResponse):
            self._served(served)
            return served
        response = await self._inner.complete_structured(
            messages, output_schema, system, model, **_output_limit(max_output_tokens),
        )
        await self._seen(call, response)
        return response

    async def stream(
        self,
        messages: list[Message],
        tools: list[ToolSchema] | None = None,
        system: str | None = None,
        model: str | None = None,
        thinking_budget: int | None = None,
        effort: str | None = None,
        system_blocks: list[str] | None = None,
        max_output_tokens: int | None = None,
        *,
        tool_choice: ToolChoice | None = None,
    ) -> AsyncIterator[StreamEvent]:
        call = self._call(
            "stream", messages, tools=tools, system=system, system_blocks=system_blocks, model=model,
            thinking_budget=thinking_budget, effort=effort, tool_choice=tool_choice, max_output_tokens=max_output_tokens,
        )
        served = await self._offer(call)
        if isinstance(served, ModelResponse):
            self._served(served)
            for event in replay_events(served):
                yield event
            return
        async for event in self._inner.stream(
            messages, tools, system, model, thinking_budget, effort, system_blocks,
            **_output_limit(max_output_tokens),
            **({"tool_choice": tool_choice} if tool_choice else {}),
        ):
            if isinstance(event, StreamCompleteEvent):
                await self._seen(call, event.response)
            yield event


def with_model_call_interceptor(
    factory: Callable[[], LLMTransport], fingerprint: str, report: Callable[..., None] | None = None,
) -> Callable[[], LLMTransport]:
    """The registry factory `factory`, its transport offered to the installed interceptor first.

    The interceptor is the one installed where the registry is built (the request's task); with none installed the
    factory is returned as it was, so nothing about the call path changes."""
    interceptor = current_model_call_interceptor()
    if interceptor is NO_INTERCEPTOR:
        return factory
    return lambda: InterceptingTransport(factory(), interceptor, fingerprint, report)


class RecordReplayInterceptor:
    """Deterministic chat tests: `record` writes each call and its response, `replay` answers a call from that file.

    A call is matched by its canonical digest; the file keeps every response of a digest in the order they came, and
    `replay` gives them back in that order, one per call. In `replay` a call with no recording left, or one the file
    cannot answer (a missing or unreadable response, or a file of the wrong shape), raises `InterceptorRefusal`: a test that drifted from its
    recording must fail, not reach a provider. In `record` every call is passed on. Test-only: `record` rewrites its
    file on every call. Responses keep their usage in the recording and are replayed with none: a replayed call costs
    nothing."""

    def __init__(self, path: Path, *, mode: Literal["record", "replay"]) -> None:
        self._path = path
        self._mode = mode
        self._entries: dict[str, list[dict[str, Any]]] = {}
        self._replayed: dict[str, int] = {}
        self.ended: list[RunFacts] = []
        if mode == "replay":
            self._entries = json.loads(path.read_text(encoding="utf-8"))

    async def intercept(self, call: ModelCall) -> ModelResponse | StructuredResponse | None:
        if self._mode == "record":
            return None
        digest = ""
        try:
            digest = call_digest(call)
            occurrences = self._entries.get(digest) or []
            seen = self._replayed.get(digest, 0)
            if seen >= len(occurrences):
                # A refusal, not a miss: a test that drifted from its recording fails and never reaches a provider.
                raise InterceptorRefusal(f"no recording left for {call.kind} call {digest[:12]}")
            self._replayed[digest] = seen + 1
            recorded = occurrences[seen]["response"]
            if call.kind == "structured":
                return StructuredResponse.model_validate(recorded).model_copy(update={"usage": TokenUsage()})
            return zero_usage(ModelResponse.model_validate(recorded))
        except InterceptorRefusal:
            raise
        except Exception as exc:
            # Refused, not failed: any other interceptor error lets the provider answer, which a replay must never do.
            # From None: a validation error quotes the recorded response, and the refusal's chain is logged upstream.
            raise InterceptorRefusal(
                f"unreadable recording for {call.kind} call {digest[:12]} ({type(exc).__name__})"
            ) from None

    async def observe(self, call: ModelCall, response: ModelResponse | StructuredResponse) -> None:
        if self._mode != "record":
            return
        self._entries.setdefault(call_digest(call), []).append({"kind": call.kind, "response": response.model_dump(mode="json")})
        self._path.write_text(json.dumps(self._entries, sort_keys=True, ensure_ascii=False, indent=1), encoding="utf-8")

    async def on_run_end(self, facts: RunFacts) -> None:
        self.ended.append(facts)


def text_response(text: str, *, stop: StopReason = StopReason.END_TURN, tool_calls: list[ToolCall] | None = None) -> ModelResponse:
    """A response of plain text, for tests and recordings that are written by hand."""
    return ModelResponse(
        message=AssistantMessage(content=[TextPart(text=text)] if text else [], tool_calls=tool_calls or None),
        stop_reason=stop,
    )


__all__ = [
    "DROPPED_FIELDS", "NO_INTERCEPTOR", "CallKind", "InterceptingTransport", "InterceptorRefusal", "ModelCall", "ModelCallInterceptor",
    "RecordReplayInterceptor", "RunFacts", "call_digest", "canonical_json", "current_model_call_interceptor",
    "model_fingerprint", "replay_events", "report_run_end", "set_model_call_interceptor", "text_response", "using_model_call_interceptor",
    "with_model_call_interceptor", "zero_usage",
]
