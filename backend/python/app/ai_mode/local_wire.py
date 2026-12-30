"""The wire of a local chat model in a Private mode: every chat request to it passes through here.

Installed on the HTTP clients of every chat model whose entry is local (``entry_is_local``), whatever the mode, so a
model built before a mode change still follows the new mode. Per request it resolves the org's mode and:

- in ``cloud``, sends the request untouched (the same bytes as before this module existed);
- in a Private mode, lowers the output limit to the call's budget, ends the call at its ``call_timeout_s``, adds the
  conversation salt (``cache_params``), and on llama.cpp takes a slot lease and sends ``id_slot`` and
  ``cache_prompt``. Thinking stays off unless the asker chose a reasoning effort; then, on llama.cpp only, it is
  turned on per request with the budget's thinking cap (``_apply_thinking``). It logs the server's ``prompt_n`` and ``cache_n`` for the call (counts only).

When the mode cannot be read, the salt is still added and nothing else changes: the endpoint is local, so the only
thing at stake is isolation between conversations.

It also keeps each llama.cpp slot's shared prefix (system prompt and tools) warm: when it sees a new prefix, after a
probe, and when a slot answers with nothing cached, every free slot gets one tiny request with that prefix.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import hashlib
import json
import logging
import threading
import time
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

import httpx

from app.ai_mode import cache_params, runtime
from app.ai_mode.budget import (
    ANSWER_FLOOR_TOKENS_PER_S,
    THINKING_DECODE_TOKENS_PER_S,
    UNCHANGED,
    EndpointBudget,
    budget_for,
    thinking_tokens_for,
)
from app.ai_mode.caps import CapsStore, EndpointCaps, endpoint_key
from app.ai_mode.provider_targets import entry_is_local, target_address
from harness_core.contracts.canonical_json import CanonicalJsonError, canonical_digest

if TYPE_CHECKING:
    from app.ai_mode.contract import AiMode

logger = logging.getLogger(__name__)

CHAT_PATH_SUFFIX: Final = "/chat/completions"
RESPONSES_PATH_SUFFIX: Final = "/responses"
OLLAMA_CHAT_PATH_SUFFIX: Final = "/api/chat"
OLLAMA_UNPLANNED: Final = (
    "Nothing was sent: in a Private AI mode a blocking call to a native Ollama model is made from a worker thread, "
    "where its output limit can be set."
)
RESPONSES_REFUSED: Final = (
    "Nothing was sent: in a Private AI mode a local model is called through Chat Completions only, and this model is "
    "set up to use the Responses API."
)
# A lease outlives its call by this much before it is taken back; without a call timeout, this long in total.
LEASE_GRACE_S: Final = 30.0
LEASE_TTL_WITHOUT_TIMEOUT_S: Final = 900.0
# A call without a time limit renews its lease on every answer chunk; a server silent this long ends it first.
STREAM_IDLE_S: Final = LEASE_TTL_WITHOUT_TIMEOUT_S - LEASE_GRACE_S
WARM_TIMEOUT_S: Final = 120.0
# A judge's call cancelled after it was sent keeps its slot this long, so no call lands behind what the server may
# still be computing for it.
JUDGE_CANCEL_GRACE_S: Final = 2.0
_TIMINGS_MARK: Final = b'"timings"'
# The OpenAI SDK numbers each send of one call; 0 is the first. Its retries run in the caller's task, so they see the
# deadline the first send set here and share it instead of each starting a new one.
SDK_RETRY_HEADER: Final = "x-stainless-retry-count"
_call_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar("ai_mode_call_deadline", default=None)
# Whether the call's time ran out waiting for a slot; its retries then fail the same way, not as a plain timeout.
_call_found_slots_busy: contextvars.ContextVar[bool] = contextvars.ContextVar("ai_mode_slots_busy", default=False)
_MAX_BUFFERED_BODY: Final = 2 * 1024 * 1024


class ModelSlotsBusy(httpx.PoolTimeout):
    """Every slot of the local model stayed busy with other calls past this call's time limit. ``code`` is what
    ``error_class.provider_code`` reads through the SDK's own timeout error, so the chat can say the model was busy."""

    code: Final = "model_busy"


class JudgeCallRefused(httpx.LocalProtocolError):
    """A judge's model call through the blocking client: refused before anything is sent."""


class CallTimedOut(httpx.ReadTimeout):
    """A Private-mode call to a local model that ran out of time: the server may still be working on what was sent, so
    no retry sends it again (``retry_with_status`` stops on it; the SDK's own retries find the call's time used up)."""


