"""Tool calls a small local model writes as text, read back as tool calls, in Private modes only.

Some local models (and their chat templates) emit a call as the answer text: a JSON object, a ``name(args)`` line,
or the template's own ``call:name{...}`` form. Without this the person gets that text as the answer. The wrapper
turns such a reply into a real tool call, and only when every one of these holds:

- the whole reply is exactly one call, with nothing else around it but the usual wrapper (a code fence or the
  template's call tags);
- the tool is one this request offered the model;
- the arguments fit the tool's schema: no unknown argument, every required one present, each of its declared type;
- every record id a call names is one shown to this asker in this turn;
- the call text does not occur in what the model was given (a document, a tool result, an earlier message): text a
  document carries is never run.

Anything else stays the reply it was. A refusal is logged with counts only. A reply that might be a call is held
back while it streams, so a call written as text is never shown to the person.
"""

from __future__ import annotations

import ast
import json
import logging
import re
from typing import TYPE_CHECKING, Any, Final

from app.agent_loop_lib.core.messages import AssistantMessage, ToolCall
from app.agent_loop_lib.core.responses import ModelResponse, StopReason
from app.agent_loop_lib.core.streaming import StreamCompleteEvent, TextDeltaEvent
from app.agent_loop_lib.transport.base import LLMTransport
from harness_core.kernel.core.tokens import extract_text
from harness_core.models.output_bound import output_limit

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterable

    from app.agent_loop_lib.core.messages import Message
    from app.agent_loop_lib.core.responses import StructuredResponse
    from app.agent_loop_lib.core.streaming import StreamEvent
    from app.agent_loop_lib.core.tool_schema import ToolChoice, ToolSchema

logger = logging.getLogger(__name__)

_FENCE_RE: Final = re.compile(r"^```[a-zA-Z_]*\s*\n?(.*?)\n?```$", re.DOTALL)
_TAGS_RE: Final = re.compile(
    r"^(?:<\|?tool_call\|?>|<tool_call>)\s*(.*?)\s*(?:<\|?tool_call\|?>|</tool_call>|<tool_call\|>)$", re.DOTALL,
)
_CALL_PREFIX_RE: Final = re.compile(r"^call:\s*([A-Za-z_][\w.-]*)\s*(\{.*\})$", re.DOTALL)
_PY_CALL_RE: Final = re.compile(r"^([A-Za-z_][\w.-]*)\s*\((.*)\)$", re.DOTALL)
_BARE_KEY_RE: Final = re.compile(r'([{,]\s*)([A-Za-z_]\w*)\s*:')
_JSON_STRING_RE: Final = re.compile(r'"(?:\\.|[^"\\])*"')
_GEMMA_QUOTE: Final = '<|"|>'
# What a reply that may be a call starts with; others stream as they come.
_MAYBE_CALL_STARTS: Final = ("{", "```", "<tool_call", "<|tool_call", "call:")
_HOLD_MAX_CHARS: Final = 4_000
_FENCE_OPEN_RE: Final = re.compile(r"^```[\w-]*[ \t]*\n?")
_RECORD_ID_ARGS: Final = ("record_ids", "record_id")
_JSON_TYPES: Final = {
    "string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict,
}


def _unwrap(text: str) -> str:
    body = text.strip()
    for pattern in (_FENCE_RE, _TAGS_RE):
        match = pattern.match(body)
        if match:
            body = match.group(1).strip()
    return body


def _json_call(body: str) -> tuple[str, dict[str, Any]] | None:
    try:
        value = json.loads(body)
    except (ValueError, RecursionError):
        # RecursionError: JSON nested deeper than the decoder goes is no call, only text.
        return None
    if not isinstance(value, dict):
        return None
    name = value.get("name") or value.get("tool") or value.get("function")
    args = value.get("arguments", value.get("parameters", value.get("args", {})))
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (ValueError, RecursionError):
            return None
    extra = set(value) - {"name", "tool", "function", "arguments", "parameters", "args", "type", "id"}
    if not isinstance(name, str) or not isinstance(args, dict) or extra:
        return None
    return name, args


def _quote_bare_keys(raw: str) -> str:
    """``raw`` with each bare object key quoted, outside string values only: a query's own ``, status:`` stays."""
    out: list[str] = []
    last = 0
    for string in _JSON_STRING_RE.finditer(raw):
        out.append(_BARE_KEY_RE.sub(r'\1"\2":', raw[last:string.start()]))
        out.append(string.group(0))
        last = string.end()
    out.append(_BARE_KEY_RE.sub(r'\1"\2":', raw[last:]))
    return "".join(out)


