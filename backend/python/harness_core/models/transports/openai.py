# pyright: basic
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import threading
import weakref
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, override

import anyio

from harness_core import bindings
from harness_core.kernel.core.exceptions import TransportError
from harness_core.kernel.core.messages import (
    AssistantMessage,
    Message,
    MessageRole,
    ToolCall,
    ToolMessage,
    as_sent,
)
from harness_core.kernel.core.responses import (
    ModelResponse,
    StopReason,
    StructuredResponse,
    TokenUsage,
)
from harness_core.kernel.core.streaming import (
    StreamCompleteEvent,
    StreamEvent,
    TextDeltaEvent,
    ThinkingDeltaEvent,
    ToolCallDeltaEvent,
)
from harness_core.kernel.core.tool_schema import ToolChoice, ToolSchema
from harness_core.models.call_options import (
    PARALLEL_TOOL_CALLS,
    PROMPT_CACHE_KEY,
    call_cache_salt,
    current_call_options,
)
from harness_core.models.open_models import REASONING_FIELDS
from harness_core.models.output_bound import within
from harness_core.models.provider_state import OPENAI_RESPONSES
from harness_core.models.transports import connections
from harness_core.models.transports.base import LLMTransport
from harness_core.models.transports.content_filter import (
    CONTENT_FILTER_STOP_REASONS,
    content_filter_error,
)
from harness_core.models.transports.failures import (
    RETRYABLE_STATUS_CODES,
    transport_error,
)
from harness_core.models.transports.openai_responses import (
    EVT_COMPLETED,
    EVT_ERROR,
    EVT_FAILED,
    EVT_FUNCTION_ARGS_DELTA,
    EVT_INCOMPLETE,
    EVT_OUTPUT_ITEM_ADDED,
    EVT_REASONING_DELTA,
    EVT_REASONING_SUMMARY_DELTA,
    EVT_REFUSAL_DELTA,
    EVT_TEXT_DELTA,
    RawEvent,
    format_responses_input,
    format_responses_tools,
    normalise_tool_call,
    parse_responses_output,
    responses_reasoning_tokens,
    responses_usage_fields,
    stop_reason_from_responses,
)
from harness_core.models.transports.prompt_cache import (
    OPENAI_BREAKPOINT,
    OPENAI_BREAKPOINT_PARAM,
    OpenAICachePlan,
    split_system_prompt,
)
from harness_core.models.transports.provider_conflicts import (
    is_api_shape_conflict,
    is_prompt_cache_param_conflict,
    is_reasoning_mandatory_conflict,
    refused_cache_params,
)
from harness_core.models.transports.reply_end import check_reply_end
from harness_core.models.transports.tool_results import (
    relocated_images,
    relocated_message,
    tool_result_text,
)

# Uses `openai` SDK internally.
# Install: pip install 'agent-loop[openai]'

logger = logging.getLogger(__name__)

# A stream that opened with HTTP 200 can still fail with an `error` event: the
# provider's own transient failure ("server_error"), or a gateway in front of it
# losing the upstream connection ("upstream connect error or disconnect/reset
# before headers. reset reason: connection termination"). Both are worth a retry.
# Compared lowercased without "_", so Azure's "InternalServerError" matches too.
_TRANSIENT_STREAM_ERROR_TYPES = frozenset({
    "servererror", "internalservererror", "serviceunavailable", "apierror",
    "ratelimitexceeded", "ratelimiterror", "overloadederror",
})
# Labels that name no cause: an event's own kind, and gateways' placeholders.
_NON_LABELS = frozenset({"", "error", "none", "null"})
_TRANSIENT_STREAM_ERROR_MARKERS = (
    "upstream connect error", "disconnect/reset before headers", "connection termination",
    "connection reset",
)


class _SSEFields:
    """The fields of the event being read, kept as the SDK's ``SSEDecoder.decode`` keeps them."""

    def __init__(self) -> None:
        self.event = b""
        self.data: list[bytes] = []
        self.retry = False
        self.last_id = b""      # never reset, as in the SDK: once set, every blank line ends an event

    def lines(self, block: bytes) -> list[bytes]:
        """The data of each event that *block* (whole lines) ends."""
        out: list[bytes] = []
        for line in block.splitlines():
            if not line:
                if self.event or self.data or self.last_id or self.retry:
                    out.append(b"\n".join(self.data))
                self.event, self.data, self.retry = b"", [], False
                continue
            if line[:1] == b":":
                continue
            name, _, value = line.partition(b":")
            if value[:1] == b" ":
                value = value[1:]
            if name == b"data":
                self.data.append(value)
            elif name == b"event":
                self.event = value
            elif name == b"id" and b"\0" not in value:
                self.last_id = value
            elif name == b"retry":
                try:
                    int(value)
                    self.retry = True
                except ValueError:
                    pass
        return out


async def _sse_events(chunks: AsyncIterator[bytes]) -> AsyncIterator[list[bytes]]:
    """The data of the server-sent events in *chunks*, a list for those that arrive together, as the SDK's
    ``SSEDecoder.aiter_bytes`` reads them, but split in bytes and never decoded line by line (that decoder was about 2%
    of a busy query process's CPU). The equivalence is tested against the SDK decoder over random chunk splits."""
    fields = _SSEFields()
    buf = b""
    after_cr = False
    async for chunk in chunks:
        if after_cr and chunk:
            chunk = chunk.removeprefix(b"\n")      # the second half of a CR LF split across two chunks: the CR ended the line
            after_cr = False
        if not chunk:
            continue
        after_cr = chunk.endswith(b"\r")
        buf += chunk
        cut = max(buf.rfind(b"\n"), buf.rfind(b"\r")) + 1
        if cut:
            if events := fields.lines(buf[:cut]):
                yield events
            buf = buf[cut:]
    if events := fields.lines(buf):
        yield events


#: What a text belongs to, and the dict and key that hold it.
_Text = tuple[Any, dict[str, Any], str]


async def _sse_payloads(chunks: AsyncIterator[bytes], text_of: Callable[[dict[str, Any]], _Text | None]) -> AsyncIterator[Any]:
    """The decoded data of the events in *chunks*, up to ``[DONE]``. Of the events that arrive together, neighbours that
    only add to the same text (*text_of*) come as one: each costs every layer above the same, however short it is."""
    async with contextlib.aclosing(_sse_events(chunks)) as events_at_once:
        async for events in events_at_once:
            out: list[Any] = []
            last: _Text | None = None
            done = False
            malformed: Exception | None = None
            for raw in events:
                if done := raw.startswith(b"[DONE]"):
                    break
                try:
                    data = json.loads(raw.decode("utf-8"))  # json.loads on bytes also takes UTF-16 and surrogate bytes
                except (ValueError, RecursionError) as exc:
                    malformed = exc  # raised once what came before it is passed on
                    break
                text = None
                with contextlib.suppress(AttributeError, IndexError, KeyError, TypeError):  # an odd shape is the reader's to judge, in its turn
                    text = text_of(data)
                if text and last and text[0] == last[0]:
                    last[1][last[2]] += text[1][text[2]]
                    continue
                last = text
                out.append(data)
            for data in out:
                yield data
            if malformed:
                raise malformed
            if done:
                # To the end of the body, or the connection cannot carry the next call and each one pays for a new TLS
                # handshake. A provider that leaves the body open is not waited for, and the reply is whole already.
                # anyio's limit, not asyncio's: httpcore protects its closing from the first only, and a connection whose
                # closing is cut short stays in the pool for good.
                with contextlib.suppress(Exception), anyio.move_on_after(0.05):
                    async for _ in events_at_once:
                        pass
                return


def _chat_text(chunk: dict[str, Any]) -> _Text | None:
    """The text of a Chat Completions chunk that holds nothing else `_stream_once` reads."""
    choices = chunk.get("choices")
    if not choices or chunk.get("usage") is not None or chunk.get("error") or choices[0].get("finish_reason"):
        return None
    delta = choices[0].get("delta") or {}
    if not isinstance(delta.get("content"), str) or delta.get("tool_calls") or any(delta.get(f) for f in REASONING_FIELDS):
        return None
    return None, delta, "content"