def _judge_busy(request: httpx.Request) -> httpx.Response:
    """A judge's call that found no free slot: answered here, never sent. ``x-should-retry: false`` stops the SDK's
    own retries, so a judge's busy model costs one attempt and no wait."""
    return httpx.Response(
        503, headers={"x-should-retry": "false", "content-type": "application/json"},
        json={"error": {"message": "the local model has no free slot", "type": "model_busy", "code": "model_busy"}},
        request=request,
    )


def _timed_out() -> CallTimedOut:
    # The SDK's retries of this call share ``_call_deadline``: mark its time used up so none of them is sent.
    _call_deadline.set(time.monotonic())
    return CallTimedOut("the model call ran past its time limit")


@dataclass(frozen=True)
class CallPlan:
    """What one request gets. ``mode`` None: the mode could not be read, so only the salt is added."""

    mode: AiMode | None
    budget: EndpointBudget
    caps: EndpointCaps | None
    salt: str
    conversation_id: str | None
    interactive: bool


@dataclass
class _Prefix:
    digest: str
    template: dict[str, Any]
    headers: dict[str, str]
    transport: LocalRuntimeTransport
    warmed: set[int] = field(default_factory=set)
    # Tokens a call new to its slot reuses: the shared prefix. The smallest such reuse seen, since a reuse can only
    # grow past it by matching another conversation's salted text.
    boundary: int | None = None


_prefix_lock = threading.Lock()
_prefixes: dict[str, _Prefix] = {}
# Endpoints where a call new to its slot reused more than the shared prefix (a security event; counts only).
_SUSPECT: set[str] = set()
SUSPECT_SLACK_TOKENS: Final = 16


def _note_fresh_reuse(prefix: _Prefix, cache_n: int) -> bool:
    """Record what a call new to its slot reused; True when it reused more than the shared prefix allows."""
    if cache_n <= 0:
        return False
    if prefix.boundary is None or cache_n < prefix.boundary:
        prefix.boundary = cache_n
        return False
    return cache_n > prefix.boundary + SUSPECT_SLACK_TOKENS


def _prefix_digest(template: dict[str, Any]) -> str:
    """The canonical digest of a request's shared prefix. An integer no double holds exactly (a tool schema's int64
    bound) is digested as a tagged string, so such a prefix still has an exact, stable digest; every other prefix's
    digest is unchanged."""
    try:
        return canonical_digest(template)
    except CanonicalJsonError:
        return canonical_digest(_exact_ints(template))