def _template_call(body: str) -> tuple[str, dict[str, Any]] | None:
    match = _CALL_PREFIX_RE.match(body)
    if not match:
        return None
    raw = match.group(2).replace(_GEMMA_QUOTE, '"')
    try:
        args = json.loads(_quote_bare_keys(raw))
    except (ValueError, RecursionError):
        return None
    return (match.group(1), args) if isinstance(args, dict) else None


def _python_call(body: str) -> tuple[str, dict[str, Any]] | None:
    match = _PY_CALL_RE.match(body)
    if not match:
        return None
    try:
        node = ast.parse(f"_f({match.group(2)})", mode="eval").body
    except SyntaxError:
        return None
    if not isinstance(node, ast.Call) or node.args:
        return None
    try:
        args = {kw.arg: ast.literal_eval(kw.value) for kw in node.keywords if kw.arg}
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        # Not a literal, or one that cannot be built (a set of lists): the reply stays text.
        return None
    if len(args) != len(node.keywords):
        return None
    return match.group(1), args


def parse_text_call(text: str) -> tuple[str, dict[str, Any]] | None:
    """The one call ``text`` is, or None. Parsing only: whether it may run is `admit`'s question."""
    body = _unwrap(text)
    if not body:
        return None
    return _json_call(body) or _template_call(body) or _python_call(body)


def _fits_schema(args: dict[str, Any], schema: ToolSchema) -> bool:
    spec = schema.input_schema or {}
    properties: dict[str, Any] = spec.get("properties") or {}
    if set(args) - set(properties):
        return False
    if any(name not in args for name in spec.get("required") or ()):
        return False
    for name, value in args.items():
        expected = _JSON_TYPES.get(str((properties.get(name) or {}).get("type")))
        if expected is not None and (not isinstance(value, expected) or (isinstance(value, bool) and expected is not bool)):
            return False
    return True