def _response_text(event: dict[str, Any]) -> _Text | None:
    """The text of a Responses event that only adds some: of the answer, the reasoning, or one call's arguments."""
    kind = event.get("type")
    if not isinstance(kind, str) or not kind.endswith(".delta") or not isinstance(event.get("delta"), str) or event.get("error"):
        return None
    return (kind, event.get("output_index")), event, "delta"


def _is_transient_stream_error(error: Any) -> bool:
    """Whether a stream `error` payload (a dict, an SDK event/error object, or
    an `openai.APIError` raised for one) reports a transient failure."""
    labels: list[Any] = []
    body = getattr(error, "body", None)
    # The SDK hands a gateway's plain-text stream error over as a str `body`.
    texts: list[Any] = [error if isinstance(error, str) else None, body if isinstance(body, str) else None]
    for source in (error, body, body.get("error") if isinstance(body, dict) else None):
        if isinstance(source, dict):
            labels += [source.get("type"), source.get("code")]
            texts.append(source.get("message"))
        elif source is not None and not isinstance(source, str):
            labels += [getattr(source, "type", None), getattr(source, "code", None)]
            texts.append(getattr(source, "message", None))
    codes: list[str] = []
    types: list[str] = []
    for i, v in enumerate(labels):
        if isinstance(v, int) and not isinstance(v, bool):
            v = str(v)
        if not isinstance(v, str):
            continue
        v = v.strip().lower()
        if v in _NON_LABELS or v.startswith("response."):
            continue
        # labels alternate type, code (see the loop above).
        (codes if i % 2 else types).append(v)
    # The code is the specific cause; a generic type ("api_error") must not override it.
    for group in (codes, types):
        if not group:
            continue
        if any(v.isdigit() and int(v) in RETRYABLE_STATUS_CODES for v in group):  # an HTTP status ("500")
            return True
        # A labelled error is judged by its label alone: "invalid_image_url" whose
        # message mentions a connection reset is still the caller's error.
        return any(v.replace("_", "") in _TRANSIENT_STREAM_ERROR_TYPES for v in group if not v.isdigit())
    text = " ".join(t for t in texts if isinstance(t, str)).lower()
    return any(marker in text for marker in _TRANSIENT_STREAM_ERROR_MARKERS)

# Reasoning values a provider may reject outright when it refuses to let
# reasoning be disabled. Matches LangChainTransport._reasoning_mandatory_fallback,
# which bumps off a disabled value rather than clearing the field.
_DISABLED_REASONING_VALUES = ("none", "off", "disabled", "minimal")
_REASONING_BUMP_TARGET = "low"

# Learned request shapes, recorded through `bindings.api_mode_store`. The
# values are the wire vocabulary the host's store persists.
API_MODE_RESPONSES = "responses"
API_MODE_NO_REASONING_WITH_TOOLS = "no_reasoning_with_tools"
API_MODE_REASONING_MANDATORY = "reasoning_mandatory"

_FINISH_REASON_MAP: dict[str | None, StopReason] = {
    "stop": StopReason.END_TURN,
    "tool_calls": StopReason.TOOL_USE,
    "length": StopReason.MAX_TOKENS,
}


_PROVIDER_CODE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def provider_error_code(error: object) -> str | None:
    """The provider's error code (else its type) when it is a short identifier: what a log may say of the provider's
    answer. Its message and body stay out, they can echo the request."""
    if isinstance(error, dict):
        values = (error.get("code"), error.get("type"))
    else:
        values = (getattr(error, "code", None), getattr(error, "type", None))
    for value in values:
        if isinstance(value, str) and _PROVIDER_CODE.fullmatch(value):
            return value
    return None
def _marked(block: dict[str, Any]) -> dict[str, Any]:
    return {**block, OPENAI_BREAKPOINT_PARAM: dict(OPENAI_BREAKPOINT)}


def _system_parts(
    system: str | None, system_blocks: list[str] | None, *, mark_stable: bool, salt: str = "",
) -> list[tuple[str, bool]]:
    """The system prompt as one system message per part, each with whether
    it ends in a cache breakpoint. With one, the stable block is a message
    of its own: on Chat Completions a change later in the same message
    misses the cache even past an explicit breakpoint. ``salt`` opens it
    (``OpenAICachePlan.salt``)."""
    stable, volatile = split_system_prompt(system, system_blocks)
    if salt:
        stable = salt + stable
    if mark_stable and stable:
        return [(stable, True), *([(volatile, False)] if volatile else [])]
    if salt:
        text = "\n\n".join(part for part in (stable, volatile) if part)
    else:
        text = system or "\n\n".join(block for block in system_blocks or [] if block)
    return [(text, False)] if text else []


def _mark_last(item: dict[str, Any], text_type: str) -> None:
    """A breakpoint on the last block of a user or tool item (a chat message,
    or a Responses message or function output); string content becomes the
    one text block it stands for. An assistant item is left alone."""
    if item.get("role") == "assistant" or item.get("type") == "function_call":
        return
    field_name = "output" if item.get("type") == "function_call_output" else "content"
    content = item.get(field_name)
    if isinstance(content, str):
        item[field_name] = [_marked({"type": text_type, "text": content})] if content else content
    elif isinstance(content, list) and content and isinstance(content[-1], dict):
        item[field_name] = [*content[:-1], _marked(content[-1])]


@dataclass
class RequestDefaults:
    """Per-request settings taken off the configured LangChain model.

    These are the knobs `aimodels.get_generator_model` sets on the model object
    (`aimodels.py:1081-1095`) rather than passing per call. `reasoning` and
    `use_responses_api` travel together: for Azure plus a reasoning model,
    `_reasoning_effort_kwargs` returns both, and the Responses API is required
    because Chat Completions rejects reasoning combined with bound tools for the
    gpt-5.x family.
    """

    temperature: float | None = None
    reasoning: dict[str, Any] | None = None
    reasoning_effort: str | None = None
    use_responses_api: bool = False
    model: str = ""
    # The configured model's own output cap; a per-call limit only ever lowers it (P4.17).
    max_tokens: int | None = None

    def _drops_temperature(self) -> bool:
        """gpt-5 (non-chat) rejects temperature on the Responses API unless
        reasoning is off.

        langchain_openai applies the same rule before POSTing
        (`chat_models/base.py`, "Remove temperature parameter for models that
        don't support it in responses API"), so sending it would make our
        request differ from the one the LangChain arm issues -- and 400 on the
        deployment this transport actually targets.

        One deliberate difference: langchain tests the request's `model` field,
        which on Azure carries the DEPLOYMENT name; this tests the model name.
        They coincide on deployments named after their model (the case here),
        and where they don't, testing the model name is the one that matches
        what the service will accept.
        """
        model = self.model or ""
        return (
            self.use_responses_api
            and model.startswith("gpt-5")
            and "chat" not in model
            and (self.reasoning or {}).get("effort") != "none"
        )

    def request_kwargs(self) -> dict[str, Any]:
        """The subset that goes into a request body."""
        out: dict[str, Any] = {}
        if self.temperature is not None and not self._drops_temperature():
            out["temperature"] = self.temperature
        if self.use_responses_api:
            if self.reasoning:
                out["reasoning"] = dict(self.reasoning)
        elif self.reasoning_effort:
            out["reasoning_effort"] = self.reasoning_effort
        return out


def client_timeout(timeout: float | None) -> Any:
    """`timeout` for the SDK client, with a shorter read timeout when
    PIPESHUB_LLM_STALL_TIMEOUT_SECONDS is set.

    The SDK applies one number to every phase, and on a stream the read phase
    is the gap between chunks: a provider connection that stops responding
    holds the turn for the whole of DEFAULT_LLM_TIMEOUT (6 minutes) before the
    SDK's own retry runs. A per-phase limit bounds that stall; the retry then
    usually succeeds in seconds.
    """
    raw = os.getenv("PIPESHUB_LLM_STALL_TIMEOUT_SECONDS", "").strip()
    try:
        stall = float(raw) if raw else 0.0
    except ValueError:
        stall = 0.0
    if timeout is None or stall <= 0 or stall >= timeout:
        return timeout
    import httpx

    # Write and pool too: a stall seen in production ran the full timeout with
    # no read pending -- the large request body was still being sent.
    return httpx.Timeout(timeout, connect=min(15.0, stall), read=stall, write=stall, pool=stall)