def _exact_ints(value: Any) -> Any:  # noqa: ANN401 - any JSON value
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and float(value) != value:
        return {"\u0000int": str(value)}
    if isinstance(value, dict):
        return {k: _exact_ints(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_exact_ints(v) for v in value]
    return value


def suspect_endpoints() -> frozenset[str]:
    return frozenset(_endpoint_id(key) for key in _SUSPECT)


def _endpoint_id(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:12]


async def plan_call(endpoint: str, entry: Mapping[str, Any] | None) -> CallPlan | None:
    """The plan for a chat request to the local ``endpoint`` now; None in cloud mode (send it untouched)."""
    from app.ai_mode.guard import NO_SECRET, LocalityRefused, _floor_is_private
    from app.ai_mode.probe import CapsBudgetProbe

    org = runtime.call_org_id()
    conversation = runtime.call_conversation_id()
    interactive = runtime.call_is_interactive()
    config_service = runtime.process_config_service()
    if config_service is None:
        # No stored mode can apply in this process: the deployment's floor decides, as in the request guard.
        if not _floor_is_private():
            return None
        return CallPlan(None, UNCHANGED, None, cache_params.random_salt(), conversation, interactive)
    try:
        resolved = await runtime.resolve_for_call(config_service, org)
    except Exception:
        # AiModeUnavailable or a failed read: the endpoint is local, so keep calls apart and change nothing else.
        return CallPlan(None, UNCHANGED, None, cache_params.random_salt(), conversation, interactive)
    if not resolved.private:
        return None
    try:
        salt = cache_params.call_salt()
    except cache_params.SaltSecretMissing as exc:
        raise LocalityRefused(NO_SECRET) from exc
    probe = CapsBudgetProbe(config_service)

    class _ForEndpoint:
        async def probed(self, mode: AiMode, model_key: str | None) -> EndpointBudget | None:
            return await probe.for_endpoint(mode, endpoint, entry=entry)

    budget = await budget_for(resolved, probe=_ForEndpoint())
    try:
        caps = await CapsStore(config_service).get(endpoint)
    except Exception:
        caps = None
    return CallPlan(resolved.mode, budget, caps, salt, conversation, interactive)


def _is_chat_call(request: httpx.Request) -> bool:
    return request.method == "POST" and request.url.path.rstrip("/").endswith(CHAT_PATH_SUFFIX)


def _is_ollama_chat_call(request: httpx.Request) -> bool:
    """Native Ollama chat (``ChatOllama``): ``messages`` to salt, its output limit in ``options.num_predict``."""
    return request.method == "POST" and request.url.path.rstrip("/").endswith(OLLAMA_CHAT_PATH_SUFFIX)


def _is_responses_call(request: httpx.Request) -> bool:
    """A Responses API request: its body has no ``messages`` to salt and no ``max_tokens`` to lower, so a Private
    mode refuses it rather than send it without them."""
    return request.method == "POST" and request.url.path.rstrip("/").endswith(RESPONSES_PATH_SUFFIX)


def _refuse_responses() -> None:
    from app.ai_mode.guard import LocalityRefused

    raise LocalityRefused(RESPONSES_REFUSED)


def _rebuilt(request: httpx.Request, body: dict[str, Any]) -> httpx.Request:
    content = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = httpx.Headers(request.headers)
    headers["content-length"] = str(len(content))
    return httpx.Request(request.method, request.url, headers=headers, content=content, extensions=request.extensions)


def _timings_in_body(body: bytes) -> dict[str, Any] | None:
    """The last ``timings`` in a whole answer: one JSON object, or an SSE stream of ``data:`` lines."""
    found = _timings_from(body)
    if found is not None:
        return found
    for line in body.split(b"\n"):
        if _TIMINGS_MARK in line:
            found = _timings_from(line) or found
    return found


def _timings_from(chunk: bytes) -> dict[str, Any] | None:
    """The ``timings`` object of a llama.cpp answer, from a JSON body or an SSE ``data:`` line."""
    text = chunk.strip()
    if text.startswith(b"data:"):
        text = text[len(b"data:"):].strip()
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    timings = parsed.get("timings") if isinstance(parsed, dict) else None
    return timings if isinstance(timings, dict) else None


def _answer_time(body: Mapping[str, Any]) -> float | None:
    """Seconds an answer that has started may take: the output limit the request is sent with, written at
    `ANSWER_FLOOR_TOKENS_PER_S`. That limit already holds a thinking call's cap (`_apply_thinking` adds it). None when
    the request sets no output limit."""
    options = body.get("options")
    limits = [body.get(name) for name in cache_params.OUTPUT_FIELDS]
    limits.append(options.get("num_predict") if isinstance(options, Mapping) else None)
    known = [limit for limit in limits if isinstance(limit, int) and limit > 0]
    return min(known) / ANSWER_FLOOR_TOKENS_PER_S if known else None


class _CallStream(httpx.AsyncByteStream):
    """The answer's bytes, passed through unchanged. Ends the call at its deadline, releases the slot when the body
    is done or abandoned, and reads the server's timings on the way. With ``renew`` (a call without a deadline), the
    slot's lease is renewed while bytes keep coming, so it is never taken back from an open answer.

    The deadline is for an answer that never starts (a busy or stalled server). Once the first bytes come, an answer
    still being written is not cut off at it: the call may run until ``answer_s`` after them (its output limit at the
    floor rate), and ``hold`` keeps the slot's lease that long. A server silent for ``idle_s`` (the call's time limit)
    after that has stalled, and the call ends."""

    def __init__(
        self, inner: Any, done: Any, deadline: float | None, renew: Any = None,  # noqa: ANN401
        *, answer_s: float | None = None, hold: Any = None, idle_s: float | None = None,  # noqa: ANN401
    ) -> None:
        self._inner = inner
        self._done = done
        self._deadline = deadline
        self._renew = renew
        self._answer_s = answer_s
        self._hold = hold
        self._idle_s = idle_s
        self._answering = False
        self._tail = b""
        self._buffered: list[bytes] = []
        self._size = 0
        self.timings: dict[str, Any] | None = None
        self._closed = False
        self._ended = False

    def _scan(self, chunk: bytes) -> None:
        data = self._tail + chunk
        lines = data.split(b"\n")
        self._tail = lines.pop()[-65536:]
        for line in lines:
            if _TIMINGS_MARK in line:
                self.timings = _timings_from(line) or self.timings
        if self._size + len(chunk) <= _MAX_BUFFERED_BODY:
            self._buffered.append(chunk)
            self._size += len(chunk)

    async def __aiter__(self) -> AsyncIterator[bytes]:
        iterator = self._inner.__aiter__()
        while True:
            remaining = None if self._deadline is None else self._deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise _timed_out()
            if self._renew is not None:
                self._renew()
                remaining = STREAM_IDLE_S if remaining is None else min(remaining, STREAM_IDLE_S)
            if self._answering and self._idle_s is not None and remaining is not None:
                remaining = min(remaining, self._idle_s)
            try:
                chunk = await asyncio.wait_for(iterator.__anext__(), remaining)
            except StopAsyncIteration:
                self._ended = True
                break
            except (TimeoutError, httpx.ReadTimeout) as exc:
                raise _timed_out() from exc
            if self._answer_s is not None and self._deadline is not None:
                self._started_answer()
            self._scan(chunk)
            yield chunk
        if self.timings is None and _TIMINGS_MARK in self._tail:
            self.timings = _timings_from(self._tail)
        if self.timings is None and self._buffered and self._size < _MAX_BUFFERED_BODY:
            self.timings = _timings_from(b"".join(self._buffered))

    def _started_answer(self) -> None:
        answer_s, self._answer_s = self._answer_s, None
        if answer_s is None or self._deadline is None:
            return
        self._answering = True
        self._deadline = max(self._deadline, time.monotonic() + answer_s)
        if self._hold is not None:
            self._hold(self._deadline - time.monotonic() + LEASE_GRACE_S)

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self._inner.aclose()
        finally:
            self._done(self.timings, abandoned=not self._ended)


class LocalRuntimeTransport(httpx.AsyncBaseTransport):
    """Wraps a local chat model client's own transport (``client._transport``). Attributes it does not define are
    the wrapped transport's, so the egress guard still finds its connection pool."""

    def __init__(self, inner: httpx.AsyncBaseTransport, endpoint: str, entry: Mapping[str, Any] | None) -> None:
        self._inner = inner
        self._endpoint = endpoint
        self._key = endpoint_key(endpoint)
        self._entry = dict(entry) if entry is not None else None
        # LangChain shares one client between models at one endpoint: each request is planned with the entry of the
        # model it names, so one model's capacity never budgets another's calls.
        self._entries: dict[str, dict[str, Any]] = {}

    def add_model(self, model_name: str | None, entry: Mapping[str, Any]) -> None:
        if model_name:
            self._entries[model_name] = dict(entry)

    async def _entry_for(self, request: httpx.Request) -> dict[str, Any] | None:
        if len(self._entries) <= 1:
            return next(iter(self._entries.values()), self._entry)
        try:
            named = json.loads(await request.aread()).get("model")
        except (ValueError, AttributeError):
            named = None
        return self._entries.get(named, self._entry) if isinstance(named, str) else self._entry

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 - whatever the wrapped transport holds
        return getattr(self.__dict__["_inner"], name)

    @property
    def inner(self) -> httpx.AsyncBaseTransport:
        return self._inner

    async def aclose(self) -> None:
        await self._inner.aclose()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        chat = _is_chat_call(request) or _is_ollama_chat_call(request)
        if not chat and not _is_responses_call(request):
            return await self._inner.handle_async_request(request)
        if request.headers.get(SDK_RETRY_HEADER, "0") == "0":
            _call_deadline.set(None)  # a new call: an earlier call's time limit is not its own
        elif (first := _call_deadline.get()) is not None and first <= time.monotonic():
            if _call_found_slots_busy.get():
                raise ModelSlotsBusy("no model slot freed in time")  # nothing was sent: the slots stayed busy
            # A retry of a call whose time ran out, whatever the mode is now: the server may still be working on it.
            raise _timed_out()
        plan = await plan_call(self._endpoint, await self._entry_for(request))
        if plan is None:
            return await self._inner.handle_async_request(request)
        if not chat:
            _refuse_responses()
        return await self._send_planned(request, plan)

    async def _send_planned(self, request: httpx.Request, plan: CallPlan) -> httpx.Response:
        from app.ai_mode.slots import lease_for

        started = time.monotonic()
        judge = runtime.in_judge_call()
        body = json.loads(await request.aread())
        if not isinstance(body, dict):
            raise httpx.LocalProtocolError("a chat request body must be a JSON object")
        messages = list(body.get("messages") or [])
        salted, shared = cache_params.salt_messages(messages, plan.salt)
        body["messages"] = messages
        ollama = _is_ollama_chat_call(request)
        if ollama:
            cache_params.lower_ollama_output_limit(body, plan.budget.max_output_tokens)
        else:
            cache_params.lower_output_limit(body, plan.budget.max_output_tokens)
        llama = not ollama and plan.caps is not None and plan.caps.server_kind == "llama_cpp"
        thinking = _apply_thinking(body, plan.budget, llama=llama) if not ollama else None
        timeout = plan.budget.call_timeout_s
        if timeout is not None and thinking is not None:
            timeout += thinking / THINKING_DECODE_TOKENS_PER_S
        deadline = None if timeout is None else started + timeout
        if request.headers.get(SDK_RETRY_HEADER, "0") != "0":
            first = _call_deadline.get()
            if first is not None:
                deadline = first if deadline is None else min(deadline, first)
            if deadline is not None and deadline <= started:
                if _call_found_slots_busy.get():
                    raise ModelSlotsBusy("no model slot freed in time")
                raise _timed_out()
        else:
            _call_found_slots_busy.set(False)
        _call_deadline.set(deadline)
        lease_pool = None
        lease = None
        if llama and salted and plan.caps is not None and plan.caps.total_slots:
            ttl = (timeout + LEASE_GRACE_S) if timeout is not None else LEASE_TTL_WITHOUT_TIMEOUT_S
            lease_pool = lease_for(self._key, plan.caps.total_slots)
            if judge:
                lease = lease_pool.acquire_free(ttl_s=ttl)
                if lease is None:
                    return _judge_busy(request)
            else:
                try:
                    lease = await lease_pool.acquire(
                        plan.conversation_id, interactive=plan.interactive,
                        timeout_s=None if deadline is None else max(0.0, deadline - time.monotonic()), ttl_s=ttl,
                    )
                except TimeoutError as exc:
                    _call_found_slots_busy.set(True)
                    raise ModelSlotsBusy("no model slot freed in time") from exc
            body["id_slot"] = lease.slot
            body["cache_prompt"] = True
        elif judge:
            # No slot accounting here: the call could queue behind the chat model on the server.
            return _judge_busy(request)
        elif llama:
            # Nothing to salt: the server must not reuse a cached prompt for this request.
            body["cache_prompt"] = False
        prefix_digest: str | None = None
        released = False

        def done(timings: dict[str, Any] | None, *, abandoned: bool = False) -> None:
            nonlocal released
            if released:
                return
            released = True
            if lease_pool is not None and lease is not None:
                if judge and abandoned:
                    asyncio.get_running_loop().call_later(JUDGE_CANCEL_GRACE_S, lease_pool.release, lease)
                else:
                    lease_pool.release(lease)
            self._observe(plan, lease, timings, started, prefix_digest, judge=judge)

        try:
            # A thinking call renders a different system turn (the template's thinking switch): never the prefix to
            # warm. Nor is a judge's prompt, which is not the chat's: only whether it carries the chat's prefix counts.
            if llama and salted and shared and thinking is None:
                template = _prefix_template(body, shared)
                prefix_digest = _prefix_digest(template) if judge else self._remember_prefix(template, request.headers)
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            response = await asyncio.wait_for(self._inner.handle_async_request(_rebuilt(request, body)), remaining)
        except (TimeoutError, httpx.ReadTimeout) as exc:
            done(None)
            raise _timed_out() from exc
        except BaseException as exc:
            done(None, abandoned=isinstance(exc, asyncio.CancelledError))
            raise
        if response.is_stream_consumed:
            # A transport that answered with the whole body already read: nothing more will come through a stream.
            done(_timings_in_body(response.content))
            return response
        renew = None
        if lease_pool is not None and lease is not None and deadline is None:
            renew = functools.partial(lease_pool.renew, lease, LEASE_TTL_WITHOUT_TIMEOUT_S)
        hold = functools.partial(lease_pool.renew, lease) if lease_pool is not None and lease is not None else None
        # Only a streamed answer the server accepted earns its writing time; an error or a whole body keeps the deadline.
        streamed = body.get("stream", ollama) is True and response.is_success
        response.stream = _CallStream(
            response.stream, done, deadline, renew, answer_s=_answer_time(body) if streamed else None, hold=hold,
            idle_s=timeout,
        )
        return response

    def _observe(
        self, plan: CallPlan, lease: Any, timings: dict[str, Any] | None, started: float,  # noqa: ANN401
        prefix_digest: str | None = None, *, judge: bool = False,
    ) -> None:
        cache_n = timings.get("cache_n") if timings else None
        prompt_n = timings.get("prompt_n") if timings else None
        logger.info(
            "ai_mode.local_call",
            extra={
                "mode": plan.mode or "unknown",
                "endpoint_id": _endpoint_id(self._key),
                "slot": lease.slot if lease is not None else None,
                "queue_wait_ms": round(lease.waited_s * 1000) if lease is not None else None,
                "prompt_n": prompt_n if isinstance(prompt_n, int) else None,
                "cache_n": cache_n if isinstance(cache_n, int) else None,
                "duration_ms": round((time.monotonic() - started) * 1000),
            },
        )
        if lease is None:
            return
        if judge:
            self._note_judge_slot(lease.slot, prefix_digest)
            return
        if not isinstance(cache_n, int):
            return
        cold = False
        with _prefix_lock:
            prefix = _prefixes.get(self._key)
            if prefix is not None and cache_n == 0 and lease.slot in prefix.warmed:
                # A slot that held the shared prefix has nothing cached: the server restarted. Warm every slot again.
                prefix.warmed.clear()
                cold = True
            carries_prefix = prefix is not None and prefix_digest == prefix.digest
            held_prefix = prefix is not None and lease.slot in prefix.warmed
            if prefix is not None:
                # The slot now holds this call's prompt: the shared prefix only if the call carried it.
                if carries_prefix:
                    prefix.warmed.add(lease.slot)
                else:
                    prefix.warmed.discard(lease.slot)
            # Only a conversation's call that carries the shared prefix, on a slot that held it, measures the prefix:
            # anything else (a model check, another prompt, a slot holding other text) reuses less, and would set the
            # boundary below the prefix every chat call reuses.
            suspect = (
                carries_prefix and held_prefix and lease.fresh and plan.conversation_id is not None
                and _note_fresh_reuse(prefix, cache_n)
            )
        if suspect:
            _SUSPECT.add(self._key)
            logger.warning(
                "ai_mode.cache_reuse_suspect",
                extra={"endpoint_id": _endpoint_id(self._key), "cache_n": cache_n,
                       "shared_prefix_n": prefix.boundary if prefix is not None else None},
            )
        if cold:
            _schedule_warm(self._key, restarted=True)

    def _note_judge_slot(self, slot: int, prefix_digest: str | None) -> None:
        """The slot now holds a judge's prompt, whether or not the call finished: it stays warm only if that prompt
        starts with the chat's shared prefix. How much a judge reused says nothing of the server or of other slots."""
        with _prefix_lock:
            prefix = _prefixes.get(self._key)
            if prefix is not None and prefix_digest != prefix.digest:
                prefix.warmed.discard(slot)

    def _remember_prefix(self, template: dict[str, Any], headers: httpx.Headers) -> str:
        """The digest of this request's shared prefix (``_prefix_template``), remembered for warm-up."""
        digest = _prefix_digest(template)
        kept = {k: v for k, v in headers.items() if k.lower() in ("authorization", "api-key")}
        with _prefix_lock:
            current = _prefixes.get(self._key)
            if current is not None and current.digest == digest:
                # The same prefix keeps its warm slots, but warm-ups go out with this request's key (it may have rotated).
                current.headers, current.transport = kept, self
                return digest
            _prefixes[self._key] = _Prefix(digest, template, kept, self)
        _schedule_warm(self._key)
        return digest


def _prefix_template(body: dict[str, Any], static: list[Any]) -> dict[str, Any]:
    """This request with only its shared prefix (``salt_messages``: the org's salt and the stable block) as messages."""
    template = {
        k: v for k, v in body.items()
        if k not in ("messages", "stream", "stream_options", "max_tokens", "max_completion_tokens", "id_slot",
                     "cache_prompt", "n", "logprobs", "top_logprobs")
    }
    template["messages"] = static
    return template


def _apply_thinking(body: dict[str, Any], budget: EndpointBudget, *, llama: bool) -> int | None:
    """Turns thinking on for this call when the asker chose a reasoning effort (``reasoning_effort`` other than
    ``none``), capped on the server: llama.cpp ends the thought at ``thinking_budget_tokens`` and the answer keeps its
    own ``max_tokens`` on top. Returns the cap; None leaves the request as it came (thinking off).

    Any other server is not known to hold a per-request thinking cap, so thinking stays off there."""
    cap = thinking_tokens_for(budget, body.get("reasoning_effort"))
    if cap is None:
        return None
    if not llama:
        body["reasoning_effort"] = "none"
        return None
    kwargs = body.get("chat_template_kwargs")
    body["chat_template_kwargs"] = {**(kwargs if isinstance(kwargs, dict) else {}), "enable_thinking": True}
    body["thinking_budget_tokens"] = cap
    for name in cache_params.OUTPUT_FIELDS:
        if isinstance(body.get(name), int):
            body[name] += cap
    return cap


class LocalRuntimeSyncTransport(httpx.BaseTransport):
    """The blocking twin, for a model called without ``await``. It acts on the mode the client's request hook decided
    for this request (``_private_now_sync``): only a confirmed cloud sends the request untouched. Otherwise, from a
    worker thread, the call is planned on the process's event loop as the async wire plans it (salt and output
    limit; no slot lease or call deadline). Where it cannot be planned, Private adds the conversation salt and an
    undecided mode a random one, and a native Ollama call, whose output limit is then unknown, is refused. A
    Responses request is always refused."""

    def __init__(
        self, inner: httpx.BaseTransport, endpoint: str | None = None, entry: Mapping[str, Any] | None = None,
    ) -> None:
        self._inner = inner
        self._endpoint = endpoint
        self._entry = dict(entry) if entry is not None else None

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 - whatever the wrapped transport holds
        return getattr(self.__dict__["_inner"], name)

    def close(self) -> None:
        self._inner.close()

    def _plan(self) -> tuple[bool, CallPlan | None]:
        """(planned, plan): ``plan_call`` run on the process's event loop; not planned on that loop's own thread."""
        loop = runtime.blocking_loop()
        if loop is None or self._endpoint is None:
            return False, None
        endpoint = self._endpoint
        try:
            return True, runtime.run_blocking(loop, lambda: plan_call(endpoint, self._entry))
        except TimeoutError:
            return False, None

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        ollama = _is_ollama_chat_call(request)
        chat = _is_chat_call(request) or ollama
        if not chat and not _is_responses_call(request):
            return self._inner.handle_request(request)
        from app.ai_mode.guard import (
            NO_SECRET,
            PRIVATE_DECISION,
            LocalityRefused,
            _private_now_sync,
        )

        if runtime.in_judge_call():
            # A blocking call holds no slot lease, so it could wait behind the chat model: judges call asynchronously.
            raise JudgeCallRefused("a judge's model call is made through the async client only")

        # A client without the guard's hook has no decision on the request: make the same one here.
        private = request.extensions[PRIVATE_DECISION] if PRIVATE_DECISION in request.extensions else _private_now_sync()
        if private is False:
            return self._inner.handle_request(request)
        if not chat:
            _refuse_responses()
        planned, plan = self._plan()
        if planned and plan is None:
            return self._inner.handle_request(request)  # read again on the loop: cloud now
        body = json.loads(request.read())
        if not isinstance(body, dict):
            raise httpx.LocalProtocolError("a chat request body must be a JSON object")
        messages = list(body.get("messages") or [])
        limit = None
        if plan is not None:
            salt, limit = plan.salt, plan.budget.max_output_tokens
        elif ollama:
            raise LocalityRefused(OLLAMA_UNPLANNED)
        elif private is None:
            salt = cache_params.random_salt()
        else:
            try:
                salt = cache_params.call_salt()
            except cache_params.SaltSecretMissing as exc:
                raise LocalityRefused(NO_SECRET) from exc
        cache_params.salt_messages(messages, salt)
        body["messages"] = messages
        if ollama:
            cache_params.lower_ollama_output_limit(body, limit)
        else:
            cache_params.lower_output_limit(body, limit)
        return self._inner.handle_request(_rebuilt(request, body))


def _warm_body(template: Mapping[str, Any], slot: int) -> dict[str, Any]:
    body = dict(template)
    body["messages"] = [
        *template.get("messages", []),
        {"role": "user", "content": cache_params.salt_line(cache_params.random_salt()) + "."},
    ]
    body.update({"max_tokens": 1, "stream": False, "id_slot": slot, "cache_prompt": True})
    return body


async def _warm(key: str, *, restarted: bool = False) -> int:
    """One tiny request with the shared prefix on every free slot not yet warm; the number warmed. Only slots no
    conversation has used, unless the server restarted (then every cache is gone anyway)."""
    from app.ai_mode.slots import lease_for

    with _prefix_lock:
        prefix = _prefixes.get(key)
    if prefix is None:
        return 0
    config_service = runtime.process_config_service()
    caps = await CapsStore(config_service).get(key) if config_service is not None else None
    if caps is None or caps.server_kind != "llama_cpp" or not caps.total_slots:
        return 0
    pool = lease_for(key, caps.total_slots)
    warmed = 0
    for slot in range(caps.total_slots):
        if slot in prefix.warmed:
            continue
        lease = pool.try_take(slot, unused_only=not restarted, ttl_s=WARM_TIMEOUT_S + LEASE_GRACE_S)
        if lease is None:
            continue
        try:
            body = json.dumps(_warm_body(prefix.template, slot)).encode()
            request = httpx.Request(
                "POST", f"{key}/v1/chat/completions",
                headers={**prefix.headers, "content-type": "application/json"}, content=body,
            )
            # One limit for the headers and the body, inside the lease's time to live; closed before the slot is freed.
            async with asyncio.timeout(WARM_TIMEOUT_S):
                response = await prefix.transport.inner.handle_async_request(request)
                try:
                    await response.aread()
                finally:
                    await response.aclose()
            if response.status_code == 200:
                prefix.warmed.add(slot)
                warmed += 1
                timings = _timings_in_body(response.content)
                cache_n = timings.get("cache_n") if timings else None
                if isinstance(cache_n, int):
                    with _prefix_lock:
                        _note_fresh_reuse(prefix, cache_n)
        finally:
            pool.release(lease)
    logger.info("ai_mode.slots_warmed", extra={"endpoint_id": _endpoint_id(key), "slots": warmed})
    return warmed


_warming: set[str] = set()
_restart_pending: set[str] = set()


def _schedule_warm(key: str, *, restarted: bool = False) -> None:
    from app.core.org_context import spawn_detached
    from app.utils import error_class

    if key in _warming:
        if restarted:
            # A restart found while a warm-up runs: run again after it, over every slot.
            _restart_pending.add(key)
        return
    _warming.add(key)

    async def run() -> None:
        again = restarted
        try:
            while True:
                await _warm(key, restarted=again)
                with _prefix_lock:
                    if key not in _restart_pending:
                        break
                    _restart_pending.discard(key)
                again = True
        except Exception as exc:
            error_class.log_failure(logger, "ai_mode.slot_warm_failed", exc, include_error_text=False)
        finally:
            _warming.discard(key)

    try:
        spawn_detached(run(), name="ai-mode-warm")
    except RuntimeError:
        _warming.discard(key)


async def warm_endpoint(url: str, api_key: str | None, caps: EndpointCaps) -> int:
    """After a probe: warm every free slot with the last shared prefix this process sent to ``url``, with the key the
    probe just used (the prefix's own may have been rotated since)."""
    from app.ai_mode.guard import bundled_server_key

    if caps.server_kind != "llama_cpp":
        return 0
    key = endpoint_key(url)
    server_key = bundled_server_key(url) or api_key
    with _prefix_lock:
        prefix = _prefixes.get(key)
        if prefix is not None and server_key:
            prefix.headers = {"authorization": f"Bearer {server_key}"}
    # The warmed set is kept: a probe cannot tell a restart, and a slot a conversation used is not warmed again here.
    # Forgetting it would hide a cold slot from the first call that finds one, which is what warms every slot again.
    return await _warm(key) if prefix is not None else 0


def install_local_runtime(model: Any, provider: str, config: Mapping[str, Any] | None) -> Any:  # noqa: ANN401
    """Wrap the HTTP clients of a local chat model; any other model is returned untouched."""
    from app.services.model_identity.transport.client_paths import iter_http_clients

    if not isinstance(config, Mapping):
        return model
    entry = {**config, "provider": config.get("provider") or provider}
    if not entry_is_local("llm", entry):
        return model
    endpoint = target_address("llm", entry["provider"], entry.get("configuration"))
    if not isinstance(endpoint, str) or not endpoint:
        return model
    model_name = getattr(model, "model_name", None) or getattr(model, "model", None)
    if isinstance(model_name, str) and model_name and isinstance(entry.get("configuration"), Mapping):
        # An entry can list several models ("big,small"); the probe, its stored answer and the budget are this one's.
        entry["configuration"] = {**entry["configuration"], "model": model_name}
    for client in iter_http_clients(model):
        if isinstance(client, httpx.AsyncClient):
            if not isinstance(client._transport, LocalRuntimeTransport):
                client._transport = LocalRuntimeTransport(client._transport, endpoint, entry)
            client._transport.add_model(model_name if isinstance(model_name, str) else None, entry)
        elif isinstance(client, httpx.Client) and not isinstance(client._transport, LocalRuntimeSyncTransport):
            client._transport = LocalRuntimeSyncTransport(client._transport, endpoint, entry)
    return model


def local_runtime_async_client(model: Any) -> httpx.AsyncClient | None:  # noqa: ANN401
    """The model's wrapped async client, for a direct SDK transport to send through."""
    from app.services.model_identity.transport.client_paths import iter_http_clients

    for client in iter_http_clients(model):
        if isinstance(client, httpx.AsyncClient) and isinstance(client._transport, LocalRuntimeTransport):
            return client
    return None


def reset_for_tests() -> None:
    with _prefix_lock:
        _prefixes.clear()
        _SUSPECT.clear()
    _warming.clear()
    _restart_pending.clear()