def _record_ids(args: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    for key in _RECORD_ID_ARGS:
        value = args.get(key)
        if isinstance(value, str):
            ids.append(value)
        elif isinstance(value, list):
            ids.extend(str(v) for v in value)
    return ids


def _seen_in(text: str, messages: Iterable[Message]) -> bool:
    needle = _unwrap(text)
    return bool(needle) and any(needle in extract_text(m) for m in messages)


def admit(
    text: str,
    tools: list[ToolSchema] | None,
    messages: list[Message],
    shown_record_ids: Callable[[], frozenset[str]],
) -> tuple[ToolCall | None, str | None]:
    """The tool call ``text`` stands for, when it may run; else None and the reason (for the count line)."""
    parsed = parse_text_call(text)
    if parsed is None:
        return None, None
    name, args = parsed
    schema = next((s for s in tools or () if s.name == name), None)
    if schema is None:
        return None, "tool_not_offered"
    if not _fits_schema(args, schema):
        return None, "arguments_rejected"
    # As the fetch resolves them: an id with spaces around it names the same record or ref.
    if any(rid.strip() not in shown_record_ids() for rid in _record_ids(args)):
        return None, "record_not_shown"
    if _seen_in(text, messages):
        return None, "text_from_input"
    return ToolCall(id=f"text_call_{abs(hash(text)) % 10**10}", name=name, arguments=args), None


_CALL_OPENERS: Final = ("<tool_call", "<|tool_call", "call:")
_JSON_TOOL_KEY_RE: Final = re.compile(r'"(?:name|tool|function)"\s*:\s*"([^"]*)(")?')
_JSON_KEY_RE: Final = re.compile(r'"([^"\\]*)"\s*:')
_ENVELOPE_KEYS: Final = frozenset({"name", "tool", "function", "arguments", "parameters", "args", "type", "id"})


def _call_shaped(text: str, tools: list[ToolSchema] | None) -> bool:
    """Whether ``text`` (stripped) reads as the start of a call, by its syntax: a call tag, a JSON object that opens
    with its tool's name, or an offered tool's name followed by its arguments, inside a code fence or not. A code
    sample or an explanation that only mentions a tool is not."""
    body = _FENCE_OPEN_RE.sub("", text, count=1).lstrip()
    if body.startswith(_CALL_OPENERS):
        return True
    names = [t.name for t in tools or ()]
    if body.startswith("{"):
        # The envelope `_json_call` accepts, in any key order: its tool key names an offered tool (or, cut short,
        # the start of one). With no tool key yet, a call only while every key so far is the envelope's.
        named = _JSON_TOOL_KEY_RE.search(body)
        if named:
            value, closed = named.group(1), bool(named.group(2))
            return value in names if closed else any(name.startswith(value) for name in names)
        return all(key in _ENVELOPE_KEYS for key in _JSON_KEY_RE.findall(body))
    return any(
        body.startswith(name) and body[len(name):].lstrip()[:1] in ("", "(", "{") for name in names
    )


class TextToolCallTransport(LLMTransport):
    """Decorates a transport so a reply that is one admissible call written as text becomes that call."""

    def __init__(self, inner: LLMTransport, shown_record_ids: Callable[[], frozenset[str]]) -> None:
        self._inner = inner
        self._shown = shown_record_ids

    @property
    def provider(self) -> str:
        return self._inner.provider

    @property
    def model_name(self) -> str:
        return self._inner.model_name

    @property
    def accepts_output_limit(self) -> bool:
        return self._inner.accepts_output_limit

    def _converted(self, response: ModelResponse, tools: list[ToolSchema] | None, messages: list[Message]) -> ModelResponse:
        message = response.message
        if message.tool_calls or response.stop_reason not in (StopReason.END_TURN, StopReason.STOP_SEQUENCE):
            return response
        call, refused = admit(message.text, tools, messages, self._shown)
        if refused:
            logger.info("text_tool_call.refused", extra={"reason": refused, "tools_offered": len(tools or ())})
        if call is None:
            return response
        logger.info("text_tool_call.read", extra={"tools_offered": len(tools or ())})
        return response.model_copy(update={
            "message": AssistantMessage(content=[], tool_calls=[call]),
            "stop_reason": StopReason.TOOL_USE,
        })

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
        response = await self._inner.complete(
            messages, tools, system, model, thinking_budget, effort, system_blocks,
            **output_limit(max_output_tokens),
            **({"tool_choice": tool_choice} if tool_choice else {}),
        )
        return self._converted(response, tools, messages)

    async def complete_structured(
        self,
        messages: list[Message],
        output_schema: dict[str, Any],
        system: str | None = None,
        model: str | None = None,
        max_output_tokens: int | None = None,
    ) -> StructuredResponse:
        return await self._inner.complete_structured(
            messages, output_schema, system, model, **output_limit(max_output_tokens),
        )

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
        held: list[TextDeltaEvent] = []
        text = ""
        holding = True
        try:
            async for event in self._inner.stream(
                messages, tools, system, model, thinking_budget, effort, system_blocks,
                **output_limit(max_output_tokens),
                **({"tool_choice": tool_choice} if tool_choice else {}),
            ):
                if isinstance(event, TextDeltaEvent) and holding:
                    text += event.delta
                    held.append(event)
                    stripped = text.lstrip()
                    maybe_call = (
                        any(stripped.startswith(s) or s.startswith(stripped) for s in _MAYBE_CALL_STARTS)
                        or any(stripped.startswith(t.name) or t.name.startswith(stripped) for t in tools or ())
                    )
                    # Past the hold limit only a call that names an offered tool near its start is still held: an
                    # answer that opens with a code block is not held to its end.
                    still_possible = not stripped or maybe_call and (
                        len(text) <= _HOLD_MAX_CHARS or _call_shaped(stripped, tools)
                    )
                    if not still_possible:
                        holding = False
                        for pending in held:
                            yield pending
                        held = []
                    continue
                if isinstance(event, StreamCompleteEvent):
                    # Text already shown as the answer is never turned into a call afterwards.
                    converted = self._converted(event.response, tools, messages) if holding else event.response
                    if converted is event.response:
                        for pending in held:
                            yield pending
                        yield event
                    else:
                        yield StreamCompleteEvent(response=converted)
                    return
                yield event
        except Exception:
            # A reply that failed mid-way (a timeout): held text that is not shaped as a call is the start of an
            # answer, which the cut-off handling saves; a call's text never is. Cancellation is not caught here.
            if held and not _call_shaped(text.lstrip(), tools):
                for pending in held:
                    yield pending
            raise
        for pending in held:
            yield pending


def with_text_tool_calls(transport: LLMTransport, shown_record_ids: Callable[[], frozenset[str]]) -> LLMTransport:
    return TextToolCallTransport(transport, shown_record_ids)


__all__ = ["TextToolCallTransport", "admit", "parse_text_call", "with_text_tool_calls"]
