"""`LangChainTransport`: adapts a LangChain `BaseChatModel` (PipesHub's
existing model layer, covering all 18 configured providers) to agent-loop's
`LLMTransport` ABC.

This is the only place PipesHub's LLM calls flow through agent-loop's model
resolution chain: `ModelSpec(provider="langchain", ...).resolve(registry)`
-> `TransportRegistry.resolve("langchain")` -> this transport -> wrapped in
`TransportModel`. No special-casing anywhere else in the adapter layer or
in agent-loop itself — `Agent`/`LoopStrategy` only ever see a `Model`.

We deliberately keep using LangChain's `BaseChatModel` + `StructuredTool`
here (not agent-loop's own Anthropic/OpenAI transports) per the migration's
design constraint: 18 providers are already wired and etcd-configured
through LangChain, and re-implementing that is out of scope.

Opik note: `OpikTracingTransport` (see `transport/opik_tracing.py`) wraps
THIS class and records its own manual `"llm"` span with a hand-built
message JSON blob — good enough for tool calls/usage, but Opik's frontend
"Pretty" message view is keyed off providers it recognizes from raw
LangChain callback data, which is how the legacy `chatbot.py`/
`utils/streaming.py` path (confirmed rendering the system prompt
correctly) actually gets traced. `_langchain_config()` below attaches
that same native `OpikTracer` callback (see
`opik_tracing.py::build_langchain_opik_callbacks`) to every `ainvoke`/
`astream` call here so agent-loop's LLM calls get that same
well-supported rendering, nested under whatever Opik span/trace is
already active via `opik.context_storage` — additional detail alongside,
not a replacement for, `OpikTracingTransport`'s own summary span.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
from typing import TYPE_CHECKING, Any

from langchain_core.messages import AIMessage

from app.agent_loop_lib.core.exceptions import TOOLS_UNSUPPORTED_CODE, TransportError
from app.agent_loop_lib.core.responses import (
    ModelResponse,
    StopReason,
    StructuredResponse,
    TokenUsage,
)
from app.agent_loop_lib.core.streaming import (
    StreamCompleteEvent,
    StreamEvent,
    TextDeltaEvent,
    ThinkingDeltaEvent,
    ToolCallDeltaEvent,
)
from app.agent_loop_lib.core.tasks import wait_owned
from app.agent_loop_lib.transport.base import LLMTransport
from app.agent_loop_lib.transport.content_filter import (
    CONTENT_FILTER_STOP_REASONS,
    content_filter_error,
    gemini_prompt_block_reason,
)
from app.agent_loop_lib.transport.opik_tracing import build_langchain_opik_callbacks
from app.agent_loop_lib.transport.prompt_cache import (
    REJECTED_CACHE_PARAMS,
    split_system_prompt,
)
from app.agent_loop_lib.transport.provider_conflicts import (
    API_SHAPE_CONFLICT_MARKERS,
    REASONING_MANDATORY_CONFLICT_MARKERS,
    is_api_shape_conflict,
    is_reasoning_mandatory_conflict,
    is_tool_result_image_conflict,
    refused_cache_params,
)
from app.agent_loop_lib.transport.tool_images import has_tool_result_images
from app.agents.agent_loop.converters import (
    convert_assistant_message_from_langchain,
    convert_messages_to_langchain,
    convert_tool_schemas_to_langchain,
    output_schema_to_pydantic_model,
    token_usage_from_ai_message,
)
from app.agents.agent_loop.image_guard import cap_images
from app.agents.agent_loop.langchain_output_limit import limited, output_limit_field
from app.agents.agent_loop.prompt_cache import NoCacheStrategy, cache_target
from app.services.model_identity.transport.client_paths import iter_http_clients
from app.utils.confidence_trailer import parse_confidence_from_answer
from app.utils.embedding_retry import is_quota_exhausted
from app.utils.is_truncated import is_truncated
from app.utils.llm_api_mode_store import (
    REASONING_MANDATORY_FALLBACK_EFFORT,
    LLMApiMode,
    get_llm_api_mode_store,
)
from app.utils.log_redaction import redact_error_for_log
from app.utils.message_chunks import merge_message_chunks_off_loop
from harness_core.models.transports import connections
from harness_core.models.transports.failures import is_retryable
from harness_core.models.transports.joined_texts import join_texts
from harness_core.models.transports.reply_end import check_reply_end

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import BaseMessage

    from app.agent_loop_lib.core.context import CancellationToken
    from app.agent_loop_lib.core.messages import AssistantMessage, Message
    from app.agent_loop_lib.core.tool_schema import ToolChoice, ToolSchema
    from app.agents.agent_loop.prompt_cache import CacheStrategy

logger = logging.getLogger(__name__)

_STOP_REASON_TOOL_CALLS = {"tool_calls", "tool_use"}

# Where a provider says that a reply ended, in the metadata LangChain keeps of it: Chat Completions, Gemini, Mistral,
# Groq and Cohere; Anthropic; Bedrock Converse; Ollama (an older server sends only `done`); the Responses API.
_END_MARKS = ("finish_reason", "stop_reason", "stopReason", "done_reason", "done", "status")
# Gemini's client reports the usage with every chunk; any other's comes after the whole text.
_GEMINI_CLASS_NAME = "ChatGoogleGenerativeAI"

# No HTTP status code means the failure never reached the provider (DNS,
# TCP reset, read timeout, ...) — these are transient by nature and should
# be retried the same way a 429/5xx would be. Since this transport is
# deliberately provider-agnostic (LangChain wraps 18 different provider
# SDKs — openai, anthropic, google, boto3, httpx-based, ...), we can't
# import every SDK's exception hierarchy here; matching on the standard
# library network/timeout errors plus each SDK's consistent
# "*Connection*"/"*Timeout*" naming convention covers the common transient
# cases without a hard dependency on any one provider's package.
# "protocolerror" covers httpx/httpcore's `RemoteProtocolError` — "peer closed
# connection without sending complete message body", the way a gateway
# dropping a stream mid-response actually surfaces. It carries no HTTP status
# and is not an OSError, so without this it read as a permanent failure and a
# transient blip killed the turn instead of being retried.
_NETWORK_ERROR_NAME_HINTS = (
    "connectionerror", "connecttimeout", "readtimeout", "timeouterror",
    "apitimeouterror", "apiconnectionerror", "protocolerror", "incompleteread",
)
# httpx's `NetworkError` family (`ReadError`, `WriteError`, `CloseError`), raised unwrapped from a stream whose
# connection the provider dropped mid-answer; matched by exact class name anywhere in the MRO ("readerror" as a
# substring would also match unrelated names such as a `ThreadError`).
_NETWORK_ERROR_CLASS_NAMES = frozenset({"NetworkError", "ReadError", "WriteError", "CloseError"})

# Substrings providers/gateways actually emit when reasoning + bound function
# tools can't both go through the API shape the request used. Matched
# case-insensitively against `str(exc)` — deliberately loose (not a status
# code check) since these come from very different SDKs (openai, httpx-based
# gateway clients, ...) with no shared exception hierarchy.
# - "please use /v1/responses instead": Chat Completions rejected the
#   combination (the exact case that motivated this — see module docstring).
# - "please use /v1/chat/completions instead": the inverse — a Responses-API
#   attempt landed on a backend that only supports this on Chat Completions.
# - "tool_choice.function": Chat-Completions-shaped tool_choice sent to a
#   Responses-only model/deployment.
# Markers and predicates live in transport/provider_conflicts.py so the direct
# SDK transport recovers from exactly the same errors this one does.
_API_SHAPE_CONFLICT_MARKERS = API_SHAPE_CONFLICT_MARKERS
_REASONING_MANDATORY_CONFLICT_MARKERS = REASONING_MANDATORY_CONFLICT_MARKERS
_is_api_shape_conflict = is_api_shape_conflict
_is_reasoning_mandatory_conflict = is_reasoning_mandatory_conflict
_is_tool_result_image_conflict = is_tool_result_image_conflict


def _error_type(error: object) -> str | None:
    return type(error).__name__ if error is not None else None


def _raw_chars(raw: Any) -> int:  # noqa: ANN401
    """The size of a raw model response, logged instead of the response itself."""
    try:
        return len(str(raw))
    except Exception:
        return 0


def _extract_json_from_raw(raw: Any) -> dict[str, Any] | None:
    """Last-resort extraction: pull JSON from the raw AIMessage content when
    LangChain's own structured-output parser returns parsed=None.

    Many providers return perfectly valid JSON in the message body that
    LangChain's parser fails to pick up (e.g. the model wraps it in markdown
    fences, or the provider's response envelope differs from what the parser
    expects).  Rather than giving up entirely, we try to salvage it."""
    import json
    import re

    text: str | None = None
    if isinstance(raw, AIMessage):
        content = raw.content
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = " ".join(
                block.get("text", "") if isinstance(block, dict) else str(block)
                for block in content
            )
    if not text:
        return None

    # Strip markdown code fences if the model wrapped its JSON in them.
    fence_match = re.search(r"```(?:json)?\s*\n?(.*?)```", text, re.DOTALL)
    if fence_match:
        text = fence_match.group(1).strip()

    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except (json.JSONDecodeError, ValueError):
        return None


def _content_filter_detail(metadata: dict[str, Any]) -> str | None:
    """Which field reported a content-filter stop, or None."""
    finish_reason = metadata.get("finish_reason") or metadata.get("stop_reason")
    if finish_reason in CONTENT_FILTER_STOP_REASONS:
        return f"finish_reason={finish_reason}"
    details = metadata.get("incomplete_details")
    reason = details.get("reason") if isinstance(details, dict) else None
    if reason in CONTENT_FILTER_STOP_REASONS:
        return f"incomplete_details.reason={reason}"
    block_reason = gemini_prompt_block_reason(metadata.get("prompt_feedback"))
    if block_reason is not None:
        return f"prompt_feedback.block_reason={block_reason}"
    return None


def _is_network_error(exc: Exception) -> bool:
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return True
    if {cls.__name__ for cls in type(exc).__mro__} & _NETWORK_ERROR_CLASS_NAMES:
        return True
    type_name = type(exc).__name__.lower()
    return any(hint in type_name for hint in _NETWORK_ERROR_NAME_HINTS)


# Error types a provider reports for its own transient failure inside a stream that opened with HTTP 200:
# OpenAI/Azure's `error` event ("server_error", raised as `openai.APIError` with no status code) and Anthropic's
# (`api_error`, `overloaded_error`, raised as `APIStatusError` carrying the stream's 200).
_TRANSIENT_PROVIDER_ERROR_TYPES = frozenset({
    "server_error", "internal_server_error", "api_error", "overloaded_error",
    "rate_limit_error", "rate_limit_exceeded", "service_unavailable",
})


_MODEL_BUSY = "model_busy"  # error_classification.MODEL_BUSY (imported lazily there: a heavy module)
# A gateway's "origin timed out" (Cloudflare 524): the model behind it did not answer in time.
_GATEWAY_TIMEOUT = 524


# Where a provider's own errors come from: its SDK and the HTTP clients under it. A failure raised by anything else
# (a TypeError, a parse error in our code or LangChain's) is not the model's stream breaking.
_PROVIDER_ERROR_PACKAGES = frozenset({
    "openai", "anthropic", "httpx", "httpcore", "aiohttp", "h11", "h2", "urllib3", "requests", "botocore",
    "google", "ollama", "mistralai", "groq", "cohere",
})


def _from_provider(exc: BaseException) -> bool:
    """Whether ``exc``, or an error it was raised from, is a network or stream failure of the provider's side, by
    where its type comes from. Only explicit causes count: an error of ours raised while handling one is ours."""
    seen: set[int] = set()
    link: BaseException | None = exc
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        if isinstance(link, ConnectionError) or any(
            cls.__module__.partition(".")[0] in _PROVIDER_ERROR_PACKAGES for cls in type(link).__mro__
        ):
            return True
        link = link.__cause__
    return False


def _model_busy(exc: Exception, context: str) -> bool:
    """Whether the chat answers the failure "the model is busy, try again": a gateway gave up waiting on the model
    (524), or a stream broke with a network or stream error from the provider, no HTTP error answered and nothing
    the answer could name instead (a refusal, a content filter, a key, quota or request problem). Our own errors
    keep their own answer."""
    from app.agents.agent_loop.error_classification import (
        _answered_status,
        classify_exception,
    )
    from app.utils.error_class import _chain

    errors = [s for s in (_answered_status(link) for link in _chain(exc)) if s is not None and s >= 400]
    if errors:
        return errors[0] == _GATEWAY_TIMEOUT
    return context == "stream" and _from_provider(exc) and classify_exception(exc)[0] in ("server_error", "unknown")


def _is_transient_provider_error(exc: Exception) -> bool:
    body = getattr(exc, "body", None)
    nested = body.get("error") if isinstance(body, dict) else None
    labels = [getattr(exc, "type", None), getattr(exc, "code", None)]
    for source in (body, nested):
        if isinstance(source, dict):
            labels += [source.get("type"), source.get("code")]
    return any(isinstance(v, str) and v.lower() in _TRANSIENT_PROVIDER_ERROR_TYPES for v in labels)


# Class names in a chat model's MRO that identify the provider family, matched
# by name so this module keeps no hard `isinstance`/import dependency on
# `langchain_ollama`/`langchain_openai` being installed. Matching the whole MRO
# rather than `type(x).__name__` is what makes a subclass/wrapper (a custom
# `ChatOllama` subclass, `AzureChatOpenAI`) resolve to its family instead of
# falling through to the permissive default.
_OLLAMA_CLASS_NAME = "ChatOllama"
_OPENAI_CLASS_NAMES = frozenset({"BaseChatOpenAI", "ChatOpenAI", "AzureChatOpenAI"})
_BEDROCK_CONVERSE_CLASS_NAME = "ChatBedrockConverse"

# `tool_choice` asking each `cache_target` family for a reply without tool
# calls. Bedrock Converse has no such value, and an unknown provider is never
# sent one it may reject: both keep the plain binding.
_NO_TOOL_CALLS: dict[str, Any] = {"anthropic": {"type": "none"}, "openai": "none"}


def _is_openai_family(chat_model: "BaseChatModel") -> bool:
    return bool({cls.__name__ for cls in type(chat_model).__mro__} & _OPENAI_CLASS_NAMES)


def _supports_multipart_tool_result(chat_model: "BaseChatModel") -> bool:
    """Whether this LangChain chat model's underlying provider accepts
    image content inside a tool-result message.

    Two families reject it:
    - Ollama's `/api/chat` only accepts `content: str` for `role: "tool"`
      messages (see the Image Context Engineering plan's API landscape
      survey).
    - OpenAI-family models on Chat Completions — which is every gateway
      PipesHub routes through `ChatOpenAI` (OpenAI, Azure, OpenRouter,
      LiteLLM proxy, LM Studio, ...) — reject an image block on any
      non-`user` message outright: "Image URLs are only allowed for
      messages with role 'user', but this message with role 'tool'
      contains an image URL." Only the Responses API takes them, so
      `use_responses_api` decides. A model LangChain routes to Responses on
      its own (`_model_prefers_responses_api`, e.g. `gpt-5-pro`) reads as
      unsupported here and delivers its images through the user-message
      fallback instead — a redundant relocation, not a broken call.

    - OpenAI GPT-5.x / GPT-6 on Bedrock Converse reject an `image` block
      inside a `toolResult` with a ValidationException.

    Every other LangChain-wrapped provider PipesHub configures (Anthropic,
    Gemini, other Bedrock models, ...) accepts multipart tool results.
    Whatever this gets wrong for an unknown gateway is recovered at runtime
    off the provider's own error — see `LangChainTransport._relocates_tool_images`.
    """
    mro_names = {cls.__name__ for cls in type(chat_model).__mro__}
    if _OLLAMA_CLASS_NAME in mro_names:
        return False
    if mro_names & _OPENAI_CLASS_NAMES:
        return bool(getattr(chat_model, "use_responses_api", False))
    if _BEDROCK_CONVERSE_CLASS_NAME in mro_names:
        from app.utils.aimodels import bedrock_is_openai_gpt

        return not bedrock_is_openai_gpt(getattr(chat_model, "model_id", None))
    return True


def responses_api_copy(llm: "BaseChatModel") -> "BaseChatModel":
    """A copy of an OpenAI-family LangChain model that sends its requests to
    the Responses API, moving any `reasoning_effort` into the `reasoning` dict
    that API expects (`_default_params` drops `None` values, so clearing the
    other kwarg outright is required). With no effort set, the copy sends no
    reasoning setting and the model keeps its own default.

    Shared with the model setup check (`app/api/routes/health.py`), which
    tries tools the same way an agent turn retries them."""
    effort = getattr(llm, "reasoning_effort", None)
    return llm.model_copy(update={
        "use_responses_api": True,
        "reasoning": {"effort": effort} if effort else None,
        "reasoning_effort": None,
    })


class LangChainTransport(LLMTransport):
    """Bridges a LangChain `BaseChatModel` to agent-loop's `LLMTransport`."""

    def __init__(
        self,
        chat_model: BaseChatModel,
        model_name: str = "",
        opik_project_name: str | None = None,
        model_key: str | None = None,
        max_images_per_request: int | None = None,
        cancellation_token: "CancellationToken | None" = None,
        cache_strategy: "CacheStrategy | None" = None,
    ) -> None:
        self._llm = chat_model
        # The SDK and LangChain build several objects for every event of a stream, however little it says.
        for client in iter_http_clients(chat_model, ("root_async_client", "_async_client")):
            connections.install(client)
            join_texts(client)
        self._model = model_name
        # How this provider is asked to cache the tools, the system prompt and
        # the history (`prompt_cache.cache_strategy_for`). Narrowed by
        # `CacheStrategy.without` if the provider rejects a cache parameter.
        self._cache: CacheStrategy = cache_strategy or NoCacheStrategy()
        self._cache_target = cache_target(chat_model, model_name)
        # Bedrock reports input without cached tokens; every other provider
        # LangChain wraps reports it with them, the convention TokenUsage keeps.
        self._input_excludes_cached = self._cache_target.family == "bedrock"
        # Stop Generation (Phase 3b): checked once per streamed chunk in
        # `stream()` — the only place mid-response cancellation can act,
        # since `complete()` makes one un-chunked provider call with no
        # earlier exit point. `None` for every transport built without a
        # `runId` (background/test runs) — `stream()`'s check is a no-op.
        self._cancellation_token = cancellation_token
        # Final enforcement of this model's image cap (see `image_guard`).
        # `None` means "not wired by this caller" and leaves the messages
        # untouched -- selection at the source already bounded them.
        self._max_images_per_request = max_images_per_request
        # Computed once from the model TYPE (not swapped on the api-mode
        # fallback path below — that only rebinds the same underlying
        # provider with different call kwargs, never changes provider).
        self._supports_multipart_tool_result = _supports_multipart_tool_result(chat_model)
        # Flipped by `_relocates_tool_images` once the provider itself has
        # rejected an image inside a tool result, for the rest of this run.
        self._tool_images_relocated = False
        # etcd `aiModels` config-entry key (see `app/utils/aimodels.py`'s
        # `get_generator_model`) — the identity a learned API-mode fact is
        # recorded/looked-up against (`app/utils/llm_api_mode_store.py`).
        # `None` for call sites that don't thread it through yet, in which
        # case `_record_api_mode` just skips persisting (the in-request
        # runtime fallback below still applies either way).
        self._model_key = model_key
        self._opik_callbacks = build_langchain_opik_callbacks(opik_project_name)
        # Keyed on the turn's tool names; see `_bind_tools`. A transport is
        # built per request, so this can never be shared across users.
        self._bound_by_tools: dict[tuple[int | str | bool | None, ...], BaseChatModel] = {}

    def _langchain_config(self) -> dict[str, Any]:
        """`config=` kwarg for every `ainvoke`/`astream` call below — see
        module docstring for why this attaches the native `OpikTracer`
        callback rather than relying solely on `OpikTracingTransport`'s
        own manual span."""
        return {"callbacks": self._opik_callbacks} if self._opik_callbacks else {}

    @property
    def provider(self) -> str:
        return "langchain"

    @property
    def accepts_output_limit(self) -> bool:
        return output_limit_field(self._llm) is not None

    def _usage_of(self, ai_message: AIMessage) -> TokenUsage:
        usage = token_usage_from_ai_message(ai_message, input_excludes_cached=self._input_excludes_cached)
        # langchain-anthropic takes a stream's usage from `message_delta`, which has no 5m/1h split: with every
        # marker of the request on one TTL, every write it reports is of that TTL.
        if self._cache.write_ttl == "1h" and usage.cache_write_tokens and not usage.cache_write_1h_tokens:
            usage = usage.model_copy(update={"cache_write_1h_tokens": usage.cache_write_tokens})
        return usage

    def _resolve_model_name(self, model: str | None) -> str:
        return model or self._model

    def _bind_tools(
        self, tools: list[ToolSchema] | None, llm: BaseChatModel | None = None, limit: int | None = None,
        tool_choice: ToolChoice | None = None,
    ) -> BaseChatModel:
        """Binds `tools` onto `llm` (defaults to `self._llm`), or raises a
        `TransportError` if binding fails.

        The optional `llm` override exists for the API-shape fallback in
        `complete()`/`stream()`: the retry attempt rebinds the same tools
        onto a differently-configured model copy (reasoning cleared or
        moved to the Responses API) without touching `self._llm` until
        that retry actually succeeds.

        This USED to fail-soft (`except: pass`, then later a bare WARNING
        log) and silently continue the turn with the model's tools stripped
        — from the outside, that looked identical to "the model just chose
        not to call a tool", which made "why didn't the agent use
        run_code/etc." reports impossible to diagnose from logs alone, and
        worse, let a turn that explicitly needed a tool (e.g. `task_complete`)
        run to `max_turns` with no way to ever satisfy it. When the caller
        asked for tools, a provider/model that can't bind them is a hard
        failure for this call, not a degraded-but-still-valid one — raising
        here lets it flow through the same `TransportError` handling every
        other transport failure already goes through (retry middleware,
        `_wrap_error`'s callers, the adapter's error-response path), instead
        of a distinct silent-degradation code path nothing else knows about.
        """
        base = llm if llm is not None else self._llm
        llm = limited(base, limit)
        if not tools:
            logger.debug("LangChainTransport: no tools offered for this turn")
            return llm
        tool_names = [t.name for t in tools]

        # Binding re-derives a pydantic JSON schema per tool every turn (5.5% of
        # query-service CPU) for output identical whenever the tool set is. Names
        # key it safely: one name resolves to one registry entry per request, and
        # `fetch_tools` granting more tools changes the names, forcing a rebind.
        # Only bindings onto `self._llm` are cached. An `llm` override is the
        # API-shape fallback retrying on a differently-configured model, and
        # handing it the cached original made the retry re-raise the very error
        # it was retrying.
        cacheable = base is self._llm
        choice = _NO_TOOL_CALLS.get(self._cache_target.family) if tool_choice == "none" else None
        cache_key = (limit, choice is not None, *tool_names)
        if cacheable:
            cached = self._bound_by_tools.get(cache_key)
            if cached is not None:
                return cached

        lc_tools = self._cache.tools(convert_tool_schemas_to_langchain(tools))
        if _is_openai_family(llm):
            # Without `strict`, the Responses API holds a tool to strict mode: every property
            # becomes required, and the model fills the optional ones with "" or 0, which a server
            # refuses (Linear's `customView` must be non-empty). See `openai_responses.py`.
            lc_tools = [{**tool, "function": {**tool["function"], "strict": False}} for tool in lc_tools]
        # A copy: ChatAnthropic.bind_tools adds keys to a dict tool_choice.
        choice_kwargs = {"tool_choice": copy.deepcopy(choice)} if choice is not None else {}
        try:
            bound = llm.bind_tools(lc_tools, **choice_kwargs)
        except Exception as exc:
            # Refuse to run this turn silently without its tools; the agent logs the failure once.
            raise TransportError(
                f"bind_tools() failed for {len(tool_names)} tool(s) {tool_names}: {exc}",
                retryable=False,
                code=TOOLS_UNSUPPORTED_CODE,
            ) from exc
        logger.debug(
            "LangChainTransport: bound %d tool(s) to LLM call: %s",
            len(tool_names), tool_names,
        )
        if cacheable:
            self._bound_by_tools[cache_key] = bound
        return bound

    def _to_langchain(
        self, messages: list[Message], system: str | None, *, relocate: bool | None = None,
    ) -> list[BaseMessage]:
        """The single place message conversion picks up this transport's
        learned image-delivery shape, so `complete`/`complete_structured`/
        `stream` -- and the relocation retry -- can never drift on it.

        `relocate` overrides the learned shape for the one caller still
        discovering it (`_relocates_tool_images`); every other caller passes
        None and gets what this transport has learned so far.
        """
        if self._max_images_per_request is not None:
            messages = cap_images(messages, self._max_images_per_request)
        return convert_messages_to_langchain(
            messages,
            system,
            strip_tool_images=not self._supports_multipart_tool_result,
            # A provider that rejects images in a tool result gets them in one
            # user message after the results, its only delivery path.
            relocate_tool_images=(
                not self._supports_multipart_tool_result or self._tool_images_relocated
            ) if relocate is None else relocate,
        )

    def _request(
        self, messages: list[Message], prompt: tuple[str, str], *, relocate: bool | None = None,
    ) -> tuple[list[BaseMessage], dict[str, Any]]:
        """The LangChain messages and call kwargs for one provider call, shaped
        by the cache strategy. Rebuilt for every attempt, so a retry after the
        strategy changed sends what the new one asks for."""
        converted = self._to_langchain(messages, None, relocate=relocate)
        return self._cache.finalize([*self._cache.system(*prompt), *converted])

    def _drop_cache_params(self, exc: Exception) -> bool:
        """Whether `exc` is the provider refusing a cache parameter this request
        carried. If so, the rest of this run is sent without the ones it named,
        and so is every later run for this model and endpoint in this process."""
        refused = refused_cache_params(exc, self._cache.sent_params)
        if not refused:
            return False
        logger.warning(
            "LangChainTransport: prompt-cache parameters %s rejected; resending without them: %s",
            sorted(refused), redact_error_for_log(str(exc)),
        )
        REJECTED_CACHE_PARAMS.record(self._cache_target.model, self._cache_target.base_url, refused)
        self._cache = self._cache.without(refused)
        self._bound_by_tools.clear()
        return True

    async def _ainvoke(
        self,
        messages: list[Message],
        tools: list[ToolSchema] | None,
        prompt: tuple[str, str],
        *,
        relocate: bool | None = None,
        llm: BaseChatModel | None = None,
        limit: int | None = None,
        tool_choice: ToolChoice | None = None,
    ) -> AIMessage:
        """One `ainvoke`, resent without each cache parameter the provider
        refuses (every pass sends fewer, so it cannot loop)."""
        while True:
            lc_messages, call_kwargs = self._request(messages, prompt, relocate=relocate)
            bound = self._bind_tools(tools, llm=llm, limit=limit, tool_choice=tool_choice)
            try:
                return await bound.ainvoke(lc_messages, config=self._langchain_config(), **call_kwargs)
            except Exception as exc:
                if not self._drop_cache_params(exc):
                    raise

    def _relocates_tool_images(self, exc: Exception, messages: list[Message]) -> bool:
        """Whether to retry `exc` with tool-result images relocated, i.e. the
        provider rejected an image inside a tool result.

        The images move to a trailing user message rather than being dropped
        (`convert_messages_to_langchain`'s `relocate_tool_images`): this
        provider was expected to take images in a tool result
        (`_supports_multipart_tool_result`), so nothing else delivers them.
        Returns
        False once the shape is pinned, so a rejection that merely repeats
        the same marker can't retry forever.
        """
        if self._tool_images_relocated or not _is_tool_result_image_conflict(exc):
            return False
        # Judged on the capped set, not the raw one. The retry has to carry the
        # same images the first attempt did -- relocating every image in
        # history would hand the provider more than it accepts, which is a
        # second rejection -- and once the cap has taken the last tool image
        # there is nothing left to move, so retrying would just resend the
        # request that already failed.
        if self._max_images_per_request is not None:
            messages = cap_images(messages, self._max_images_per_request)
        return has_tool_result_images(messages)

    def _wrap_error(
        self, exc: Exception, context: str, *, partial_output: bool = False,
    ) -> TransportError:
        """Wrap a provider exception as a `TransportError`.

        `stream()` passes `partial_output=True` once any delta has reached
        the caller. The PRE_MODEL_CALL retry wrapper re-runs the WHOLE model
        call, so a transient error arriving mid-stream stays non-retryable
        until `Agent.step()` has retracted what the client was shown (see
        `TransportError.discard_partial_output`).
        """
        status_code = getattr(exc, "status_code", None)
        # `anthropic.APIStatusError` reaches here unwrapped through langchain_anthropic, carrying 529 on
        # `.status_code` like any other status: one classifier keeps this path in step with the direct transports.
        # Below 400 (or no status) the HTTP exchange itself succeeded or never happened, so the error came from the
        # network or from inside the stream, and its type says whether it is transient.
        http_failed = bool(status_code) and status_code >= 400
        # A used-up balance answers 429, which is otherwise retried: it comes back the same however long the wait.
        retryable = not is_quota_exhausted(exc) and is_retryable(
            status_code if http_failed else None,
            network=_is_network_error(exc) or _is_transient_provider_error(exc),
        )
        # The class name keeps the cause classifiable when the provider
        # raised with an empty message (a bare `TimeoutError()` read as an
        # unknown failure).
        from app.agents.agent_loop.error_classification import model_call_failure_kind

        return TransportError(
            f"LangChain transport error ({context}): {type(exc).__name__}: {exc}",
            # A stream's opening 200 is not the failure's status; with None the retry wrapper uses `retryable`.
            status_code=status_code if http_failed else None,
            retryable=retryable,
            partial_output=partial_output,
            # Timed out, slots busy or never connected, by the exception's types: the chat answer names which. A
            # stream that broke for no reason the answer could name, or a gateway that gave up waiting on the model,
            # is answered "the model is busy, try again" rather than a generic failure.
            code=model_call_failure_kind(exc) or (_MODEL_BUSY if _model_busy(exc, context) else None),
        )

    def _api_shape_fallback(self, exc: Exception) -> tuple[BaseChatModel, str] | None:
        """Builds the "other API shape" copy of `self._llm` to retry once
        against, when `exc` looks like the reasoning+tools API-shape
        conflict described at `_API_SHAPE_CONFLICT_MARKERS`. Returns
        `None` when `exc` doesn't match, or the model has no
        `use_responses_api` attribute to flip (non-OpenAI-family
        integrations — Anthropic, Gemini, Bedrock, Ollama, ... — have no
        such conflict to begin with).

        Direction is decided by the model's OWN current state, not by
        which marker matched (both directions can, in principle, produce
        either message depending on the gateway):
        - Already on the Responses API: that attempt itself was rejected,
          so this gateway/backend can't do reasoning + tools at all for
          this model — drop reasoning entirely, keep tools on Chat
          Completions. `use_responses_api=None` (not `False`) leaves
          LangChain's own Responses-only model detection
          (`_model_prefers_responses_api`) in charge, so this never
          force-downgrades a model that only exists on the Responses API
          (`gpt-5-pro`, `codex`, ...).
        - Not yet on the Responses API: flip to it, moving
          `reasoning_effort` into the `reasoning` dict shape the Responses
          API expects (`_default_params` drops `None` values, so clearing
          the other kwarg outright is required, not optional).
        """
        if not _is_api_shape_conflict(exc):
            return None
        llm = self._llm
        if not hasattr(llm, "use_responses_api"):
            return None
        if getattr(llm, "use_responses_api", None):
            return llm.model_copy(update={
                "use_responses_api": None, "reasoning": None, "reasoning_effort": None,
            }), LLMApiMode.NO_REASONING_WITH_TOOLS.value
        return responses_api_copy(llm), LLMApiMode.RESPONSES.value

    def _reasoning_mandatory_fallback(self, exc: Exception) -> tuple[BaseChatModel, str] | None:
        """Builds a copy of `self._llm` with reasoning bumped off an
        explicitly disabled value, when `exc` looks like a provider
        hard-rejecting "no reasoning" outright (see
        `_REASONING_MANDATORY_CONFLICT_MARKERS`).

        Returns `None` when `exc` doesn't match, or reasoning wasn't
        actually set to a disabled value on this call — a false-positive
        marker match with nothing to bump means the 400 has some other
        cause, so there's nothing useful to retry here.

        `REASONING_MANDATORY_FALLBACK_EFFORT` ("low") rather than
        `DEFAULT_REASONING_EFFORT` ("high"): the user's actual choice was
        "off", so the smallest still-legal step away from that is a closer
        match to their intent than jumping to the platform default.
        """
        if not _is_reasoning_mandatory_conflict(exc):
            return None
        llm = self._llm
        updates: dict[str, Any] = {}
        if getattr(llm, "reasoning_effort", None) == "none":
            updates["reasoning_effort"] = REASONING_MANDATORY_FALLBACK_EFFORT
        current_reasoning = getattr(llm, "reasoning", None)
        if current_reasoning is False:
            updates["reasoning"] = REASONING_MANDATORY_FALLBACK_EFFORT
        elif isinstance(current_reasoning, dict) and current_reasoning.get("effort") == "none":
            updates["reasoning"] = {**current_reasoning, "effort": REASONING_MANDATORY_FALLBACK_EFFORT}
        if not updates:
            return None
        return llm.model_copy(update=updates), LLMApiMode.REASONING_MANDATORY.value

    def _conflict_fallback(self, exc: Exception) -> tuple[BaseChatModel, str] | None:
        """Tries each known provider-conflict fallback in turn against
        `exc`, returning the first that matches — `complete()`/`stream()`
        retry identically regardless of which one fired. See
        `_api_shape_fallback` (Chat Completions vs Responses API shape) and
        `_reasoning_mandatory_fallback` (provider refuses reasoning
        disabled outright)."""
        return self._api_shape_fallback(exc) or self._reasoning_mandatory_fallback(exc)

    async def _record_api_mode(self, mode: str) -> None:
        """Persists a learned API-mode fact once a fallback retry has
        actually succeeded, so `aimodels.get_generator_model()` applies it
        from construction time on every later call for this model — see
        `app/utils/llm_api_mode_store.py`. A no-op when the store hasn't
        been initialized yet (e.g. this transport is used outside the
        query service's normal startup path) or `model_key` was never
        threaded through to this transport; the in-request retry above
        still applies regardless."""
        store = get_llm_api_mode_store()
        if store is None or not self._model_key:
            return
        await store.record(self._model_key, self._model, mode)

    def _stop_reason_from(self, ai_message: AIMessage) -> StopReason:
        if ai_message.tool_calls:
            return StopReason.TOOL_USE
        metadata = ai_message.response_metadata or {}
        finish_reason = metadata.get("finish_reason") or metadata.get("stop_reason")
        if is_truncated(ai_message):
            return StopReason.MAX_TOKENS
        if finish_reason in _STOP_REASON_TOOL_CALLS:
            return StopReason.TOOL_USE
        return StopReason.END_TURN

    def _check_model_output(
        self, ai_message: AIMessage, assistant_message: AssistantMessage, context: str,
    ) -> None:
        """Log a response that produced nothing, and raise when a content filter
        stopped it. Ids, statuses and sizes only -- never content."""
        if assistant_message.text or assistant_message.tool_calls:
            return
        metadata = ai_message.response_metadata or {}
        details = metadata.get("incomplete_details")
        usage = token_usage_from_ai_message(ai_message)
        logger.warning(
            "LangChainTransport.%s: model=%s returned no output "
            "(response_id=%s status=%s finish_reason=%s incomplete_reason=%s "
            "input_tokens=%d output_tokens=%d)",
            context, self._model, metadata.get("id") or getattr(ai_message, "id", None),
            metadata.get("status"),
            metadata.get("finish_reason") or metadata.get("stop_reason"),
            details.get("reason") if isinstance(details, dict) else None,
            usage.input_tokens, usage.output_tokens,
        )
        detail = _content_filter_detail(metadata)
        if detail is not None:
            raise content_filter_error(context, detail)

    def _check_reply_end(
        self, ai_message: AIMessage, assistant_message: AssistantMessage, tool_choice: ToolChoice | None,
    ) -> None:
        """Raise when the provider's stream closed before the reply ended, with no error to say so."""
        from app.agents.agent_loop.hooks.completion_gate import is_only_a_promise

        metadata = ai_message.response_metadata or {}
        ended = any(metadata.get(mark) for mark in _END_MARKS)
        if not ended and (
            # The server finished and only left out the reason.
            (ai_message.usage_metadata and _GEMINI_CLASS_NAME not in {c.__name__ for c in type(self._llm).__mro__})
            # The line the prompt asks for last is there.
            or parse_confidence_from_answer(assistant_message.text)[1] is not None
            # The agent asks again by itself for a reply that only announces work.
            or is_only_a_promise(assistant_message.text)
        ):
            return
        # A request need not name its model: the client knows its own, and an Ollama client its server.
        check_reply_end(
            "LangChain transport error (stream)", assistant_message,
            model=self._cache_target.model or getattr(self._llm, "model", None),
            address=self._cache_target.base_url or getattr(self._llm, "base_url", None),
            ended=ended, tool_choice=tool_choice,
        )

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
        # thinking_budget/effort are LangChain-provider-specific `.bind()`
        # kwargs (e.g. ChatAnthropic(thinking=...), ChatOpenAI(reasoning_effort=...))
        # configured once at model-construction time in PipesHub's existing
        # LLM factory, not per-call — silently ignored here per the
        # LLMTransport contract ("unsupported knobs must not raise").
        prompt = split_system_prompt(system, system_blocks)
        # Bound up front so a bind failure surfaces as itself, not as a
        # provider error; the binding is cached for the calls below.
        self._bind_tools(tools, limit=max_output_tokens, tool_choice=tool_choice)

        try:
            ai_message = await self._ainvoke(
                messages, tools, prompt, limit=max_output_tokens, tool_choice=tool_choice,
            )
        except Exception as exc:
            if self._relocates_tool_images(exc, messages):
                logger.warning(
                    "LangChainTransport.complete: model=%s rejected images inside tool "
                    "results, retrying once with them moved to a user message: %s",
                    self._model, redact_error_for_log(str(exc)),
                )
                try:
                    ai_message = await self._ainvoke(
                        messages, tools, prompt, relocate=True, limit=max_output_tokens, tool_choice=tool_choice,
                    )
                except Exception as retry_exc:
                    logger.warning(
                        "LangChainTransport.complete: tool-image relocation retry also "
                        "failed for model=%s: %s — raising the ORIGINAL error",
                        self._model, redact_error_for_log(str(retry_exc)),
                    )
                    raise self._wrap_error(exc, "complete") from exc
                # Pinned for the rest of this run so every later call builds
                # the working shape on the first attempt.
                self._tool_images_relocated = True
                return self._response_from(ai_message, tools, model)
            fallback = self._conflict_fallback(exc)
            if fallback is None:
                raise self._wrap_error(exc, "complete") from exc
            fallback_llm, mode = fallback
            logger.warning(
                "LangChainTransport.complete: provider conflict for model=%s, "
                "retrying once with api_mode=%s: %s",
                self._model, mode, redact_error_for_log(str(exc)),
            )
            try:
                ai_message = await self._ainvoke(
                    messages, tools, prompt, llm=fallback_llm, limit=max_output_tokens, tool_choice=tool_choice,
                )
            except Exception as retry_exc:
                logger.warning(
                    "LangChainTransport.complete: retry with api_mode=%s also failed for "
                    "model=%s: %s — raising the ORIGINAL error",
                    mode, self._model, redact_error_for_log(str(retry_exc)),
                )
                raise self._wrap_error(exc, "complete") from exc
            # Pinned for the rest of this agent loop (many more calls will
            # follow) and persisted so the NEXT request for this model
            # skips straight to the working shape.
            self._llm = fallback_llm
            # Entries were bound onto the old model; keeping them would serve
            # the shape that just failed for the rest of the run.
            self._bound_by_tools.clear()
            await self._record_api_mode(mode)
            logger.info(
                "LangChainTransport.complete: retry succeeded — pinned api_mode=%s for "
                "model=%s for the rest of this run",
                mode, self._model,
            )

        return self._response_from(ai_message, tools, model)

    def _response_from(
        self, ai_message: AIMessage, tools: list[ToolSchema] | None, model: str | None,
    ) -> ModelResponse:
        assistant_message = convert_assistant_message_from_langchain(ai_message)
        self._check_model_output(ai_message, assistant_message, "complete")
        stop_reason = (
            StopReason.MAX_TOKENS if assistant_message.truncated
            else self._stop_reason_from(ai_message)
        )
        return ModelResponse(
            message=assistant_message,
            usage=self._usage_of(ai_message),
            stop_reason=stop_reason,
            model=self._resolve_model_name(model),
        )

    async def complete_structured(
        self,
        messages: list[Message],
        output_schema: dict[str, Any],
        system: str | None = None,
        model: str | None = None,
        max_output_tokens: int | None = None,
    ) -> StructuredResponse:
        lc_messages = self._to_langchain(messages, system)
        resolved_model = self._resolve_model_name(model)

        parsed, raw = await self._invoke_structured(lc_messages, output_schema, limit=max_output_tokens)
        usage = (
            self._usage_of(raw) if isinstance(raw, AIMessage) else TokenUsage()
        )
        return StructuredResponse(
            data=parsed or {},
            usage=usage,
            model=resolved_model,
        )

    async def _invoke_structured(
        self, lc_messages: list, output_schema: dict[str, Any], *, limit: int | None = None,
    ) -> tuple[dict[str, Any] | None, Any]:
        """Try `with_structured_output()` with the raw JSON-schema dict
        first (supported by most modern LangChain chat model integrations
        per `BaseChatModel.with_structured_output`'s docstring); fall back
        to a dynamically-built Pydantic model for the providers/versions
        that require one — see the module docstring in `converters.py`.

        If both structured attempts yield parsed=None (the LLM returned
        content but LangChain's parser couldn't map it), we try one more
        time to manually extract JSON from the raw AIMessage body.  This
        covers the common case where the model wraps valid JSON in markdown
        fences or the provider's response envelope surprises LangChain's
        output parser."""
        first_attempt_error: Exception | None = None
        first_raw: Any = None
        try:
            structured_llm = limited(self._llm, limit).with_structured_output(output_schema, include_raw=True)
            result = await structured_llm.ainvoke(lc_messages, config=self._langchain_config())
            parsed = result.get("parsed") if isinstance(result, dict) else None
            first_raw = result.get("raw") if isinstance(result, dict) else None
            if parsed is not None:
                return parsed, first_raw
            parsing_error = result.get("parsing_error") if isinstance(result, dict) else None
            logger.warning(
                "LangChainTransport: raw-schema attempt returned parsed=None; "
                "parsing_error=%s; raw_chars=%d",
                _error_type(parsing_error), _raw_chars(first_raw),
            )
        except Exception as exc:
            first_attempt_error = exc
            logger.warning("LangChainTransport: raw-schema attempt raised %s", type(exc).__name__)

        second_raw: Any = None
        second_parsing_error: Exception | None = None
        try:
            args_model = output_schema_to_pydantic_model(output_schema)
            structured_llm = limited(self._llm, limit).with_structured_output(args_model, include_raw=True)
            result = await structured_llm.ainvoke(lc_messages, config=self._langchain_config())
        except Exception as exc:
            raise self._wrap_error(exc, "complete_structured") from exc

        second_raw = result.get("raw") if isinstance(result, dict) else None
        parsed_obj = result.get("parsed") if isinstance(result, dict) else None
        second_parsing_error = result.get("parsing_error") if isinstance(result, dict) else None
        parsed = parsed_obj.model_dump() if hasattr(parsed_obj, "model_dump") else parsed_obj
        if parsed is not None:
            return parsed, second_raw
        logger.warning(
            "LangChainTransport: Pydantic-model attempt also returned parsed=None; "
            "parsing_error=%s; raw_chars=%d",
            _error_type(second_parsing_error), _raw_chars(second_raw),
        )

        best_raw = second_raw or first_raw
        manual = _extract_json_from_raw(best_raw)
        if manual is not None:
            logger.info(
                "LangChainTransport: recovered structured output via manual "
                "JSON extraction from raw AIMessage content",
            )
            return manual, best_raw

        # Class names and a size only: parser errors and the raw response echo the completion.
        parts = [
            "LangChain structured output parsing failed for both raw-schema and "
            "Pydantic-model attempts",
        ]
        if first_attempt_error:
            parts.append(f"first attempt error: {_error_type(first_attempt_error)}")
        if second_parsing_error:
            parts.append(f"second attempt parsing_error: {_error_type(second_parsing_error)}")
        parts.append(f"raw_chars={_raw_chars(best_raw)}")
        raise TransportError("; ".join(parts))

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
        prompt = split_system_prompt(system, system_blocks)
        lc_messages, call_kwargs = self._request(messages, prompt)
        lc_llm = self._bind_tools(tools, limit=max_output_tokens, tool_choice=tool_choice)
        relocate: bool | None = None

        chunks: list[AIMessage] = []
        # Whether a StreamEvent actually reached the caller. Distinct from
        # `chunks`, which counts what the PROVIDER sent: OpenAI-family
        # streams open with a role-only chunk carrying empty content, so a
        # disconnect in the first moments buffers a chunk while the client
        # has seen nothing. Retryability turns on this, not on `chunks`.
        emitted = False
        fallback_llm: BaseChatModel | None = None
        fallback_mode: str | None = None
        original_exc: Exception | None = None
        retried = False
        relocated_images = False
        # One resend of a stream that broke before the caller saw anything, for a failure the retry wrapper would not
        # send again (see below).
        resent = False
        # Stop Generation (Phase 3b): set once the token fires mid-stream —
        # short-circuits the retry/fallback logic below (a cancelled call
        # is not a failure to retry) and overrides `stop_reason` after the
        # loop regardless of how far generation got.
        cancelled = False
        current_llm = lc_llm
        while True:
            stream_iter: AsyncIterator[AIMessage] | None = None
            cancel_task: asyncio.Task[None] | None = None
            next_chunk_task: asyncio.Task[AIMessage] | None = None
            try:
                stream_iter = current_llm.astream(
                    lc_messages, config=self._langchain_config(), **call_kwargs,
                ).__aiter__()
                if self._cancellation_token is not None:
                    cancel_task = asyncio.ensure_future(self._cancellation_token.wait())
                while True:
                    next_chunk_task = asyncio.ensure_future(stream_iter.__anext__())
                    wait_set = (
                        {next_chunk_task} if cancel_task is None
                        else {next_chunk_task, cancel_task}
                    )
                    await wait_owned(wait_set, return_when=asyncio.FIRST_COMPLETED)
                    if self._cancellation_token is not None and self._cancellation_token.is_cancelled:
                        # `cancel_task` (racing `CancellationToken.wait()` against
                        # the next chunk) is what makes this fire even when the
                        # provider stalls between chunks -- checking is_cancelled
                        # only inside the loop body (as before) would leave a
                        # cooperative cancel stuck until another chunk arrived,
                        # which may never happen. Not awaited for its result: a
                        # provider error racing the same cancel is irrelevant
                        # once we've already decided to stop.
                        if not next_chunk_task.done():
                            next_chunk_task.cancel()
                        with contextlib.suppress(BaseException):
                            await next_chunk_task
                        cancelled = True
                        break
                    try:
                        chunk = next_chunk_task.result()
                    except StopAsyncIteration:
                        break
                    chunks.append(chunk)
                    text = getattr(chunk, "content", None)
                    if isinstance(text, str) and text:
                        emitted = True
                        yield TextDeltaEvent(delta=text)
                    elif isinstance(text, list):
                        for block in text:
                            if isinstance(block, dict) and block.get("type") == "text":
                                delta = block.get("text", "")
                                if delta:
                                    emitted = True
                                    yield TextDeltaEvent(delta=delta)

                    # Extended-thinking / reasoning deltas (Claude extended
                    # thinking, o-series/DeepSeek reasoning_content). LangChain
                    # normalizes all of these into `content_blocks` — the same
                    # accessor `convert_assistant_message_from_langchain` uses
                    # for the final message — so per-chunk reasoning text
                    # surfaces uniformly here without hand-parsing each
                    # provider's raw delta shape.
                    for block in chunk.content_blocks:
                        if block.get("type") == "reasoning":
                            reasoning_delta = block.get("reasoning", "")
                            if reasoning_delta:
                                emitted = True
                                yield ThinkingDeltaEvent(delta=reasoning_delta)

                    # Tool-call argument deltas — used by Agent.step()'s streaming
                    # branch to mirror final_answer.answer_markdown into live
                    # TEXT_MESSAGE_CONTENT events (Phase 7).
                    # NOTE: Ollama delivers tool calls whole (no incremental
                    # tool_call_chunks), so local models get exactly one delta
                    # for each tool call when StreamCompleteEvent is processed.
                    for tc_chunk in getattr(chunk, "tool_call_chunks", []) or []:
                        if not isinstance(tc_chunk, dict):
                            continue
                        args_delta = tc_chunk.get("args") or ""
                        name = tc_chunk.get("name")
                        tc_id = tc_chunk.get("id")
                        # The agent loop reads `name` off the FIRST delta for an
                        # index to decide whether the call is final_answer, and
                        # OpenAI/Azure open a tool call with a metadata-only
                        # fragment (name and id set, args "") -- verified against
                        # the live deployment. Dropping it meant the first delta
                        # the loop saw carried name=None, final_answer went
                        # unrecognised, and the answer only appeared once the
                        # turn had finished. A fragment carrying nothing at all
                        # still tells the loop nothing, so it is still skipped.
                        if not args_delta and not name and not tc_id:
                            continue
                        emitted = True
                        yield ToolCallDeltaEvent(
                            index=tc_chunk.get("index") or 0,
                            id=tc_id,
                            name=name,
                            arguments_delta=args_delta,
                        )
                break
            except Exception as exc:
                if not chunks and self._drop_cache_params(exc):
                    lc_messages, call_kwargs = self._request(messages, prompt, relocate=relocate)
                    try:
                        current_llm = self._bind_tools(
                            tools, llm=fallback_llm, limit=max_output_tokens, tool_choice=tool_choice,
                        )
                    except Exception:
                        raise self._wrap_error(exc, "stream") from exc
                    continue
                # A 400 raised while opening the stream is safe to retry —
                # nothing has reached the client yet. The same `except`
                # also catches a failure mid-stream (after some chunks
                # already yielded), and retrying THAT would replay text the
                # client already received, so `chunks` (and `retried`, to
                # cap this to exactly one attempt) gate the retry.
                if retried:
                    logger.warning(
                        "LangChainTransport.stream: retry (api_mode=%s, "
                        "relocated_images=%s) also failed for model=%s: %s — "
                        "raising the ORIGINAL error",
                        fallback_mode, relocated_images, self._model, redact_error_for_log(str(exc)),
                    )
                    raise self._wrap_error(original_exc, "stream") from original_exc
                if not emitted and not resent:
                    from app.agents.agent_loop.error_classification import (
                        model_call_failure_kind,
                    )

                    dropped = self._wrap_error(exc, "stream")
                    if not dropped.retryable and _model_busy(exc, "stream") and model_call_failure_kind(exc) is None:
                        # The provider's stream broke before any text, for no reason the answer could name, or its
                        # gateway timed out (524): nothing reached the caller, so send the call once more. A known
                        # transient failure is left to the retry wrapper; busy local slots are not sent again.
                        resent = True
                        chunks.clear()
                        logger.warning(
                            "LangChainTransport.stream: model=%s stream failed before any output, sending it once "
                            "more: %s", self._model, redact_error_for_log(str(exc)),
                        )
                        continue
                if chunks:
                    # Still no INTERNAL retry once the provider has sent
                    # anything: `chunks` is not reset between attempts, so
                    # re-streaming would aggregate both attempts into one
                    # response.
                    #
                    # The OUTER retry wrapper is a different question. It
                    # re-runs the whole call, which only hurts if the client
                    # already saw output — so that is gated on `emitted`,
                    # letting a disconnect after nothing but a role-only
                    # chunk still be retried.
                    raise self._wrap_error(exc, "stream", partial_output=emitted) from exc
                if self._relocates_tool_images(exc, messages):
                    original_exc = exc
                    relocate = True
                    lc_messages, call_kwargs = self._request(messages, prompt, relocate=True)
                    relocated_images = True
                    retried = True
                    logger.warning(
                        "LangChainTransport.stream: model=%s rejected images inside tool "
                        "results, retrying once with them moved to a user message: %s",
                        self._model, redact_error_for_log(str(exc)),
                    )
                    continue
                fallback = self._conflict_fallback(exc)
                if fallback is None:
                    raise self._wrap_error(exc, "stream") from exc
                original_exc = exc
                fallback_llm, fallback_mode = fallback
                try:
                    current_llm = self._bind_tools(
                        tools, llm=fallback_llm, limit=max_output_tokens, tool_choice=tool_choice,
                    )
                except Exception:
                    # Same rationale as `complete()`'s identical guard: a
                    # bind failure on the fallback model must not replace
                    # the original provider-conflict error with a less
                    # useful "bind_tools() failed" one.
                    raise self._wrap_error(exc, "stream") from exc
                retried = True
                logger.warning(
                    "LangChainTransport.stream: provider conflict for model=%s, "
                    "retrying once with api_mode=%s: %s",
                    self._model, fallback_mode, redact_error_for_log(str(exc)),
                )
            finally:
                # Best-effort: never let cleanup mask the real outcome (an
                # exception from `except Exception` above, or the
                # cancelled/natural-completion break already decided).
                if cancel_task is not None and not cancel_task.done():
                    cancel_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await cancel_task
                if next_chunk_task is not None and not next_chunk_task.done():
                    # The caller gave up on this stream (its stall watch, P4.9) while a read was
                    # pending, and `aclose` cannot close an iterator that a task is still reading.
                    # One cancel only (`wait_owned` may already have sent it): a second one reaching
                    # the read's cleanup stops httpx from closing the provider connection (#5584).
                    if not next_chunk_task.cancelling():
                        next_chunk_task.cancel()
                    with contextlib.suppress(BaseException):
                        await asyncio.shield(next_chunk_task)
                if stream_iter is not None:
                    # Explicit close, not left to GC: this is what actually
                    # stops the provider from continuing to generate/bill
                    # for tokens nobody will read once cancellation wins the
                    # race above. A no-op on the natural-completion path
                    # (the generator is already exhausted).
                    with contextlib.suppress(BaseException):
                        await stream_iter.aclose()

        if relocated_images:
            # Pinned for the rest of this run so every later call builds the
            # working shape on the first attempt.
            self._tool_images_relocated = True
            logger.info(
                "LangChainTransport.stream: retry succeeded — tool-result images are "
                "relocated to a user message for model=%s for the rest of this run",
                self._model,
            )

        if retried and fallback_llm is not None:
            # Pinned for the rest of this agent loop (many more calls will
            # follow) and persisted so the NEXT request for this model
            # skips straight to the working shape.
            self._llm = fallback_llm
            self._bound_by_tools.clear()
            await self._record_api_mode(fallback_mode)
            logger.info(
                "LangChainTransport.stream: retry succeeded — pinned api_mode=%s for "
                "model=%s for the rest of this run",
                fallback_mode, self._model,
            )

        if not chunks:
            final_ai_message = AIMessage(content="")
        else:
            final_ai_message = await merge_message_chunks_off_loop(chunks)

        assistant_message = convert_assistant_message_from_langchain(final_ai_message)
        usage = self._usage_of(final_ai_message)
        if cancelled:
            # Keep the text the user already saw; drop any tool call this
            # chunk stream was still assembling — its arguments are
            # truncated mid-JSON and would corrupt the tool-dispatch loop
            # if `Agent.step()` tried to execute it.
            assistant_message.tool_calls = None
            stop_reason = StopReason.CANCELLED
        else:
            self._check_model_output(final_ai_message, assistant_message, "stream")
            self._check_reply_end(final_ai_message, assistant_message, tool_choice)
            stop_reason = (
                StopReason.MAX_TOKENS if assistant_message.truncated
                else self._stop_reason_from(final_ai_message)
            )
        yield StreamCompleteEvent(
            response=ModelResponse(
                message=assistant_message,
                usage=usage,
                stop_reason=stop_reason,
                model=self._resolve_model_name(model),
            )
        )


__all__ = ["LangChainTransport"]