_CLIENT_CACHE_MAX = 32
_client_cache: weakref.WeakKeyDictionary[Any, OrderedDict[tuple[Any, ...], Any]] = weakref.WeakKeyDictionary()
_client_cache_lock = threading.Lock()


def shared_client(factory: Callable[..., Any], **client_kwargs: Any) -> Any:
    """An SDK client shared by every transport with the same settings.

    Transports are built per answer; a fresh client per answer meant a new
    connection pool and a new TLS handshake to the provider every time. The
    httpx pool binds to the event loop it is first used on, so clients are
    kept per loop, and built fresh outside one. Evicted clients are not
    closed: an in-flight request may still hold one.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return factory(**client_kwargs)
    # repr: httpx.Timeout is unhashable, and its repr carries every phase.
    key = (factory, tuple(sorted((k, repr(v)) for k, v in client_kwargs.items())))
    with _client_cache_lock:
        clients = _client_cache.setdefault(loop, OrderedDict())
        client = clients.get(key)
        if client is not None:
            clients.move_to_end(key)
            return client
        client = clients[key] = factory(**client_kwargs)
        if len(clients) > _CLIENT_CACHE_MAX:
            clients.popitem(last=False)
        return client


class OpenAITransport(LLMTransport):
    """OpenAI Chat Completions API via the official SDK.

    Install: pip install 'agent-loop[openai]'

    The SDK is used internally to handle SSE parsing and streaming
    tool-call-argument accumulation correctly. It never leaks past this
    class — all callers see only the LLMTransport interface. `base_url`
    lets this same transport talk to any OpenAI-compatible endpoint
    (vLLM, LiteLLM proxy, Azure OpenAI's OpenAI-compat surface, etc.).
    """

    DEFAULT_MODEL = "gpt-4o"
    # A class default: AzureOpenAITransport builds its client without this __init__.
    _keep_state = False

    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_MODEL,
        base_url: str | None = None,
        defaults: "RequestDefaults | None" = None,
        timeout: float | None = None,
        max_retries: int | None = None,
        model_key: str | None = None,
        cache_plan: OpenAICachePlan | None = None,
        on_cache_rejected: Callable[[frozenset[str]], None] | None = None,
        http_client: Any | None = None,
    ) -> None:
        super().__init__()
        try:
            import openai as _openai
        except ImportError as exc:
            raise ImportError(
                "openai SDK is required for OpenAITransport. "
                "Install it with: pip install 'agent-loop[openai]'"
            ) from exc
        self._openai = _openai
        self._model = model
        self._defaults = defaults or RequestDefaults(model=model)
        self._model_key = model_key
        client_kwargs: dict[str, Any] = {"api_key": api_key}
        if base_url:
            client_kwargs["base_url"] = base_url
        # Unset, the SDK applies its own (longer) default; LangChain pins
        # DEFAULT_LLM_TIMEOUT, so a slow turn has to fail at the same point.
        if timeout is not None:
            client_kwargs["timeout"] = client_timeout(timeout)
        if max_retries is not None:
            client_kwargs["max_retries"] = max_retries
        # A caller-supplied httpx client carries whatever it was configured with
        # (an egress guard, request hooks); the SDK does not close it.
        if http_client is not None:
            client_kwargs["http_client"] = http_client
        self._client = shared_client(_openai.AsyncOpenAI, **client_kwargs)
        connections.install(getattr(self._client, "_client", None))
        self._init_prompt_cache(cache_plan, on_cache_rejected)
        # Cumulative usage across all calls on this transport instance —
        # diagnostic only; see AnthropicTransport's equivalent fields.
        self.total_input_tokens: int = 0
        self.total_output_tokens: int = 0
        self.total_llm_calls: int = 0
        self.total_cache_read_tokens: int = 0
        self.total_cache_write_tokens: int = 0

    @property
    @override
    def accepts_output_limit(self) -> bool:
        return True

    def _limit_kwargs(self, limit: int | None, field: str) -> dict[str, Any]:
        """The output limit on this wire's field: ``max_completion_tokens`` (Chat, which counts reasoning) or
        ``max_output_tokens`` (Responses). Nothing without a limit, so such a request is unchanged."""
        if limit is None:
            return {}
        return {field: within(self._defaults.max_tokens, limit)}

    @override
    def keep_provider_state(self) -> bool:
        """Responses requests only: Chat Completions has no reasoning to send back."""
        self._keep_state = True
        return True

    @classmethod
    def from_langchain_model(
        cls, llm: Any, model_name: str = "", model_key: str | None = None,
        cache_plan: OpenAICachePlan | None = None,
        on_cache_rejected: Callable[[frozenset[str]], None] | None = None,
        http_client: Any | None = None,
    ) -> "OpenAITransport":
        """Build from an already-configured `ChatOpenAI`.

        Same contract as `AzureOpenAITransport.from_langchain_model`: read every
        knob off the model the LangChain path already uses, not just the
        credentials. `aimodels.get_generator_model` bakes temperature, timeout
        and the reasoning configuration into the model object, and for a gpt-5
        model `_reasoning_effort_kwargs` also sets `use_responses_api`, so a
        transport that copied only the api key would quietly send Chat
        Completions with no reasoning -- the exact drift this contract exists to
        prevent.
        """
        def _val(name: str) -> str:
            raw = getattr(llm, name, None)
            secret = getattr(raw, "get_secret_value", None)
            return (secret() if callable(secret) else raw) or ""  # pyright: ignore[reportReturnType]

        api_key = _val("openai_api_key")
        if not api_key:
            raise ValueError(
                f"{type(llm).__name__} has no openai_api_key; the direct OpenAI "
                "transport only supports ChatOpenAI-configured models"
            )
        resolved_model = model_name or getattr(llm, "model_name", "") or cls.DEFAULT_MODEL

        reasoning = getattr(llm, "reasoning", None)
        defaults = RequestDefaults(
            temperature=getattr(llm, "temperature", None),
            reasoning=reasoning if isinstance(reasoning, dict) else None,
            reasoning_effort=getattr(llm, "reasoning_effort", None),
            use_responses_api=bool(getattr(llm, "use_responses_api", False)),
            model=resolved_model,
            max_tokens=_int_or_none(getattr(llm, "max_tokens", None)),
        )
        timeout = getattr(llm, "request_timeout", None)
        if timeout is None:
            timeout = getattr(llm, "timeout", None)
        max_retries = getattr(llm, "max_retries", None)
        base_url = _val("openai_api_base") or None

        return cls(
            api_key=api_key,
            model=resolved_model,
            base_url=base_url,
            defaults=defaults,
            timeout=timeout if isinstance(timeout, (int, float)) else None,
            max_retries=max_retries if isinstance(max_retries, int) else None,
            model_key=model_key,
            cache_plan=cache_plan,
            on_cache_rejected=on_cache_rejected,
            http_client=http_client,
        )

    def _init_prompt_cache(
        self, cache_plan: OpenAICachePlan | None, on_cache_rejected: Callable[[frozenset[str]], None] | None,
    ) -> None:
        # What to ask the endpoint to cache, decided by the caller from the
        # shared policy (`transport/prompt_cache.py`); each part is dropped for
        # good once the endpoint rejects it.
        self._cache_plan = cache_plan or OpenAICachePlan()
        self._on_cache_rejected = on_cache_rejected
        # Set once the endpoint refused ``parallel_tool_calls`` (WP56-PTC): the gateway keeps one transport per
        # configured model and key, so later calls on the route go without it from the start.
        self._parallel_refused = False

    @property
    def _cache_kwargs(self) -> dict[str, str]:
        return self._cache_plan.kwargs

    def _drop_cache_params(self, exc: Exception) -> bool:
        """Whether `exc` is the endpoint refusing a cache parameter this
        transport sends; if so, later requests (the retry included) go without
        the ones it named."""
        refused = refused_cache_params(exc, self._cache_plan.sent_params)
        if not refused:
            return False
        logger.warning(
            "%s: prompt-cache parameters %s rejected; resending without them: %s",
            type(self).__name__, sorted(refused), exc,
        )
        self._cache_plan = self._cache_plan.without(refused)
        if self._on_cache_rejected is not None:
            self._on_cache_rejected(refused)
        return True

    def _drop_parallel_tool_calls(self, exc: Exception) -> bool:
        """Whether `exc` is the endpoint refusing the ``parallel_tool_calls`` this call carried (some models and
        OpenAI-compatible hosts take no such parameter); if so, the retry and every later call go without it."""
        if self._parallel_refused or current_call_options().parallel_tool_calls is None:
            return False
        if not is_prompt_cache_param_conflict(exc, {PARALLEL_TOOL_CALLS}):
            return False
        logger.warning("%s: parallel_tool_calls rejected; resending without it: %s", type(self).__name__, exc)
        self._parallel_refused = True
        return True

    def _drop_refused_params(self, exc: Exception) -> bool:
        return self._drop_cache_params(exc) or self._drop_parallel_tool_calls(exc)

    @property
    def provider(self) -> str:
        return "openai"

    @property
    @override
    def provider_state_wire(self) -> str | None:
        """Reasoning items go back on the Responses wire only: Chat Completions has no field for them."""
        return OPENAI_RESPONSES if self._keep_state and self._wants_responses() else None

    @property
    @override
    def honoured_call_options(self) -> frozenset[str]:
        """``parallel_tool_calls`` on both wires until the endpoint refuses it; ``prompt_cache_key`` only where the
        cache policy sends one (an OpenAI or Azure host that has not rejected it)."""
        honoured = set[str]() if self._parallel_refused else {PARALLEL_TOOL_CALLS}
        if PROMPT_CACHE_KEY in self._cache_kwargs:
            honoured.add(PROMPT_CACHE_KEY)
        return frozenset(honoured)

    def _call_cache_kwargs(self) -> dict[str, str]:
        """The cache parameters, with the call's own key (the model gateway's, scoped to the org) in place of this
        transport's default; nothing where the policy sends nothing."""
        key = current_call_options().cache_key
        if key and PROMPT_CACHE_KEY in self._cache_kwargs:
            return {**self._cache_kwargs, PROMPT_CACHE_KEY: key}
        return self._cache_kwargs

    def _call_tool_kwargs(self) -> dict[str, Any]:
        """What the caller asked about its tools: sent only when it asked and the endpoint takes it, so every other
        request is unchanged."""
        parallel = current_call_options().parallel_tool_calls
        return {} if parallel is None or self._parallel_refused else {PARALLEL_TOOL_CALLS: parallel}

    @property
    def model_name(self) -> str:
        return self._model

    # ------------------------------------------------------------------
    # Message / tool formatting helpers
    # ------------------------------------------------------------------

    def _format_message(self, msg: Message) -> dict[str, Any]:
        """Convert a framework Message to an OpenAI chat message dict."""
        msg = as_sent(msg)
        if isinstance(msg, ToolMessage):
            # Chat Completions refuses an image on any non-`user` message ("Image URLs are only allowed for messages
            # with role 'user'"): the images go in the user message `_format_messages` places after the results.
            return {"role": "tool", "tool_call_id": msg.tool_call_id, "content": tool_result_text(msg)}
        if msg.role == MessageRole.ASSISTANT:
            return {
                "role": "assistant",
                "content": msg.text or None,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)},
                    }
                    for tc in msg.tool_calls or []
                ] or None,
            }
        content = msg.content
        if isinstance(content, list):
            blocks = self._format_content_blocks(content)
            # Only send the array form when it carries something a plain string
            # cannot: an image. Text-only messages stay strings, which is what
            # every existing test and prompt cache expects.
            if any(b["type"] != "text" for b in blocks):
                return {"role": msg.role.value, "content": blocks}
            content = " ".join(b["text"] for b in blocks)
        return {"role": msg.role.value, "content": content or ""}

    @staticmethod
    def _format_content_blocks(parts: list[Any]) -> list[dict[str, Any]]:
        """`list[Part]` into Chat Completions content blocks.

        ImageParts used to be flattened away here by `getattr(p, "text", "")`,
        which silently dropped every attached image -- the model answered about
        a picture it never received.
        """
        from harness_core.kernel.core.messages import image_data_url

        blocks: list[dict[str, Any]] = []
        for part in parts:
            if getattr(part, "type", None) == "image" and getattr(part, "source", None):
                blocks.append({
                    "type": "image_url",
                    "image_url": {"url": image_data_url(part.source)},
                })
                continue
            text = getattr(part, "text", "")
            if text:
                blocks.append({"type": "text", "text": text})
        return blocks

    def _format_messages(
        self, messages: list[Message], system: str | None, system_blocks: list[str] | None = None,
        *, cache_markers: bool = True,
    ) -> list[dict[str, Any]]:
        plan = self._cache_plan if cache_markers else OpenAICachePlan()
        formatted = [
            {"role": "system", "content": [_marked({"type": "text", "text": text})] if marked else text}
            for text, marked in _system_parts(
                system, system_blocks, mark_stable=plan.breakpoint, salt=call_cache_salt(self._cache_plan.salt),
            )
        ]
        relocated = relocated_images(messages)
        for index, msg in enumerate(messages):
            entry = self._format_message(msg)
            if entry["role"] == "assistant" and not entry["content"] and not entry["tool_calls"]:
                # An empty reply (no text, no tool calls) has nothing to replay;
                # the API rejects an assistant message with neither content nor
                # tool_calls with a 400.
                logger.debug("openai: skipped an empty assistant turn")
            else:
                formatted.append(entry)
            if moved := relocated.get(index):
                formatted.append(self._format_message(relocated_message(moved)))
        if plan.last_message and messages and formatted:
            _mark_last(formatted[-1], "text")
        return formatted

    # ------------------------------------------------------------------
    # Responses API
    #
    # A different wire shape, not a variant: `input` instead of `messages`,
    # flat tools, renamed usage fields, no finish_reason. Reasoning models on
    # Azure require it, because Chat Completions rejects reasoning combined
    # with bound tools for the gpt-5.x family.
    # ------------------------------------------------------------------

    def _wants_responses(self) -> bool:
        """Whether requests should go to the Responses API.

        Taken from the captured configuration, never re-derived:
        `aimodels._reasoning_effort_kwargs` has already folded the model-name
        heuristic and the learned API-mode fact into `use_responses_api`.
        Recomputing it here would be a second source of truth that drifts from
        the LangChain arm the first time either rule changes. Defaults to False
        for a transport constructed without a configured model.
        """
        return self._defaults.use_responses_api

    def _responses_model_id(self) -> str:
        """Value for the `model` field on a Responses request."""
        return self._model

    def _build_responses_kwargs(
        self,
        messages: list[Message],
        tools: list[ToolSchema] | None,
        system: str | None,
        system_blocks: list[str] | None,
        stream: bool,
        limit: int | None = None,
        tool_choice: ToolChoice | None = None,
    ) -> dict[str, Any]:
        system_items = [
            {"type": "message", "role": "system",
             "content": [_marked({"type": "input_text", "text": text})] if marked else text}
            for text, marked in _system_parts(
                system, system_blocks, mark_stable=self._cache_plan.breakpoint, salt=call_cache_salt(self._cache_plan.salt),
            )
        ]
        items = format_responses_input(messages, None, keep_state=self._keep_state)
        if self._cache_plan.last_message and items:
            _mark_last(items[-1], "input_text")
        kwargs: dict[str, Any] = {
            "model": self._responses_model_id(),
            "input": [*system_items, *items],
            # Every request carries its whole history and nothing reads a stored response back;
            # the API's default (store: true) would keep each conversation at the vendor.
            "store": False,
            **self._default_request_kwargs(),
            **self._limit_kwargs(limit, "max_output_tokens"),
            **self._call_cache_kwargs(),
        }
        if self._keep_state:
            # With store false, the encrypted reasoning is the only way to hand it back.
            kwargs["include"] = ["reasoning.encrypted_content"]
        formatted_tools = format_responses_tools(tools)
        if formatted_tools:
            kwargs["tools"] = formatted_tools
            if tool_choice == "none":
                kwargs["tool_choice"] = "none"
            kwargs.update(self._call_tool_kwargs())
        if stream:
            # No stream_options: include_usage is Chat-Completions-only, and
            # usage always arrives on response.completed.
            kwargs["stream"] = True
        return kwargs

    async def _complete_responses(
        self,
        messages: list[Message],
        tools: list[ToolSchema] | None = None,
        system: str | None = None,
        system_blocks: list[str] | None = None,
        limit: int | None = None,
        *,
        tool_choice: ToolChoice | None = None,
    ) -> ModelResponse:
        kwargs = self._build_responses_kwargs(
            messages, tools, system, system_blocks, stream=False, limit=limit, tool_choice=tool_choice,
        )
        try:
            response = await self._create_response(kwargs)
        except Exception as exc:
            raise self._wrap_error(exc, "complete") from exc

        message = parse_responses_output(response, keep_state=self._keep_state)
        usage = self._record_usage(*responses_usage_fields(response), reasoning=responses_reasoning_tokens(response))
        self._check_responses_output(response, message, usage, "complete")
        stop_reason = stop_reason_from_responses(response, bool(message.tool_calls))
        if stop_reason == StopReason.MAX_TOKENS:
            message.truncated = True
        return ModelResponse(
            message=message, usage=usage, stop_reason=stop_reason,
            model=self._responses_model_id(),
        )

    async def _create_response(self, kwargs: dict[str, Any]) -> Any:
        """One non-streaming Responses call. Split out so a transport with a
        different client (`litellm.py`) swaps only the wire call."""
        body = self._encoded_body(kwargs)
        if body is None:
            return await self._client.responses.create(**kwargs)
        from openai._base_client import make_request_options
        from openai.types.responses import Response

        return await self._client.post(
            "/responses", content=body, cast_to=Response,
            options=make_request_options(security={"bearer_auth": True}),
        )

    def _open_responses_stream(self, kwargs: dict[str, Any]) -> Any:
        """`responses.with_streaming_response.create(**kwargs)`, sending
        `kwargs` pre-encoded when it can be."""
        body = self._encoded_body(kwargs)
        if body is None:
            return self._client.responses.with_streaming_response.create(**kwargs)
        from openai import AsyncStream
        from openai._base_client import make_request_options
        from openai._constants import RAW_RESPONSE_HEADER
        from openai._response import AsyncResponseContextManager
        from openai.types.responses import Response, ResponseStreamEvent

        # Same options `with_streaming_response.create` builds; only the body
        # differs, so auth, retries, timeouts and status errors are the SDK's.
        return AsyncResponseContextManager(self._client.post(
            "/responses", content=body, cast_to=Response, stream=True,
            stream_cls=AsyncStream[ResponseStreamEvent],
            options=make_request_options(
                extra_headers={RAW_RESPONSE_HEADER: "stream"}, security={"bearer_auth": True},
            ),
        ))

    def _encoded_body(self, kwargs: dict[str, Any]) -> bytes | None:
        """The request body as JSON bytes, or None to let the SDK build it.

        `responses.create` walks the whole input through its type transform and
        then encodes it with stdlib json; on a long agent turn that is ~23 ms of
        CPU per answer. The kwargs here are already plain JSON data (no aliased
        or base64-formatted fields on the Responses params), so the transform is
        a no-op for them. None for a client that is not the SDK's (test stubs)
        and for data the encoder refuses (non-str keys, NaN or infinity, text
        that is not valid UTF-8): the SDK path then builds the body as before.
        """
        if not isinstance(self._client, self._openai.AsyncOpenAI):
            return None
        if any(not isinstance(key, str) for key in kwargs):
            return None
        try:
            return json.dumps(kwargs, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
        except (TypeError, ValueError, RecursionError):
            return None

    async def _raw_response_events(self, kwargs: dict[str, Any]) -> AsyncIterator[Any]:
        """Responses stream events as `RawEvent`, skipping the SDK's per-event
        pydantic validation (see `RawEvent` for why -- ~12% of query CPU).

        `with_streaming_response` and `iter_bytes` are public SDK API; only the
        cast to `ResponseStreamEvent` is bypassed. HTTP, auth and retries still
        come from the SDK; SSE framing is `_sse_events`, which reads events as the
        SDK's `SSEDecoder` does.

        Two behaviours of `AsyncStream.__stream__` are reproduced deliberately:

        * A non-2xx raises on entering the context manager, before any event is
          yielded (`_base_client.py`, `_make_status_error_from_response`, after
          its own retry loop). `AzureOpenAITransport.stream` refuses to retry a
          request-shape conflict once anything has been emitted, so an error
          arriving late instead of early would silently disable that recovery.
        * An event carrying `error` raises rather than ending the stream, or a
          mid-stream failure would look like a short answer.
        """
        async with (
            self._open_responses_stream(kwargs) as response,
            contextlib.aclosing(_sse_payloads(response.iter_bytes(), _response_text)) as payloads,
        ):
            async for data in payloads:
                if isinstance(data, dict) and data.get("error"):
                    error = data["error"]
                    message = error.get("message") if isinstance(error, dict) else None
                    raise TransportError(
                        "OpenAI API error (stream): "
                        f"{message or 'An error occurred during streaming'}",
                        retryable=_is_transient_stream_error(error),
                        provider_code=provider_error_code(error),
                    )
                yield RawEvent(data)

    def _open_chat_stream(self, kwargs: dict[str, Any]) -> Any:
        """A streamed `chat.completions.create(**kwargs)` sent pre-encoded, as `_open_responses_stream` sends a
        Responses request; None to let the SDK build it: a client that is not the SDK's, data the encoder refuses
        (`_encoded_body`), or an Azure client, which routes a chat request to its deployment by the model in the
        JSON body it builds itself."""
        if not isinstance(self._client, self._openai.AsyncOpenAI) or isinstance(
            self._client, self._openai.AsyncAzureOpenAI,
        ):
            return None
        body = self._encoded_body(kwargs)
        if body is None:
            return None
        from openai import AsyncStream
        from openai._base_client import make_request_options
        from openai._constants import RAW_RESPONSE_HEADER
        from openai._response import AsyncResponseContextManager
        from openai.types.chat import ChatCompletion, ChatCompletionChunk

        # The options `chat.completions.create` builds; only the body differs, so auth, retries, timeouts and status
        # errors are the SDK's.
        return AsyncResponseContextManager(self._client.post(
            "/chat/completions", content=body, cast_to=ChatCompletion, stream=True,
            stream_cls=AsyncStream[ChatCompletionChunk],
            options=make_request_options(
                extra_headers={RAW_RESPONSE_HEADER: "stream"}, security={"bearer_auth": True},
            ),
        ))

    async def _raw_chat_chunks(self, opened: Any) -> AsyncIterator[Any]:
        """The chunks of a stream `_open_chat_stream` opened, as `RawChatChunk`, skipping the SDK's per-chunk model
        construction (`AsyncStream` builds a `ChatCompletionChunk` for every token, ~30 ms of CPU per answer on a
        long agent turn). As `AsyncStream.__stream__`: a non-2xx raises on entering, before any chunk, and a chunk
        carrying `error` raises the SDK's `APIError`, so `_wrap_error` sees what it sees from the SDK's stream."""
        async with (
            opened as response,
            contextlib.aclosing(_sse_payloads(response.iter_bytes(), _chat_text)) as payloads,
        ):
            async for data in payloads:
                if isinstance(data, dict) and data.get("error"):
                    error = data["error"]
                    message = error.get("message") if isinstance(error, dict) else None
                    raise self._openai.APIError(
                        message=message if isinstance(message, str) and message else "An error occurred during streaming",
                        request=response.http_request,
                        body=error,
                    )
                yield RawChatChunk(data)

    async def _stream_responses(
        self,
        messages: list[Message],
        tools: list[ToolSchema] | None = None,
        system: str | None = None,
        system_blocks: list[str] | None = None,
        limit: int | None = None,
        *,
        tool_choice: ToolChoice | None = None,
    ) -> AsyncIterator[StreamEvent]:
        kwargs = self._build_responses_kwargs(
            messages, tools, system, system_blocks, stream=True, limit=limit, tool_choice=tool_choice,
        )
        final_response: Any = None
        # Fallback only. The terminal event carries the fully-formed Response,
        # so the same parser as _complete_responses builds the final message;
        # this is used solely when a stream dies before response.completed.
        partial: dict[int, dict[str, Any]] = {}
        streamed: list[str] = []

        try:
            async for event in self._raw_response_events(kwargs):
                etype = getattr(event, "type", "")

                if etype in (EVT_TEXT_DELTA, EVT_REFUSAL_DELTA):
                    delta = getattr(event, "delta", "") or ""
                    if delta:
                        streamed.append(delta)
                        yield TextDeltaEvent(delta=delta)

                elif etype in (EVT_REASONING_DELTA, EVT_REASONING_SUMMARY_DELTA):
                    delta = getattr(event, "delta", "") or ""
                    if delta:
                        yield ThinkingDeltaEvent(delta=delta)

                elif etype == EVT_OUTPUT_ITEM_ADDED:
                    item = getattr(event, "item", None)
                    if getattr(item, "type", None) == "function_call":
                        index = getattr(event, "output_index", 0) or 0
                        call_id = getattr(item, "call_id", None)
                        name = getattr(item, "name", None)
                        partial[index] = {"id": call_id, "name": name, "arguments": ""}
                        # The opener is where the name arrives, and the agent
                        # loop reads it off the FIRST delta for an index to
                        # recognise final_answer. Withholding it until
                        # arguments arrive is what breaks live streaming.
                        yield ToolCallDeltaEvent(
                            index=index, id=call_id, name=name, arguments_delta="",
                        )

                elif etype == EVT_FUNCTION_ARGS_DELTA:
                    index = getattr(event, "output_index", 0) or 0
                    delta = getattr(event, "delta", "") or ""
                    if delta:
                        entry = partial.setdefault(
                            index, {"id": None, "name": None, "arguments": ""}
                        )
                        entry["arguments"] += delta
                        yield ToolCallDeltaEvent(
                            index=index, id=None, name=None, arguments_delta=delta,
                        )

                elif etype in (EVT_COMPLETED, EVT_INCOMPLETE):
                    final_response = getattr(event, "response", None)

                elif etype in (EVT_FAILED, EVT_ERROR):
                    detail = getattr(getattr(event, "response", None), "error", None)
                    raise TransportError(
                        "OpenAI API error (stream): "
                        f"{detail or getattr(event, 'message', event)}",
                        retryable=_is_transient_stream_error(detail or event),
                        provider_code=provider_error_code(detail) or provider_error_code(
                            {"code": getattr(event, "code", None)}
                        ),
                    )
        except TransportError:
            raise
        except Exception as exc:
            raise self._wrap_error(exc, "stream") from exc

        if final_response is not None:
            message = parse_responses_output(final_response, keep_state=self._keep_state)
            usage = self._record_usage(
                *responses_usage_fields(final_response), reasoning=responses_reasoning_tokens(final_response)
            )
            self._check_responses_output(final_response, message, usage, "stream")
            stop_reason = stop_reason_from_responses(final_response, bool(message.tool_calls))
        else:
            # Stream ended without a terminal event; salvage what arrived.
            salvaged: list[ToolCall] = []
            for idx, entry in sorted(partial.items()):
                salvaged.append(
                    normalise_tool_call(
                        entry["id"] or f"call_{idx}", entry["name"] or "", entry["arguments"]
                    )
                )
            message = AssistantMessage(content=None, tool_calls=salvaged or None)  # pyright: ignore[reportArgumentType]
            usage = TokenUsage()
            stop_reason = StopReason.TOOL_USE if salvaged else StopReason.END_TURN

        check_reply_end(
            "OpenAI API error (stream)",
            AssistantMessage(content="".join(streamed), tool_calls=message.tool_calls),  # pyright: ignore[reportArgumentType]
            model=self._responses_model_id(), address=f'{getattr(self._client, "base_url", "")}responses',
            ended=final_response is not None, tool_choice=tool_choice,
        )
        if stop_reason == StopReason.MAX_TOKENS:
            message.truncated = True
        yield StreamCompleteEvent(
            response=ModelResponse(
                message=message, usage=usage, stop_reason=stop_reason,
                model=self._responses_model_id(),
            )
        )

    def _default_request_kwargs(self) -> dict[str, Any]:
        """Settings applied to every request, on top of the per-call arguments.

        Empty for a transport built without a configured model; populated from
        `RequestDefaults` when one was captured, so all three request builders
        pick it up without each having to remember.
        """
        return self._defaults.request_kwargs()

    def _format_tools(self, tools: list[ToolSchema] | None) -> list[dict] | None:
        """Our internal, provider-agnostic `ToolSchema` into OpenAI's
        function-calling shape."""
        if not tools:
            return None
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.input_schema or {"type": "object", "properties": {}},
                },
            }
            for t in tools
        ]

    def _parse_tool_calls(self, raw_tool_calls: Any) -> list[ToolCall]:
        tool_calls: list[ToolCall] = []
        for tc in raw_tool_calls or []:
            tool_calls.append(
                normalise_tool_call(tc.id, tc.function.name, tc.function.arguments)
            )
        return tool_calls

    def _parse_response(self, choice_message: Any) -> AssistantMessage:
        """Convert an OpenAI SDK response message to a framework AssistantMessage."""
        tool_calls = self._parse_tool_calls(getattr(choice_message, "tool_calls", None))
        text = getattr(choice_message, "content", None)
        return AssistantMessage(content=text, tool_calls=tool_calls or None)  # pyright: ignore[reportArgumentType]

    def _record_usage(
        self, input_tokens: int, output_tokens: int, cache_read: int | None, cache_write: int = 0, *, reasoning: int = 0
    ) -> TokenUsage:
        """Bump the cumulative counters and build the per-call TokenUsage.

        Shared by both API shapes: the Responses API names every usage field
        differently, so only the extraction differs, never the accounting.
        ``cache_read`` None: the server sent no cached-token count (many
        OpenAI-compatible servers), so the cache counts are unknown.
        """
        self.total_input_tokens += input_tokens
        self.total_output_tokens += output_tokens
        self.total_llm_calls += 1
        self.total_cache_read_tokens += cache_read or 0
        self.total_cache_write_tokens += cache_write
        return TokenUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read or 0,
            cache_write_tokens=cache_write,
            reasoning_tokens=reasoning,
            cache_reported=cache_read is not None,
        )

    @staticmethod
    def _chat_stop_reason(finish_reason: str | None, has_tool_calls: bool) -> StopReason:
        """Chat Completions finish_reason -> StopReason, ordered as
        LangChainTransport orders it (`langchain_transport.py:484,414-423`):
        truncation first, then tool calls, then the literal mapping.

        Tool calls have to beat a missing/unknown finish_reason, or a provider
        that omits it turns a turn holding tool calls into END_TURN and the
        loop stops with the calls unexecuted.
        """
        if finish_reason == "length":
            return StopReason.MAX_TOKENS
        if has_tool_calls:
            return StopReason.TOOL_USE
        return _FINISH_REASON_MAP.get(finish_reason, StopReason.END_TURN)

    def _usage_from(self, response: Any) -> TokenUsage:
        usage = getattr(response, "usage", None)

        def _int_field(obj: Any, name: str) -> int:
            value = getattr(obj, name, 0) if obj is not None else 0
            return value if isinstance(value, int) and value > 0 else 0

        input_tokens = _int_field(usage, "prompt_tokens")
        output_tokens = _int_field(usage, "completion_tokens")
        details = getattr(usage, "prompt_tokens_details", None)
        cached = _int_field(details, "cached_tokens") if isinstance(getattr(details, "cached_tokens", None), int) else None
        written = _int_field(details, "cache_write_tokens")
        reasoning = _int_field(getattr(usage, "completion_tokens_details", None), "reasoning_tokens")

        return self._record_usage(input_tokens, output_tokens, cached, written, reasoning=reasoning)

    def _check_responses_output(
        self, response: Any, message: AssistantMessage, usage: TokenUsage, context: str,
    ) -> None:
        if message.text or message.tool_calls:
            return
        reason = getattr(getattr(response, "incomplete_details", None), "reason", None)
        output_types = [
            getattr(item, "type", None) for item in (getattr(response, "output", None) or [])
        ]
        logger.warning(
            "OpenAITransport.%s: model=%s returned no output (response_id=%s status=%s "
            "incomplete_reason=%s output_types=%s input_tokens=%d output_tokens=%d)",
            context, self._model, getattr(response, "id", None),
            getattr(response, "status", None), reason, output_types,
            usage.input_tokens, usage.output_tokens,
        )
        if reason in CONTENT_FILTER_STOP_REASONS:
            raise content_filter_error(context, f"incomplete_details.reason={reason}")

    def _check_chat_output(
        self, message: AssistantMessage, usage: TokenUsage, context: str, *,
        response_id: str | None, finish_reason: str | None,
    ) -> None:
        if message.text or message.tool_calls:
            return
        logger.warning(
            "OpenAITransport.%s: model=%s returned no output (response_id=%s "
            "finish_reason=%s input_tokens=%d output_tokens=%d)",
            context, self._model, response_id, finish_reason,
            usage.input_tokens, usage.output_tokens,
        )
        if finish_reason in CONTENT_FILTER_STOP_REASONS:
            raise content_filter_error(context, f"finish_reason={finish_reason}")

    def _wrap_error(self, exc: Exception, context: str) -> TransportError:
        status_code = getattr(exc, "status_code", None)
        failed = transport_error(
            f"OpenAI API error ({context}): {exc}",
            exc,
            status_code=status_code,
            network=(self._openai.APIConnectionError,),
        )
        if status_code is None and not failed.retryable and _is_transient_stream_error(exc):
            # The SDK raises an `error` event inside a 200 stream as a bare `APIError`.
            failed = TransportError(str(failed), status_code=None, retryable=True)
        failed.provider_code = provider_error_code({"code": getattr(exc, "code", None)}) or provider_error_code(
            {"type": getattr(exc, "type", None)}
        )
        return failed

    # ------------------------------------------------------------------
    # Public LLMTransport interface
    # ------------------------------------------------------------------

    # `complete`/`stream` below wrap these with the one-shot request-shape
    # retry. Split rather than inlined so the retry can re-run the whole request
    # without recursing into itself.
    async def _complete_once(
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
        if self._wants_responses():
            return await self._complete_responses(
                messages, tools=tools, system=system, system_blocks=system_blocks, limit=max_output_tokens,
                tool_choice=tool_choice,
            )
        resolved_model = model or self._model
        kwargs: dict[str, Any] = {
            "model": resolved_model,
            "messages": self._format_messages(messages, system, system_blocks),
            **self._default_request_kwargs(),
            **self._limit_kwargs(max_output_tokens, "max_completion_tokens"),
            **self._call_cache_kwargs(),
        }
        formatted_tools = self._format_tools(tools)
        if formatted_tools:
            kwargs["tools"] = formatted_tools
            if tool_choice == "none":
                kwargs["tool_choice"] = "none"
            kwargs.update(self._call_tool_kwargs())
        if effort:
            # o-series/gpt-5-series "reasoning effort" knob — accepted as a
            # no-op parameter by models that don't support it.
            kwargs["reasoning_effort"] = effort
        # thinking_budget has no Chat Completions equivalent — no-op, kept
        # for interface parity with AnthropicTransport.

        try:
            response = await self._client.chat.completions.create(**kwargs)
        except Exception as exc:
            raise self._wrap_error(exc, "complete") from exc

        usage = self._usage_from(response)
        message = self._parse_response(response.choices[0].message)
        finish_reason = getattr(response.choices[0], "finish_reason", None)
        self._check_chat_output(
            message, usage, "complete", response_id=getattr(response, "id", None),
            finish_reason=finish_reason,
        )
        stop_reason = self._chat_stop_reason(finish_reason, bool(message.tool_calls))
        if stop_reason == StopReason.MAX_TOKENS:
            message.truncated = True
        return ModelResponse(message=message, usage=usage, stop_reason=stop_reason, model=resolved_model)

    async def complete_structured(
        self,
        messages: list[Message],
        output_schema: dict,
        system: str | None = None,
        model: str | None = None,
        max_output_tokens: int | None = None,
    ) -> StructuredResponse:
        """Force structured JSON output using the tool-call trick (same
        approach as AnthropicTransport.complete_structured)."""
        tool_def = {
            "type": "function",
            "function": {
                "name": "structured_output",
                "description": "Return the structured result.",
                "parameters": output_schema,
            },
        }
        resolved_model = model or self._model
        kwargs: dict[str, Any] = {
            "model": resolved_model,
            # Unmarked, as on the LangChain arm: this call sends no cache kwargs
            # and has no refusal retry, so a refused breakpoint would fail it.
            "messages": self._format_messages(messages, system, cache_markers=False),
            "tools": [tool_def],
            "tool_choice": {"type": "function", "function": {"name": "structured_output"}},
            **self._default_request_kwargs(),
            **self._limit_kwargs(max_output_tokens, "max_completion_tokens"),
        }

        try:
            response = await self._client.chat.completions.create(**kwargs)
        except Exception as exc:
            raise self._wrap_error(exc, "complete_structured") from exc

        usage = self._usage_from(response)
        message = response.choices[0].message
        for tc in getattr(message, "tool_calls", None) or []:
            if tc.function.name == "structured_output":
                try:
                    data = json.loads(tc.function.arguments)
                except (json.JSONDecodeError, ValueError):
                    data = {}
                return StructuredResponse(data=data, usage=usage, model=resolved_model)

        raise TransportError("structured_output tool call not found in response")

    async def _stream_once(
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
        if self._wants_responses():
            async for event in self._stream_responses(
                messages, tools=tools, system=system, system_blocks=system_blocks, limit=max_output_tokens,
                tool_choice=tool_choice,
            ):
                yield event
            return
        resolved_model = model or self._model
        kwargs: dict[str, Any] = {
            "model": resolved_model,
            "messages": self._format_messages(messages, system, system_blocks),
            "stream": True,
            "stream_options": {"include_usage": True},
            **self._default_request_kwargs(),
            **self._limit_kwargs(max_output_tokens, "max_completion_tokens"),
            **self._call_cache_kwargs(),
        }
        formatted_tools = self._format_tools(tools)
        if formatted_tools:
            kwargs["tools"] = formatted_tools
            if tool_choice == "none":
                kwargs["tool_choice"] = "none"
            kwargs.update(self._call_tool_kwargs())
        if effort:
            kwargs["reasoning_effort"] = effort

        text_parts: list[str] = []
        usage = TokenUsage()
        finish_reason: str | None = None
        response_id: str | None = None
        # Tool call deltas arrive fragmented across chunks, indexed by
        # position in the assistant's tool_calls list — accumulate by
        # index until the stream ends, same pattern every OpenAI streaming
        # client uses for function calling.
        tool_call_accum: dict[int, dict[str, Any]] = {}

        try:
            opened = self._open_chat_stream(kwargs)
            stream = (
                self._raw_chat_chunks(opened) if opened is not None
                else await self._client.chat.completions.create(**kwargs)
            )
            async for chunk in stream:
                response_id = response_id or getattr(chunk, "id", None)
                if getattr(chunk, "usage", None) is not None:
                    usage = self._usage_from(chunk)
                if not chunk.choices:
                    continue
                if chunk.choices[0].finish_reason:
                    finish_reason = chunk.choices[0].finish_reason
                delta = chunk.choices[0].delta
                # Reasoning text is not a declared field on ChoiceDelta, but the
                # SDK models allow extras, so providers that emit it (Azure
                # gpt-5.x, vLLM's reasoning parsers under either name) surface it
                # here. Yielded before content so the agent loop closes its
                # reasoning block on the first text delta.
                reasoning_delta = _reasoning_delta(delta)
                if reasoning_delta:
                    yield ThinkingDeltaEvent(delta=reasoning_delta)
                if delta.content:
                    text_parts.append(delta.content)
                    yield TextDeltaEvent(delta=delta.content)
                for tc_delta in delta.tool_calls or []:
                    entry = tool_call_accum.setdefault(
                        tc_delta.index, {"id": None, "name": None, "arguments": ""}
                    )
                    if tc_delta.id:
                        entry["id"] = tc_delta.id
                    if tc_delta.function and tc_delta.function.name:
                        entry["name"] = tc_delta.function.name
                    args_delta = ""
                    if tc_delta.function and tc_delta.function.arguments:
                        args_delta = tc_delta.function.arguments
                        entry["arguments"] += args_delta
                    # The agent loop decides whether a call is final_answer from
                    # `name` on the FIRST delta it sees for an index, and streams
                    # the answer live off that.
                    #
                    # Azure opens a tool call with a metadata-only chunk -- name
                    # and id set, arguments "" -- verified against the live
                    # service. Skipping empty-argument fragments therefore threw
                    # the name away and the first delta the loop saw carried
                    # name=None, so final_answer went unrecognised and the answer
                    # only appeared once the turn ended.
                    #
                    # id/name still carry what THIS fragment carried; providers
                    # send them once and omit them afterwards.
                    fragment_name = tc_delta.function.name if tc_delta.function else None
                    if args_delta or fragment_name or tc_delta.id:
                        yield ToolCallDeltaEvent(
                            index=tc_delta.index or 0,
                            id=tc_delta.id,
                            name=fragment_name,
                            arguments_delta=args_delta or "",
                        )
        except Exception as exc:
            raise self._wrap_error(exc, "stream") from exc

        final_tool_calls: list[ToolCall] = []
        for idx, entry in sorted(tool_call_accum.items()):
            final_tool_calls.append(
                normalise_tool_call(
                    entry["id"] or f"call_{idx}", entry["name"] or "", entry["arguments"]
                )
            )
        final_text = "".join(text_parts) or None
        message = AssistantMessage(content=final_text, tool_calls=final_tool_calls or None)  # pyright: ignore[reportArgumentType]
        self._check_chat_output(
            message, usage, "stream", response_id=response_id, finish_reason=finish_reason,
        )
        # The usage follows the whole text: a server that sent it finished, and only left out the reason.
        if finish_reason or not (usage.input_tokens or usage.output_tokens):
            check_reply_end(
                "OpenAI API error (stream)", message, model=resolved_model,
                address=f'{getattr(self._client, "base_url", "")}chat/completions', ended=bool(finish_reason),
                tool_choice=tool_choice,
            )
        stop_reason = self._chat_stop_reason(finish_reason, bool(final_tool_calls))
        if stop_reason == StopReason.MAX_TOKENS:
            message.truncated = True
        yield StreamCompleteEvent(
            response=ModelResponse(message=message, usage=usage, stop_reason=stop_reason, model=resolved_model)
        )

    # -- request-shape recovery -------------------------------------------
    #
    # LangChainTransport retries once against a differently-configured model
    # copy. There is no model object here, so the equivalent is retrying the
    # same call with the offending parameter adjusted.

    def _shape_fallback(self, exc: Exception) -> str | None:
        """Adjust this transport's request shape after a provider rejection.

        Mirrors `LangChainTransport._api_shape_fallback`: the direction is
        decided by our own current state rather than by reading more out of the
        error text. Returns the API mode worth recording if the retry
        succeeds, or None when the error is not a shape conflict or nothing can
        be adjusted -- a marker match with no available adjustment means the 400
        has some other cause and retrying would just repeat it.

        Mutates `self._defaults`, so the retry and every later call on this
        instance use the working shape. That is the same pinning LangChain does
        by swapping in the fallback model copy.
        """
        d = self._defaults
        if is_api_shape_conflict(exc):
            if d.use_responses_api:
                # The Responses attempt itself was rejected. Keep the tools --
                # a turn that needs one must still get it -- and drop reasoning.
                d.use_responses_api = False
                d.reasoning = None
                d.reasoning_effort = None
                return API_MODE_NO_REASONING_WITH_TOOLS
            # Tools refused on Chat Completions: this deployment wants the
            # Responses API for them. Usually reasoning was set; a model that
            # reasons by default (Azure's gpt-6) is refused without it, and
            # then keeps its own default effort there, as on the LangChain arm.
            effort = d.reasoning_effort or (d.reasoning or {}).get("effort")
            d.use_responses_api = True
            d.reasoning = {"effort": effort} if effort else None
            d.reasoning_effort = None
            return API_MODE_RESPONSES
        if is_reasoning_mandatory_conflict(exc):
            current = (d.reasoning or {}).get("effort") or d.reasoning_effort
            # Only bump off an explicitly disabled value, like LangChain. Bumping
            # when nothing was configured would turn reasoning ON for a caller
            # who never asked for it.
            if current is None or str(current).lower() not in _DISABLED_REASONING_VALUES:
                return None
            if d.use_responses_api:
                d.reasoning = {"effort": _REASONING_BUMP_TARGET}
            else:
                d.reasoning_effort = _REASONING_BUMP_TARGET
            return API_MODE_REASONING_MANDATORY
        return None

    async def _record_api_mode(self, mode: str) -> None:
        """Persist a learned shape once a retry has actually succeeded, so
        `aimodels.get_generator_model` builds the model that way from the start
        on later requests -- and so the LangChain arm learns it too.

        A no-op when no store is bound or initialised, or no `model_key` was
        threaded through, matching `LangChainTransport._record_api_mode`. The
        in-request retry above applies either way.
        """
        provider = bindings.current().api_mode_store
        if provider is None:
            return
        try:
            store = provider()
        except Exception:
            return
        if store is None or not self._model_key:
            return
        try:
            # keyed on the configured model name, not the deployment
            await store.record(self._model_key, self._model, mode)
        except Exception as exc:
            logger.warning("Could not record learned api mode %s: %s", mode, exc)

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
        """Resent without each parameter the endpoint refuses (each refusal shrinks
        what is sent, so this ends), and once on a request-shape conflict."""
        mode: str | None = None
        while True:
            try:
                result = await self._complete_once(
                    messages=messages, tools=tools, system=system, model=model,
                    thinking_budget=thinking_budget, effort=effort,
                    system_blocks=system_blocks, max_output_tokens=max_output_tokens, tool_choice=tool_choice,
                )
                break
            except Exception as exc:
                if self._drop_refused_params(exc):
                    continue
                if mode is not None:
                    raise
                mode = self._shape_fallback(exc)
                if mode is None:
                    raise
        # Only after the retry actually worked -- recording a guess would make
        # every later request build the wrong shape from the start.
        if mode is not None:
            await self._record_api_mode(mode)
        return result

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
        """Stream, resending without each refused cache parameter, and once on
        a request-shape conflict.

        A retry only happens if it fires before anything was yielded --
        re-opening a stream that already emitted deltas would replay them to the
        client.
        """
        mode: str | None = None
        while True:
            emitted = False
            try:
                async for event in self._stream_once(
                    messages=messages, tools=tools, system=system, model=model,
                    thinking_budget=thinking_budget, effort=effort,
                    system_blocks=system_blocks, max_output_tokens=max_output_tokens, tool_choice=tool_choice,
                ):
                    emitted = True
                    yield event
                break
            except Exception as exc:
                # Retrying after deltas reached the client would replay them.
                if emitted:
                    if isinstance(exc, TransportError):
                        # Same as constructing it with `partial_output=True`: not
                        # retryable until the agent retracts what was shown.
                        exc.partial_output = True
                        exc.retryable = False
                    raise
                if self._drop_refused_params(exc):
                    continue
                if mode is not None:
                    raise
                mode = self._shape_fallback(exc)
                if mode is None:
                    raise
        if mode is not None:
            await self._record_api_mode(mode)


class RawChatChunk:
    """Attribute view over a decoded Chat Completions chunk, read as the SDK's models read: a field the chunk leaves
    out is None (a delta carries `content` or `tool_calls`, rarely both), nested objects and lists are wrapped on
    access. Unlike `RawEvent`, a missing field is not an error: the chunk loop reads fields the SDK models default."""

    __slots__ = ("_data",)

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        return _wrap_chunk_value(self._data.get(name))

    def __repr__(self) -> str:
        return f"RawChatChunk({self._data!r})"


def _wrap_chunk_value(value: Any) -> Any:
    if isinstance(value, dict):
        return RawChatChunk(value)
    if isinstance(value, list):
        return [_wrap_chunk_value(v) for v in value]
    return value


def _reasoning_delta(delta: Any) -> str | None:
    """The delta's reasoning text in the first field of ``REASONING_FIELDS`` that holds some (C13.04)."""
    for name in REASONING_FIELDS:
        value = getattr(delta, name, None)
        if isinstance(value, str) and value:
            return value
    return None


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None
